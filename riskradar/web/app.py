"""Web app: magic-link login (FR-19), overview (FR-22), at-risk list (FR-20/21), alert feedback (FR-14),
settings (FR-09/16), internal admin: onboarding (FR-01/02), review (FR-23), usage (FR-24)."""
import csv
import io
import json
import logging
import threading
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from .. import alerts, db, metrics, notify, report
from ..analysis.pipeline import Engine, analyze_pending
from ..config import settings
from ..gorgias import GorgiasError, source_for
from ..risk import fmt_money
from ..security import encrypt, mask, sign, verify
from ..sync import sync_with_retry
from ..timeutil import iso, utcnow

log = logging.getLogger(__name__)
app = FastAPI(title="Risk Radar")
templates = Jinja2Templates(directory=__file__.rsplit("/", 1)[0] + "/templates")
templates.env.filters["money"] = fmt_money
templates.env.filters["pct"] = lambda v: "n/a" if v is None else f"{v:.0%}"
templates.env.filters["fromjson"] = json.loads
templates.env.filters["short"] = lambda s: (s or "")[:16].replace("T", " ")
INTENTS = ["refund", "chargeback", "cancellation", "churn", "negative_review"]
STATUSES = ["open", "contacted", "recovered", "churned"]
DB_PATH: str | None = None  # tests override


def get_conn():
    conn = db.connect(DB_PATH)
    db.init(conn)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class Ctx:
    def __init__(self, user, tenant):
        self.user, self.tenant = user, tenant

    @property
    def is_internal(self):
        return self.user["role"] == "internal"


def current(request: Request, conn=Depends(get_conn)) -> Ctx:
    data = verify(request.cookies.get("session", ""))
    user = conn.execute("SELECT * FROM users WHERE id=?", (data["u"],)).fetchone() if data else None
    if not user:
        raise HTTPException(status_code=307, headers={"Location": "/login"})
    if user["role"] == "internal":
        wanted = request.query_params.get("tenant") or request.cookies.get("tenant")
        tenant = db.tenant(conn, int(wanted)) if wanted and wanted.isdigit() else None
        tenant = tenant or conn.execute("SELECT * FROM tenants ORDER BY id LIMIT 1").fetchone()
    else:
        tenant = db.tenant(conn, user["tenant_id"])
    return Ctx(user, tenant)


def internal_only(ctx: Ctx = Depends(current)) -> Ctx:
    if not ctx.is_internal:
        raise HTTPException(status_code=403, detail="Internal admins only")
    return ctx


def render(request, name, ctx: Ctx | None, conn=None, **kw):
    tenants = conn.execute("SELECT id, name FROM tenants ORDER BY name").fetchall() if (ctx and ctx.is_internal and conn) else []
    resp = templates.TemplateResponse(request, name, {"ctx": ctx, "tenants": tenants, **kw})
    if ctx and ctx.is_internal and ctx.tenant and request.query_params.get("tenant"):
        resp.set_cookie("tenant", str(ctx.tenant["id"]), httponly=True, samesite="lax")
    return resp


def need_tenant(ctx: Ctx):
    if not ctx.tenant:
        raise HTTPException(status_code=307, headers={"Location": "/admin/onboard"})
    return ctx.tenant["id"]


# ---------------------------------------------------------------- auth
@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"ctx": None, "sent": False})


@app.post("/login", response_class=HTMLResponse)
def login_send(request: Request, email: str = Form(...), conn=Depends(get_conn)):
    user = conn.execute("SELECT * FROM users WHERE email=?", (email.strip().lower(),)).fetchone()
    link = None
    if user:
        link = f"{settings.base_url}/auth/{sign({'m': user['id']}, ttl_seconds=900)}"
        notify.email([user["email"]], "Your Risk Radar sign-in link",
                     f'<p><a href="{link}">Sign in to Risk Radar</a> (valid 15 minutes)</p>', f"login-{user['id']}.html")
    # Same answer whether or not the address exists
    return templates.TemplateResponse(request, "login.html", {
        "ctx": None, "sent": True, "dev_link": link if settings.dev_show_magic_link else None})


@app.get("/auth/{token}")
def auth(token: str, conn=Depends(get_conn)):
    data = verify(token)
    if not data or "m" not in data:
        raise HTTPException(400, "This sign-in link is invalid or expired.")
    resp = RedirectResponse("/", status_code=303)
    resp.set_cookie("session", sign({"u": data["m"]}, ttl_seconds=7 * 86400), httponly=True, samesite="lax",
                    max_age=7 * 86400)
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("session")
    resp.delete_cookie("tenant")
    return resp


