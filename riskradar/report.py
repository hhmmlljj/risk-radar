"""FR-18: weekly HTML email every Monday 9 a.m. in the brand's time zone."""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import db, metrics, notify
from .config import settings
from .risk import fmt_money
from .timeutil import iso, utcnow

_env = Environment(loader=FileSystemLoader(__file__.rsplit("/", 1)[0] + "/web/templates"),
                   autoescape=select_autoescape(["html"]))
_env.filters["money"] = fmt_money


def build(conn, tenant_id: int, now: datetime | None = None) -> tuple[str, dict]:
    tenant = db.tenant(conn, tenant_id)
    start, end = metrics.week_window(tenant["timezone"], now, weeks_back=1)
    prev_start, prev_end = metrics.week_window(tenant["timezone"], now, weeks_back=2)
    cur = metrics.overview(conn, tenant_id, start, end)
    prev = metrics.overview(conn, tenant_id, prev_start, prev_end)
    change = None
    if prev["total_at_risk"]:
        change = (cur["total_at_risk"] - prev["total_at_risk"]) / prev["total_at_risk"]
    ctx = {"tenant": tenant, "start": start, "end": end - timedelta(days=1), "cur": cur, "prev": prev, "change": change,
           "base_url": settings.base_url}
    html = _env.get_template("report_email.html").render(**ctx)
    return html, ctx


def send(conn, tenant_id: int, now: datetime | None = None) -> str:
    html, ctx = build(conn, tenant_id, now)
    tenant = ctx["tenant"]
    recipients = db.jloads(tenant["report_recipients"], [])
    subject = f"{tenant['name']}: {fmt_money(ctx['cur']['total_at_risk'])} revenue at risk, week of {ctx['start']:%b %d}"
    result = notify.email(recipients, subject, html, f"report-{tenant['gorgias_subdomain']}-{ctx['start']:%Y-%m-%d}.html")
    conn.execute("INSERT INTO reports (tenant_id, week_start, total_at_risk, html_path, sent_at) VALUES (?,?,?,?,?)",
                 (tenant_id, ctx["start"].date().isoformat(), ctx["cur"]["total_at_risk"], result, iso(utcnow())))
    conn.execute("UPDATE tenants SET last_report_week=? WHERE id=?", (ctx["start"].date().isoformat(), tenant_id))
    conn.commit()
    return result


def due(tenant, now: datetime | None = None) -> bool:
    """Monday, 9 a.m. or later local time, and not yet sent for last week."""
    local = (now or utcnow()).astimezone(ZoneInfo(tenant["timezone"]))
    if local.weekday() != 0 or local.hour < 9:
        return False
    start, _ = metrics.week_window(tenant["timezone"], now, weeks_back=1)
    return tenant["last_report_week"] != start.date().isoformat()
