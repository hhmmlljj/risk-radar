"""Outbound delivery: Slack incoming webhooks and email. Without credentials everything goes to data/outbox/
and the console, so the prototype runs end to end offline."""
import json
import logging
import smtplib
from email.message import EmailMessage
from pathlib import Path

import httpx

from .config import settings
from .timeutil import iso, utcnow

log = logging.getLogger(__name__)


def _outbox(name: str) -> Path:
    path = Path(settings.outbox_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path / name


def slack(webhook: str | None, payload: dict) -> str:
    """Returns delivery status: 'sent', 'console' or 'failed'."""
    if webhook:
        try:
            resp = httpx.post(webhook, json=payload, timeout=10)
            if resp.status_code == 200:
                return "sent"
            log.error("Slack webhook returned %s", resp.status_code)
        except httpx.HTTPError as exc:
            log.error("Slack webhook failed: %s", exc)
        internal(f"Slack alert delivery failed ({payload.get('text', '')[:80]})")
        return "failed"
    with _outbox("slack.log").open("a") as fh:
        fh.write(f"--- {iso(utcnow())}\n{payload.get('text')}\n{json.dumps(payload.get('blocks', []))}\n")
    print("\n[SLACK] " + payload.get("text", "").replace("\n", "\n        "))
    return "console"


def internal(text: str) -> None:
    """Internal ops alerts (sync, analysis and delivery failures)."""
    log.warning("INTERNAL ALERT: %s", text)
    if settings.internal_slack_webhook:
        try:
            httpx.post(settings.internal_slack_webhook, json={"text": f":rotating_light: {text}"}, timeout=10)
            return
        except httpx.HTTPError:
            pass
    with _outbox("internal.log").open("a") as fh:
        fh.write(f"{iso(utcnow())} {text}\n")


def email(to: list[str], subject: str, html: str, filename_hint: str) -> str:
    if settings.smtp_host and to:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"] = settings.smtp_from, ", ".join(to), subject
        msg.set_content("This report needs an HTML-capable email client.")
        msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as smtp:
            smtp.starttls()
            if settings.smtp_user:
                smtp.login(settings.smtp_user, settings.smtp_password)
            smtp.send_message(msg)
        return "sent"
    path = _outbox(filename_hint)
    path.write_text(html)
    print(f"[EMAIL] to={to} subject={subject!r} -> {path}")
    return str(path)
