"""FR-13 Slack alerts, FR-14 feedback links, FR-15 24-hour dedupe, FR-17 topic anomaly alerts."""
import json
import statistics
from datetime import timedelta

from . import db, notify
from .risk import fmt_money
from .security import decrypt, sign
from .timeutil import iso, parse, utcnow
from .config import settings

INTENT_LABEL = {"chargeback": "Chargeback threat", "churn": "Churn risk", "cancellation": "Cancellation",
                "negative_review": "Bad review threat", "refund": "Refund request", None: "High risk"}
# Serious whatever the order value (fees, dispute ratio), so these skip the dollar threshold. The score threshold still applies.
ANY_AMOUNT_INTENTS = {"chargeback"}


def primary_intent(intents: list[str]) -> str | None:
    """The intent an alert is labelled and deduped by. Models list intents in any order, so a chargeback goes first."""
    return next((i for i in intents if i in ANY_AMOUNT_INTENTS), intents[0] if intents else None)


def feedback_url(alert_id: int, tenant_id: int, value: str) -> str:
    token = sign({"a": alert_id, "t": tenant_id, "v": value}, ttl_seconds=60 * 60 * 24 * 30)
    return f"{settings.base_url}/feedback/{token}"


def _ticket_url(tenant, conv) -> str:
    return f"https://{tenant['gorgias_subdomain']}.gorgias.com/app/ticket/{conv['gorgias_ticket_id']}"


def slack_payload(tenant, conv, customer, analysis, alert_id: int) -> dict:
    intents = json.loads(analysis["risk_intents"])
    label = INTENT_LABEL.get(primary_intent(intents))
    name = decrypt(customer["display_name_enc"]) if customer and customer["display_name_enc"] else "Customer"
    amount = fmt_money(analysis["revenue_at_risk"])
    if analysis["revenue_at_risk"] is not None:
        amount += " at risk"
    text = (f":rotating_light: {label}: {name}, {amount} (score {analysis['risk_score']})\n"
            f"> {analysis['evidence_quote']}\nSuggested: {analysis['suggested_action']}\n"
            f"Ticket: {_ticket_url(tenant, conv)}")
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": f"{label}: {amount}"}},
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Customer*\n{name}"},
            {"type": "mrkdwn", "text": f"*Risk score*\n{analysis['risk_score']}/100"},
            {"type": "mrkdwn", "text": f"*Intent*\n{', '.join(i.replace('_', ' ') for i in intents) or 'none'}"},
            {"type": "mrkdwn", "text": f"*12-month value*\n{fmt_money(customer['order_value_12m'] if customer else None)}"},
        ]},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"> {analysis['evidence_quote']}"}},
        {"type": "section", "text": {"type": "mrkdwn", "text": f"*Suggested action:* {analysis['suggested_action']}"}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"<{_ticket_url(tenant, conv)}|Open in Gorgias>  ·  <{feedback_url(alert_id, tenant['id'], 'useful')}|:+1: Useful>"
            f"  ·  <{feedback_url(alert_id, tenant['id'], 'false_alarm')}|:-1: False alarm>"}]},
    ]
    return {"text": text, "blocks": blocks}


