"""Two-tier analysis (FR-06, FR-08, FR-10), revenue at risk (FR-12), usage/cost tracking (FR-24)."""
import json
import logging

from pydantic import ValidationError

from .. import alerts, db, notify
from ..config import settings
from ..risk import revenue_at_risk
from ..timeutil import iso, utcnow
from . import rules
from .schema import PROMPT_VERSION, ConversationAnalysis

log = logging.getLogger(__name__)


class Engine:
    """Wraps the configured analyzer; returns (analysis, model, input_tokens, output_tokens)."""

    def __init__(self, kind: str | None = None, claude_client=None):
        self.kind = kind or settings.analyzer
        self._claude = None
        if self.kind == "claude":
            from .claude import ClaudeAnalyzer
            self._claude = ClaudeAnalyzer(claude_client)

    def run(self, text, topics, competitors, language, tier):
        if self._claude:
            return self._claude.analyze(text, topics, competitors, language, tier)
        result = rules.analyze(text, topics, competitors, language, tier)
        return result, f"rules-tier{tier}", 0, 0


def _record_usage(conn, tenant_id: int, model: str, tin: int, tout: int) -> None:
    from .claude import cost_usd
    conn.execute(
        """INSERT INTO usage (tenant_id, date, model, input_tokens, output_tokens, calls, cost_usd)
           VALUES (?,?,?,?,?,1,?)
           ON CONFLICT (tenant_id, date, model) DO UPDATE SET input_tokens=input_tokens+excluded.input_tokens,
               output_tokens=output_tokens+excluded.output_tokens, calls=calls+1, cost_usd=cost_usd+excluded.cost_usd""",
        (tenant_id, utcnow().date().isoformat(), model, tin, tout, cost_usd(model, tin, tout)),
    )


def _run_validated(engine, conn, tenant_id, text, topics, competitors, language, tier, attempts=3):
    last = None
    for _ in range(attempts):
        try:
            result, model, tin, tout = engine.run(text, topics, competitors, language, tier)
            _record_usage(conn, tenant_id, model, tin, tout)
            ConversationAnalysis.model_validate(result.model_dump())  # FR-06: 100% schema-valid
            return result, model
        except (ValidationError, ValueError) as exc:
            last = exc
            log.warning("analysis output invalid, retrying: %s", exc)
    raise RuntimeError(f"analysis failed schema validation {attempts} times: {last}")


def _store(conn, tenant_id, conversation_id, tier, model, a: ConversationAnalysis, revenue) -> int:
    cur = conn.execute(
        """INSERT INTO analyses (tenant_id, conversation_id, tier, model, prompt_version, language, topic, sub_topic,
               sentiment_start, sentiment_end, urgency, risk_intents, competitor_mentioned, risk_score, evidence_quote,
               summary, suggested_action, revenue_at_risk, is_current, reviewed, created_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,?)""",
        (tenant_id, conversation_id, tier, model, PROMPT_VERSION, a.language, a.topic, a.sub_topic, a.sentiment_start,
         a.sentiment_end, a.urgency, json.dumps(a.risk_intents), a.competitor_mentioned, a.risk_score,
         a.evidence_quote, a.summary, a.suggested_action, revenue, 1 if tier == 2 else 0, iso(utcnow())),
    )
    return cur.lastrowid


def analyze_conversation(conn, engine: Engine, tenant, conv) -> int:
    tenant_id = tenant["id"]
    topics = [t["name"] for t in db.topics_for(conn, tenant_id)]
    competitors = db.jloads(tenant["competitors"], [])
    lang = tenant["summary_language"]
    order_value = None
    if conv["customer_id"]:
        row = conn.execute("SELECT order_value_12m FROM customers WHERE id=? AND tenant_id=?",
                           (conv["customer_id"], tenant_id)).fetchone()
        order_value = row["order_value_12m"] if row else None

    first, model1 = _run_validated(engine, conn, tenant_id, conv["redacted_text"], topics, competitors, lang, 1)
    current_id = _store(conn, tenant_id, conv["id"], 1, model1, first, revenue_at_risk(first.risk_score, order_value))
    if first.risk_score >= tenant["review_line"]:
        second, model2 = _run_validated(engine, conn, tenant_id, conv["redacted_text"], topics, competitors, lang, 2)
        # FR-08: the review result overrides the first pass; both rows are kept
        current_id = _store(conn, tenant_id, conv["id"], 2, model2, second, revenue_at_risk(second.risk_score, order_value))
    conn.execute("UPDATE analyses SET is_current = (id = ?) WHERE conversation_id = ? AND tenant_id = ?",
                 (current_id, conv["id"], tenant_id))
    conn.execute("UPDATE conversations SET analyzed_hash = content_hash WHERE id = ?", (conv["id"],))
    return current_id


def analyze_pending(conn, tenant_id: int, engine: Engine | None = None, send_alerts: bool = True) -> dict:
    """FR-10: anything whose content changed since its last analysis (e.g. the customer replied) is re-analysed."""
    engine = engine or Engine()
    tenant = db.tenant(conn, tenant_id)
    pending = conn.execute(
        """SELECT * FROM conversations WHERE tenant_id=? AND (analyzed_hash IS NULL OR analyzed_hash != content_hash)
           ORDER BY updated_at""", (tenant_id,)).fetchall()
    done, failed, alerted = 0, 0, 0
    for conv in pending:
        try:
            analysis_id = analyze_conversation(conn, engine, tenant, conv)
            done += 1
            if send_alerts and alerts.evaluate(conn, tenant, conv, analysis_id):
                alerted += 1
        except Exception as exc:  # noqa: BLE001
            failed += 1
            log.exception("analysis failed for conversation %s", conv["id"])
            if failed == 3:
                notify.internal(f"Analysis failing for tenant {tenant_id}: {exc}")
        if done % 50 == 0:
            conn.commit()
    conn.commit()
    return {"analyzed": done, "failed": failed, "alerts": alerted}
