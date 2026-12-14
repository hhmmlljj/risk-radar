"""Shared figures for the web app and the weekly report, so both always agree (FR-18, FR-22)."""
import json
from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from .security import decrypt
from .timeutil import iso, parse, utcnow

AT_RISK_MIN_SCORE = 50


def week_window(tz: str, now: datetime | None = None, weeks_back: int = 1) -> tuple[datetime, datetime]:
    """Monday 00:00 to Monday 00:00 in the brand's time zone. weeks_back=0 is the current, unfinished week."""
    now = (now or utcnow()).astimezone(ZoneInfo(tz))
    this_monday = datetime.combine((now - timedelta(days=now.weekday())).date(), time(0), tzinfo=ZoneInfo(tz))
    start = this_monday - timedelta(weeks=weeks_back)
    return start, start + timedelta(weeks=1)


def _current_rows(conn, tenant_id, start=None, end=None, topic=None, intent=None):
    sql = """SELECT a.*, c.gorgias_ticket_id, c.subject, c.channel, c.created_at AS conv_created,
                    COALESCE(c.last_customer_message_at, c.updated_at) AS activity_at, c.customer_id,
                    cu.display_name_enc, cu.order_value_12m, cu.order_count, cu.follow_up_status
             FROM analyses a JOIN conversations c ON c.id = a.conversation_id AND c.tenant_id = a.tenant_id
             LEFT JOIN customers cu ON cu.id = c.customer_id AND cu.tenant_id = a.tenant_id
             WHERE a.tenant_id = ? AND a.is_current = 1"""
    args = [tenant_id]
    if start:
        sql += " AND COALESCE(c.last_customer_message_at, c.updated_at) >= ?"
        args.append(iso(start))
    if end:
        sql += " AND COALESCE(c.last_customer_message_at, c.updated_at) < ?"
        args.append(iso(end))
    if topic:
        sql += " AND a.topic = ?"
        args.append(topic)
    if intent:
        sql += " AND EXISTS (SELECT 1 FROM json_each(a.risk_intents) WHERE value = ?)"
        args.append(intent)
    return conn.execute(sql, args).fetchall()


def at_risk_customers(conn, tenant_id, start=None, end=None, topic=None, intent=None, limit=None) -> list[dict]:
    """One row per customer: their highest-risk conversation in the window. Sorted by dollar risk (FR-20)."""
    best: dict = {}
    for r in _current_rows(conn, tenant_id, start, end, topic, intent):
        if r["risk_score"] < AT_RISK_MIN_SCORE:
            continue
        key = r["customer_id"] or f"conv-{r['conversation_id']}"
        cur = best.get(key)
        rank = (r["revenue_at_risk"] if r["revenue_at_risk"] is not None else -1, r["risk_score"])
        if cur is None or rank > cur["_rank"]:
            best[key] = {
                "_rank": rank, "customer_id": r["customer_id"],
                "name": decrypt(r["display_name_enc"]) if r["display_name_enc"] else "Unknown customer",
                "revenue_at_risk": r["revenue_at_risk"], "risk_score": r["risk_score"],
                "intents": json.loads(r["risk_intents"]), "topic": r["topic"], "quote": r["evidence_quote"],
                "summary": r["summary"], "suggested_action": r["suggested_action"], "ticket_id": r["gorgias_ticket_id"],
                "activity_at": r["activity_at"], "order_value_12m": r["order_value_12m"],
                "follow_up_status": r["follow_up_status"] or "open", "analysis_id": r["id"], "tier": r["tier"],
            }
    rows = sorted(best.values(), key=lambda x: x["_rank"], reverse=True)
    return rows[:limit] if limit else rows


def total_at_risk(rows: list[dict]) -> float:
    return round(sum(r["revenue_at_risk"] or 0 for r in rows), 2)


def overview(conn, tenant_id, start, end) -> dict:
    rows = _current_rows(conn, tenant_id, start, end)
    risk_rows = at_risk_customers(conn, tenant_id, start, end)
    topic_mix = Counter(r["topic"] for r in rows)
    topic_risk = defaultdict(float)
    for r in risk_rows:
        topic_risk[r["topic"]] += r["revenue_at_risk"] or 0
    negative = sum(1 for r in rows if r["sentiment_end"] == "negative")
    by_day = Counter(parse(r["activity_at"]).date().isoformat() for r in rows)
    neg_by_day = Counter(parse(r["activity_at"]).date().isoformat() for r in rows if r["sentiment_end"] == "negative")
    return {
        "conversations": len(rows),
        "negative_share": negative / len(rows) if rows else 0.0,
        "total_at_risk": total_at_risk(risk_rows),
        "at_risk_customers": len(risk_rows),
        "unknown_amount": sum(1 for r in risk_rows if r["revenue_at_risk"] is None),
        "topic_mix": topic_mix.most_common(),
        "top_risk_topics": sorted(topic_risk.items(), key=lambda kv: kv[1], reverse=True)[:5],
        "top_customers": risk_rows[:10],
        "trend": [(d, by_day[d], neg_by_day[d]) for d in sorted(by_day)],
    }