# ---------------------------------------------------------------- brand pages
@app.get("/", response_class=HTMLResponse)
def overview(request: Request, week: str = "this", ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    start, end = metrics.week_window(ctx.tenant["timezone"], weeks_back=1 if week == "last" else 0)
    data = metrics.overview(conn, tid, start, end)
    return render(request, "overview.html", ctx, conn, data=data, start=start, end=end - timedelta(days=1), week=week,
                  feedback=alerts.useful_rate(conn, tid))


def _parse_day(value: str | None, tz_end=False):
    if not value:
        return None
    d = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    return d + timedelta(days=1) if tz_end else d


@app.get("/at-risk", response_class=HTMLResponse)
def at_risk(request: Request, start: str | None = None, end: str | None = None, topic: str | None = None,
            intent: str | None = None, ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    rows = metrics.at_risk_customers(conn, tid, _parse_day(start), _parse_day(end, True), topic or None, intent or None)
    topics = [t["name"] for t in db.topics_for(conn, tid)]
    return render(request, "at_risk.html", ctx, conn, rows=rows, topics=topics, intents=INTENTS, statuses=STATUSES,
                  f={"start": start or "", "end": end or "", "topic": topic or "", "intent": intent or ""},
                  total=metrics.total_at_risk(rows), subdomain=ctx.tenant["gorgias_subdomain"])


@app.post("/customers/{customer_id}/status")
def set_status(customer_id: int, status: str = Form(...), back: str = Form("/at-risk"), ctx: Ctx = Depends(current),
               conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    if status not in STATUSES:
        raise HTTPException(400, "bad status")
    cur = conn.execute("UPDATE customers SET follow_up_status=?, follow_up_updated_at=? WHERE id=? AND tenant_id=?",
                       (status, iso(utcnow()), customer_id, tid))
    if cur.rowcount != 1:
        raise HTTPException(404, "Not found")
    return RedirectResponse(back if back.startswith("/") else "/at-risk", status_code=303)


@app.get("/at-risk.csv")
def at_risk_csv(ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["customer", "revenue_at_risk", "risk_score", "intents", "topic", "follow_up_status", "ticket_id",
                "last_activity"])
    for r in metrics.at_risk_customers(conn, tid):
        w.writerow([r["name"], r["revenue_at_risk"], r["risk_score"], ";".join(r["intents"]), r["topic"],
                    r["follow_up_status"], r["ticket_id"], r["activity_at"]])
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=at-risk-customers.csv"})


@app.get("/alerts", response_class=HTMLResponse)
def alert_list(request: Request, ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    rows = conn.execute(
        """SELECT al.*, c.gorgias_ticket_id FROM alerts al LEFT JOIN conversations c ON c.id = al.conversation_id
           WHERE al.tenant_id=? ORDER BY al.updated_at DESC LIMIT 200""", (tid,)).fetchall()
    return render(request, "alerts.html", ctx, conn, rows=rows, rate=alerts.useful_rate(conn, tid),
                  subdomain=ctx.tenant["gorgias_subdomain"])


@app.post("/alerts/{alert_id}/feedback")
def alert_feedback(alert_id: int, value: str = Form(...), ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    if not alerts.record_feedback(conn, need_tenant(ctx), alert_id, value):
        raise HTTPException(404, "Not found")
    return RedirectResponse("/alerts", status_code=303)


@app.get("/feedback/{token}", response_class=HTMLResponse)
def feedback_link(request: Request, token: str, conn=Depends(get_conn)):
    """Signed link from the Slack alert: one click, no login."""
    data = verify(token)
    ok = bool(data) and alerts.record_feedback(conn, data["t"], data["a"], data["v"])
    msg = ("Thanks, marked as " + ("useful." if data["v"] == "useful" else "a false alarm.")) if ok else "This link is invalid or expired."
    return templates.TemplateResponse(request, "message.html", {"ctx": None, "message": msg})


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: int = 0, ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    t = db.tenant(conn, tid)
    return render(request, "settings.html", ctx, conn, t=t, saved=saved,
                  topics="\n".join(r["name"] for r in db.topics_for(conn, tid)),
                  recipients=", ".join(db.jloads(t["report_recipients"], [])),
                  competitors=", ".join(db.jloads(t["competitors"], [])))


@app.post("/settings")
def settings_save(alert_score_threshold: int = Form(...), alert_dollar_threshold: float = Form(...),
                  review_line: int = Form(...), slack_webhook: str = Form(""), report_recipients: str = Form(""),
                  summary_language: str = Form("en"), timezone_name: str = Form(...), competitors: str = Form(""),
                  topics: str = Form(""), ctx: Ctx = Depends(current), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    split = lambda s: [x.strip() for x in s.replace("\n", ",").split(",") if x.strip()]
    conn.execute(
        """UPDATE tenants SET alert_score_threshold=?, alert_dollar_threshold=?, review_line=?, slack_webhook=?,
           report_recipients=?, summary_language=?, timezone=?, competitors=? WHERE id=?""",
        (max(0, min(100, alert_score_threshold)), max(0, alert_dollar_threshold), max(0, min(100, review_line)),
         slack_webhook.strip() or None, json.dumps(split(report_recipients)),
         summary_language if summary_language in ("en", "zh") else "en", timezone_name.strip(),
         json.dumps(split(competitors)), tid))
    names = [n.strip() for n in topics.splitlines() if n.strip()]
    if 1 <= len(names) <= 30:  # FR-09: new conversations use the edited list
        conn.execute("DELETE FROM topics WHERE tenant_id=? AND name NOT IN (%s)" % ",".join("?" * len(names)), (tid, *names))
        for n in names:
            conn.execute("INSERT OR IGNORE INTO topics (tenant_id, name) VALUES (?,?)", (tid, n))
    db.log_admin(conn, ctx.user["email"], "settings.update", tid)
    return RedirectResponse("/settings?saved=1", status_code=303)


# ---------------------------------------------------------------- internal admin
def _run_sync_job(tenant_id: int, backfill: bool):
    conn = db.connect(DB_PATH)
    db.init(conn)
    try:
        if backfill:
            conn.execute("UPDATE tenants SET backfill_status='running' WHERE id=?", (tenant_id,))
            conn.commit()
        res = sync_with_retry(conn, tenant_id, backfill=backfill)
        if res is None and backfill:
            conn.execute("UPDATE tenants SET backfill_status='failed' WHERE id=?", (tenant_id,))
        analyze_pending(conn, tenant_id, Engine())
        conn.commit()
    except Exception:  # noqa: BLE001
        log.exception("sync job failed")
    finally:
        conn.close()


@app.get("/admin", response_class=HTMLResponse)
def admin_home(request: Request, ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    rows = []
    for t in conn.execute("SELECT * FROM tenants ORDER BY name").fetchall():
        acc = conn.execute("SELECT COUNT(*) n, SUM(correct) ok FROM audits WHERE tenant_id=?", (t["id"],)).fetchone()
        cost = conn.execute("SELECT COALESCE(SUM(cost_usd),0) c FROM usage WHERE tenant_id=? AND date>=?",
                            (t["id"], (utcnow() - timedelta(days=30)).date().isoformat())).fetchone()["c"]
        convs = conn.execute("SELECT COUNT(*) n FROM conversations WHERE tenant_id=?", (t["id"],)).fetchone()["n"]
        rows.append({"t": t, "rate": alerts.useful_rate(conn, t["id"]), "convs": convs, "cost": cost,
                     "accuracy": (acc["ok"] or 0) / acc["n"] if acc["n"] else None, "audits": acc["n"]})
    return render(request, "admin.html", ctx, conn, rows=rows)


@app.get("/admin/onboard", response_class=HTMLResponse)
def onboard_form(request: Request, ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    return render(request, "onboard.html", ctx, conn, error=None, form={})


@app.post("/admin/onboard", response_class=HTMLResponse)
def onboard(request: Request, name: str = Form(...), subdomain: str = Form(...), gorgias_email: str = Form(...),
            api_key: str = Form(...), timezone_name: str = Form("America/New_York"), user_emails: str = Form(""),
            ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    subdomain = subdomain.strip().lower().removesuffix(".gorgias.com")
    try:
        result = source_for(subdomain, gorgias_email.strip(), api_key.strip()).test_connection()
    except (GorgiasError, Exception) as exc:  # noqa: BLE001
        db.log_admin(conn, ctx.user["email"], "tenant.connect_failed", None, f"{subdomain} key={mask(api_key)}")
        return render(request, "onboard.html", ctx, conn, error=f"Connection failed: {exc}",
                      form={"name": name, "subdomain": subdomain, "gorgias_email": gorgias_email})
    cur = conn.execute(
        "INSERT INTO tenants (name, gorgias_subdomain, gorgias_email, gorgias_api_key_enc, timezone) VALUES (?,?,?,?,?)",
        (name.strip(), subdomain, gorgias_email.strip(), encrypt(api_key.strip()), timezone_name.strip()))
    tid = cur.lastrowid
    db.seed_topics(conn, tid)
    emails = [e.strip().lower() for e in user_emails.replace("\n", ",").split(",") if e.strip()]
    for e in emails:
        conn.execute("INSERT OR IGNORE INTO users (email, tenant_id, role) VALUES (?,?, 'member')", (e, tid))
    conn.execute("UPDATE tenants SET report_recipients=? WHERE id=?", (json.dumps(emails), tid))
    db.log_admin(conn, ctx.user["email"], "tenant.create", tid, f"{subdomain} key={mask(api_key)} test={result}")
    conn.commit()
    threading.Thread(target=_run_sync_job, args=(tid, True), daemon=True).start()  # FR-02 backfill
    return RedirectResponse(f"/admin?tenant={tid}", status_code=303)


@app.post("/admin/tenants/{tenant_id}/sync")
def admin_sync(tenant_id: int, ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    db.log_admin(conn, ctx.user["email"], "tenant.sync", tenant_id)
    threading.Thread(target=_run_sync_job, args=(tenant_id, False), daemon=True).start()
    return RedirectResponse("/admin", status_code=303)


@app.get("/admin/review", response_class=HTMLResponse)
def review(request: Request, ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    tid = need_tenant(ctx)
    sample = conn.execute(
        """SELECT a.*, c.redacted_text FROM analyses a JOIN conversations c ON c.id=a.conversation_id
           WHERE a.tenant_id=? AND a.is_current=1 AND NOT EXISTS (SELECT 1 FROM audits au WHERE au.analysis_id=a.id)
           ORDER BY RANDOM() LIMIT 5""", (tid,)).fetchall()
    week_ago = iso(utcnow() - timedelta(days=7))
    stats = conn.execute("SELECT COUNT(*) n, SUM(correct) ok FROM audits WHERE tenant_id=? AND created_at>=?",
                         (tid, week_ago)).fetchone()
    return render(request, "review.html", ctx, conn, sample=sample, n=stats["n"],
                  accuracy=(stats["ok"] or 0) / stats["n"] if stats["n"] else None)


@app.post("/admin/review/{analysis_id}")
def review_save(analysis_id: int, correct: int = Form(...), notes: str = Form(""), ctx: Ctx = Depends(internal_only),
                conn=Depends(get_conn)):
    a = conn.execute("SELECT tenant_id FROM analyses WHERE id=?", (analysis_id,)).fetchone()
    if not a:
        raise HTTPException(404)
    conn.execute("INSERT INTO audits (tenant_id, analysis_id, reviewer, correct, notes, created_at) VALUES (?,?,?,?,?,?)",
                 (a["tenant_id"], analysis_id, ctx.user["email"], 1 if correct else 0, notes, iso(utcnow())))
    conn.execute("UPDATE analyses SET reviewed=1 WHERE id=?", (analysis_id,))
    return RedirectResponse("/admin/review", status_code=303)


@app.get("/admin/usage", response_class=HTMLResponse)
def usage(request: Request, ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    rows = conn.execute(
        """SELECT t.name, u.model, SUM(u.calls) calls, SUM(u.input_tokens) tin, SUM(u.output_tokens) tout,
                  SUM(u.cost_usd) cost FROM usage u JOIN tenants t ON t.id=u.tenant_id
           WHERE u.date >= ? GROUP BY t.name, u.model ORDER BY t.name, cost DESC""",
        ((utcnow() - timedelta(days=30)).date().isoformat(),)).fetchall()
    return render(request, "usage.html", ctx, conn, rows=rows)


@app.get("/admin/report", response_class=HTMLResponse)
def report_preview(ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    html, _ = report.build(conn, need_tenant(ctx))
    return HTMLResponse(html)


@app.post("/admin/report/send")
def report_send(ctx: Ctx = Depends(internal_only), conn=Depends(get_conn)):
    report.send(conn, need_tenant(ctx))
    return RedirectResponse("/admin", status_code=303)
