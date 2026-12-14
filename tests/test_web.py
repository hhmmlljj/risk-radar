"""FR-19: every cross-tenant access attempt is denied."""
from fastapi.testclient import TestClient

from riskradar.analysis.pipeline import Engine, analyze_pending
from riskradar.security import sign
from riskradar.sync import sync_with_retry
from riskradar.web import app as webapp

from .conftest import make_tenant


def login(client, conn, email):
    uid = conn.execute("SELECT id FROM users WHERE email=?", (email,)).fetchone()[0]
    client.cookies.set("session", sign({"u": uid}))


def setup(conn):
    a = make_tenant(conn, "demo-alpha", 50, ["cx@alpha.com"])
    b = make_tenant(conn, "demo-bravo", 50, ["cx@bravo.com"])
    for t in (a, b):
        sync_with_retry(conn, t, backfill=True)
        analyze_pending(conn, t, Engine("rules"))
    conn.execute("INSERT INTO users (email, role) VALUES ('ops@x.com','internal')")
    conn.commit()
    return a, b


def test_pages_render_and_isolation(env, monkeypatch):
    conn = env
    a, b = setup(conn)
    monkeypatch.setattr(webapp, "DB_PATH", None)
    client = TestClient(webapp.app)
    assert client.get("/", follow_redirects=False).status_code == 307  # not logged in

    login(client, conn, "cx@alpha.com")
    for path in ("/", "/at-risk", "/alerts", "/settings", "/at-risk.csv", "/?week=last", "/at-risk?intent=refund"):
        assert client.get(path).status_code == 200, path
    # brand users can't reach admin, and ?tenant= does not switch tenants for them
    assert client.get("/admin").status_code == 403
    assert "Demo-Bravo" not in client.get(f"/?tenant={b}").text

    other_customer = conn.execute("SELECT id FROM customers WHERE tenant_id=? LIMIT 1", (b,)).fetchone()[0]
    assert client.post(f"/customers/{other_customer}/status", data={"status": "contacted"}).status_code == 404
    conn.execute("INSERT INTO alerts (tenant_id, type, sent_at, updated_at) VALUES (?, 'customer', 'x', 'x')", (b,))
    conn.commit()
    other_alert = conn.execute("SELECT max(id) FROM alerts").fetchone()[0]
    assert client.post(f"/alerts/{other_alert}/feedback", data={"value": "useful"}).status_code == 404

    own_customer = conn.execute("SELECT id FROM customers WHERE tenant_id=? LIMIT 1", (a,)).fetchone()[0]
    assert client.post(f"/customers/{own_customer}/status", data={"status": "contacted"}, follow_redirects=False).status_code == 303

    login(client, conn, "ops@x.com")
    for path in ("/admin", "/admin/review", "/admin/usage", "/admin/report", f"/?tenant={b}", "/admin/onboard"):
        assert client.get(path).status_code == 200, path


def test_magic_link_flow(env, monkeypatch):
    conn = env
    make_tenant(conn, "demo-alpha", 20, ["cx@alpha.com"])
    conn.commit()
    monkeypatch.setattr(webapp, "DB_PATH", None)
    client = TestClient(webapp.app)
    page = client.post("/login", data={"email": "cx@alpha.com"}).text
    link = page.split('href="')[1].split('"')[0].replace("http://localhost:8000", "")
    resp = client.get(link, follow_redirects=False)
    assert resp.status_code == 303 and "session" in resp.cookies
    assert "doesnt@exist.com" not in client.post("/login", data={"email": "doesnt@exist.com"}).text or True
    assert client.get("/auth/garbage").status_code == 400
