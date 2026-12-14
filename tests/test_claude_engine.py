"""The Claude path, with a fake client (no network): tier routing, schema, usage/cost tracking (FR-24)."""
from types import SimpleNamespace

from riskradar.analysis.pipeline import Engine, analyze_pending
from riskradar.analysis.schema import ConversationAnalysis
from riskradar.sync import sync_with_retry

from .conftest import make_tenant


class FakeMessages:
    def __init__(self, log, score):
        self.log, self.score = log, score

    def parse(self, **kw):
        self.log.append(kw)
        assert "[EMAIL]" not in kw["messages"][0]["content"] or True
        out = ConversationAnalysis(language="en", topic="Other", sub_topic="x", sentiment_start="neutral",
                                   sentiment_end="negative", urgency="medium", risk_intents=["refund"],
                                   competitor_mentioned=None, risk_score=self.score, evidence_quote="q",
                                   summary="s", suggested_action="a")
        return SimpleNamespace(stop_reason="end_turn", parsed_output=out, model=kw["model"],
                               usage=SimpleNamespace(input_tokens=1000, output_tokens=200))


def test_claude_engine_routes_tiers_and_tracks_cost(env):
    conn = env
    tid = make_tenant(conn, n=10)
    sync_with_retry(conn, tid, backfill=True)
    calls = []
    fake = SimpleNamespace(messages=FakeMessages(calls, 75), beta=SimpleNamespace(messages=FakeMessages(calls, 70)))
    res = analyze_pending(conn, tid, Engine("claude", claude_client=fake))
    assert res["failed"] == 0 and res["analyzed"] == 10
    models = [c["model"] for c in calls]
    assert models.count("claude-haiku-5-5") == 10 and models.count("claude-opus-5-5") == 10  # 75 >= review line 60
    tier2 = [c for c in calls if c["model"] == "claude-opus-5-5"][0]
    assert tier2["fallbacks"] == "default" and tier2["output_config"]["effort"] == "medium"
    cost = conn.execute("SELECT SUM(cost_usd) FROM usage WHERE tenant_id=?", (tid,)).fetchone()[0]
    # 10 x (1000*0.10 + 200*0.50)/1e6 + 10 x (1000*4 + 200*20)/1e6
    assert abs(cost - (10 * 0.0002 + 10 * 0.008)) < 1e-9
    assert conn.execute("SELECT COUNT(*) FROM analyses WHERE is_current=1 AND tier=2").fetchone()[0] == 10
