import json
from datetime import timedelta

from riskradar import alerts, db, mockdata, report
from riskradar.analysis import rules
from riskradar.analysis.pipeline import Engine, analyze_pending
from riskradar.analysis.schema import ConversationAnalysis
from riskradar.redact import contains_pii, redact
from riskradar.risk import fmt_money, revenue_at_risk
from riskradar.sync import assemble, order_stats, sync_with_retry
from riskradar.timeutil import iso, utcnow

from .conftest import make_tenant


def test_redaction_removes_all_fr07_categories():
    text = ("Email me at jane.doe@gmail.com or call (415) 555-0134 / +44 20 7946 0958. "
            "Ship to 742 Evergreen Terrace, Springfield, IL 62704. Card 4242 4242 4242 4242.")
    out = redact(text, ["Jane Doe"])
    assert not contains_pii(out)
    for token in ("[EMAIL]", "[PHONE]", "[ADDRESS]", "[CARD]"):
        assert token in out
    assert "Order #10234 for $129.00" == redact("Order #10234 for $129.00")  # no false positives on orders/prices


def test_revenue_at_risk_formula():
    assert revenue_at_risk(80, 500.0) == 400.0
    assert revenue_at_risk(35, 129.99) == 45.5
    assert revenue_at_risk(90, None) is None
    assert fmt_money(None) == "amount unknown"


def test_order_stats_uses_last_12_months_only():
    now = utcnow()
    cust = {"integrations": {"6": {"__integration_type__": "shopify", "customer": {"orders_count": 3}, "orders": [
        {"created_at": iso(now - timedelta(days=10)), "total_price": "100.00"},
        {"created_at": iso(now - timedelta(days=200)), "total_price": "50.00"},
        {"created_at": iso(now - timedelta(days=400)), "total_price": "999.00"}]}}}
    assert order_stats(cust) == (3, 150.0, 100.0)
    assert order_stats({"integrations": {}}) == (None, None, None)


def test_assemble_orders_and_labels_turns():
    msgs = [
        {"id": 2, "created_datetime": "2026-11-02T10:00:00+00:00", "from_agent": True, "via": "helpdesk", "body_text": "Sorry!"},
        {"id": 1, "created_datetime": "2026-11-02T09:00:00+00:00", "from_agent": False, "body_text": "Where is it? jo@x.com"},
        {"id": 3, "created_datetime": "2026-11-02T09:01:00+00:00", "from_agent": True, "via": "rule", "body_text": "Auto reply"},
    ]
    text, last_customer = assemble({}, msgs, [])
    lines = text.splitlines()
    assert [l.split("] ")[1].split(":")[0] for l in lines] == ["CUSTOMER", "BOT", "AGENT"]
    assert "[EMAIL]" in lines[0] and last_customer == "2026-11-02T09:00:00+00:00"


def test_rules_output_passes_schema_and_scores_sensibly():
    risky = rules.analyze("[2026-11-02 09:00] CUSTOMER: Refund me today or I'm disputing the charge with my bank. Ridiculous.",
                          ["Billing and payments", "Other"], [], "en")
    calm = rules.analyze("[2026-11-02 09:00] CUSTOMER: Love the mug, thanks so much!", ["Praise", "Other"], [], "zh")
    ConversationAnalysis.model_validate(risky.model_dump())
    assert risky.risk_score >= 85 and "chargeback" in risky.risk_intents and risky.urgency == "high"
    assert calm.risk_score < 20 and calm.risk_intents == [] and "无" in calm.suggested_action