def evaluate(conn, tenant, conv, analysis_id: int) -> bool:
    """Alert when score and dollar risk both reach the brand's thresholds; chargeback threats need only the score.
    Returns True if a new alert was posted."""
    a = conn.execute("SELECT * FROM analyses WHERE id=? AND tenant_id=?", (analysis_id, tenant["id"])).fetchone()
    if not tenant["live_since"] or not conv["last_customer_message_at"]:
        return False
    if parse(conv["last_customer_message_at"]) < parse(tenant["live_since"]):
        return False  # backfilled history never alerts
    if a["risk_score"] < tenant["alert_score_threshold"]:
        return False
    intent = primary_intent(json.loads(a["risk_intents"]))
    if intent not in ANY_AMOUNT_INTENTS and (
            a["revenue_at_risk"] is None or a["revenue_at_risk"] < tenant["alert_dollar_threshold"]):
        return False
    now = utcnow()
    existing = conn.execute(
        """SELECT * FROM alerts WHERE tenant_id=? AND type='customer' AND customer_id IS ? AND intent IS ?
           AND (customer_id IS NOT NULL OR conversation_id = ?)  -- unidentified customers are not all the same person
           AND sent_at >= ? ORDER BY id DESC LIMIT 1""",
        (tenant["id"], conv["customer_id"], intent, conv["id"], iso(now - timedelta(hours=24))),
    ).fetchone()
    if existing:  # FR-15: same customer + issue within 24h updates the existing alert
        conn.execute(
            """UPDATE alerts SET trigger_count=trigger_count+1, updated_at=?, analysis_id=?, conversation_id=?,
               quote=?, amount=?, suggested_action=? WHERE id=?""",
            (iso(now), analysis_id, conv["id"], a["evidence_quote"], a["revenue_at_risk"], a["suggested_action"],
             existing["id"]))
        return False
    customer = conn.execute("SELECT * FROM customers WHERE id=? AND tenant_id=?",
                            (conv["customer_id"], tenant["id"])).fetchone() if conv["customer_id"] else None
    cur = conn.execute(
        """INSERT INTO alerts (tenant_id, type, customer_id, conversation_id, analysis_id, intent, topic, quote, amount,
               suggested_action, sent_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tenant["id"], "customer", conv["customer_id"], conv["id"], analysis_id, intent, a["topic"],
         a["evidence_quote"], a["revenue_at_risk"], a["suggested_action"], iso(now), iso(now)))
    alert_id = cur.lastrowid
    payload = slack_payload(tenant, conv, customer, a, alert_id)
    status = notify.slack(tenant["slack_webhook"], payload)
    conn.execute("UPDATE alerts SET message=?, delivery_status=? WHERE id=?", (payload["text"], status, alert_id))
    return True


def record_feedback(conn, tenant_id: int, alert_id: int, value: str) -> bool:
    if value not in ("useful", "false_alarm"):
        return False
    cur = conn.execute("UPDATE alerts SET feedback=?, feedback_at=? WHERE id=? AND tenant_id=?",
                       (value, iso(utcnow()), alert_id, tenant_id))
    return cur.rowcount == 1


def useful_rate(conn, tenant_id: int) -> dict:
    row = conn.execute(
        """SELECT COUNT(*) n, SUM(feedback IS NOT NULL) rated, SUM(feedback='useful') useful
           FROM alerts WHERE tenant_id=? AND type='customer'""", (tenant_id,)).fetchone()
    rated = row["rated"] or 0
    return {"alerts": row["n"], "rated": rated, "useful": row["useful"] or 0,
            "useful_rate": (row["useful"] or 0) / rated if rated else None}


def topic_anomalies(conn, tenant, now=None) -> list[str]:
    """FR-17 (P1): topic volume in the last 24h well above its own 7-day daily baseline."""
    now = now or utcnow()
    rows = conn.execute(
        """SELECT a.topic, c.created_at FROM analyses a JOIN conversations c ON c.id=a.conversation_id
           WHERE a.tenant_id=? AND a.is_current=1 AND c.created_at >= ?""",
        (tenant["id"], iso(now - timedelta(days=8)))).fetchall()
    fired = []
    for topic in {r["topic"] for r in rows}:
        days = [0] * 8
        for r in rows:
            if r["topic"] == topic:
                age = (now - parse(r["created_at"])).days
                if 0 <= age < 8:
                    days[age] += 1
        today, base = days[0], days[1:]
        mean, sd = statistics.mean(base), statistics.pstdev(base)
        if today >= 5 and today > mean + 3 * max(sd, 1):
            already = conn.execute("SELECT 1 FROM alerts WHERE tenant_id=? AND type='topic' AND topic=? AND sent_at>=?",
                                   (tenant["id"], topic, iso(now - timedelta(hours=24)))).fetchone()
            if already:
                continue
            text = f":chart_with_upwards_trend: Spike in '{topic}': {today} conversations in 24h vs {mean:.1f}/day baseline"
            conn.execute("""INSERT INTO alerts (tenant_id, type, topic, message, sent_at, updated_at, delivery_status)
                            VALUES (?,?,?,?,?,?,?)""",
                         (tenant["id"], "topic", topic, text, iso(now), iso(now), notify.slack(tenant["slack_webhook"], {"text": text})))
            fired.append(topic)
    return fired