def test_backfill_does_not_alert_then_live_messages_do_and_dedupe(env):
    conn = env
    tid = make_tenant(conn)
    sync_with_retry(conn, tid, backfill=True)
    res = analyze_pending(conn, tid, Engine("rules"))
    assert res["analyzed"] > 0 and res["alerts"] == 0  # history never alerts
    conn.execute("UPDATE tenants SET live_since=?, alert_dollar_threshold=0 WHERE id=?",
                 (iso(utcnow() - timedelta(minutes=15)), tid))
    mockdata.simulate_live_activity("demo-test")
    sync_with_retry(conn, tid)
    res = analyze_pending(conn, tid, Engine("rules"))
    assert res["alerts"] >= 1
    # FR-15: the same customer + issue again within 24h updates the existing alert instead of posting a new one
    alert = conn.execute("SELECT * FROM alerts WHERE tenant_id=? AND type='customer' ORDER BY id LIMIT 1", (tid,)).fetchone()
    conv = conn.execute("SELECT * FROM conversations WHERE id=?", (alert["conversation_id"],)).fetchone()
    n_before = conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0]
    count_before = alert["trigger_count"]  # >1 if the mock picked the same customer twice
    conn.execute("UPDATE conversations SET content_hash='changed' WHERE id=?", (conv["id"],))
    analyze_pending(conn, tid, Engine("rules"))
    assert conn.execute("SELECT COUNT(*) FROM alerts").fetchone()[0] == n_before
    assert conn.execute("SELECT trigger_count FROM alerts WHERE id=?", (alert["id"],)).fetchone()[0] == count_before + 1


def test_two_tier_review_overrides_and_keeps_both(env):
    conn = env
    tid = make_tenant(conn)
    sync_with_retry(conn, tid, backfill=True)
    analyze_pending(conn, tid, Engine("rules"))
    conv = conn.execute("""SELECT conversation_id FROM analyses WHERE tenant_id=? AND tier=2 LIMIT 1""", (tid,)).fetchone()
    rows = conn.execute("SELECT tier, is_current FROM analyses WHERE conversation_id=? ORDER BY tier", (conv[0],)).fetchall()
    assert [(r[0], r[1]) for r in rows] == [(1, 0), (2, 1)]
    low = conn.execute("SELECT COUNT(*) FROM analyses WHERE tenant_id=? AND tier=1 AND is_current=1 AND risk_score>=60", (tid,)).fetchone()[0]
    assert low == 0  # everything at/above the review line went to tier 2


def test_reanalysis_when_customer_replies(env):
    conn = env
    tid = make_tenant(conn)
    sync_with_retry(conn, tid, backfill=True)
    analyze_pending(conn, tid, Engine("rules"))
    assert analyze_pending(conn, tid, Engine("rules"))["analyzed"] == 0  # nothing changed
    g = mockdata.Generator.load("demo-test")
    t = g.data["tickets"][0]
    cust = next(c for c in g.data["customers"] if c["id"] == t["customer"]["id"])
    g._msg(t, cust, "Never buying again, switching to Brightwear.", utcnow(), False)
    g.save()
    sync_with_retry(conn, tid)
    assert analyze_pending(conn, tid, Engine("rules"))["analyzed"] == 1


def test_weekly_report_matches_web_figures(env):
    from riskradar import metrics
    conn = env
    tid = make_tenant(conn)
    sync_with_retry(conn, tid, backfill=True)
    analyze_pending(conn, tid, Engine("rules"))
    html, ctx = report.build(conn, tid)
    t = db.tenant(conn, tid)
    s, e = metrics.week_window(t["timezone"], weeks_back=1)
    assert ctx["cur"]["total_at_risk"] == metrics.total_at_risk(metrics.at_risk_customers(conn, tid, s, e))
    assert fmt_money(ctx["cur"]["total_at_risk"]) in html


def test_feedback_tokens_are_tenant_bound(env):
    conn = env
    tid = make_tenant(conn)
    conn.execute("INSERT INTO alerts (tenant_id, type, sent_at, updated_at) VALUES (?, 'customer', ?, ?)", (tid, iso(utcnow()), iso(utcnow())))
    aid = conn.execute("SELECT max(id) FROM alerts").fetchone()[0]
    assert not alerts.record_feedback(conn, tid + 1, aid, "useful")
    assert alerts.record_feedback(conn, tid, aid, "useful")
    assert alerts.useful_rate(conn, tid)["useful_rate"] == 1.0
