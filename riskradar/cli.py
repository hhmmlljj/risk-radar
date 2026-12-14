"""Command line: python -m riskradar.cli <command>. Run `demo` for a full offline walkthrough."""
import argparse
import json
import logging
import shutil
from datetime import timedelta
from pathlib import Path

from . import alerts, db, mockdata, report, scheduler
from .analysis.pipeline import Engine, analyze_pending
from .config import settings
from .gorgias import source_for
from .security import email_hash, encrypt
from .sync import sync_with_retry
from .timeutil import iso, utcnow


def add_tenant(conn, name, subdomain, email, api_key, tz="America/New_York", users=(), webhook=None) -> int:
    source_for(subdomain, email, api_key).test_connection()
    cur = conn.execute(
        "INSERT INTO tenants (name, gorgias_subdomain, gorgias_email, gorgias_api_key_enc, timezone, slack_webhook, report_recipients) VALUES (?,?,?,?,?,?,?)",
        (name, subdomain, email, encrypt(api_key), tz, webhook, json.dumps(list(users))))
    tid = cur.lastrowid
    db.seed_topics(conn, tid)
    for u in users:
        conn.execute("INSERT OR IGNORE INTO users (email, tenant_id, role) VALUES (?,?,'member')", (u.lower(), tid))
    db.log_admin(conn, "cli", "tenant.create", tid, subdomain)
    conn.commit()
    return tid


def cmd_demo(args):
    if args.reset:
        for p in (Path(settings.database_path), Path(settings.outbox_dir), Path("data/mock_gorgias")):
            if p.is_dir():
                shutil.rmtree(p)
            elif p.exists():
                p.unlink()
    with db.session() as conn:
        engine = Engine()
        conn.execute("INSERT OR IGNORE INTO users (email, role) VALUES ('ops@riskradar.dev', 'internal')")
        brands = [("Acme Apparel", "demo-acme", "America/New_York", 450), ("Bean & Brew Coffee", "demo-beanbrew", "America/Los_Angeles", 300)]
        for name, sub, tz, n in brands:
            if conn.execute("SELECT 1 FROM tenants WHERE gorgias_subdomain=?", (sub,)).fetchone():
                continue
            mockdata.generate(sub, n_tickets=n)
            tid = add_tenant(conn, name, sub, f"api@{sub}.com", "demo-key-123456", tz,
                             users=[f"cx@{sub}.com", f"founder@{sub}.com"])
            conn.execute("UPDATE tenants SET competitors=? WHERE id=?", (json.dumps(mockdata.COMPETITORS), tid))
            print(f"\n== {name}: 90-day backfill")
            print("  ", sync_with_retry(conn, tid, backfill=True))
            print("  ", analyze_pending(conn, tid, engine))
            # demo shortcut: pretend the brand went live 15 minutes ago so the simulated messages count as new
            conn.execute("UPDATE tenants SET live_since=? WHERE id=?", (iso(utcnow() - timedelta(minutes=15)), tid))
            print(f"== {name}: new customer messages arrive after go-live")
            mockdata.simulate_live_activity(sub)
            print("  ", sync_with_retry(conn, tid))
            print("  ", analyze_pending(conn, tid, engine))
            print("  ", alerts.useful_rate(conn, tid))
            print("   weekly report (last full week):", report.send(conn, tid))
    print(f"""
Demo ready. Start the web app:   python -m riskradar.cli serve
Then open {settings.base_url}/login and sign in as:
  ops@riskradar.dev        (internal admin: all brands, review screen, usage)
  cx@demo-acme.com         (brand user: Acme Apparel only)
Magic links are shown on screen in dev mode and saved in {settings.outbox_dir}/.""")


def main(argv=None):
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="riskradar")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("demo", help="offline end-to-end demo with two mock brands")
    d.add_argument("--reset", action="store_true", help="delete existing demo data first")
    sub.add_parser("init-db")
    m = sub.add_parser("mock-data"); m.add_argument("--subdomain", required=True); m.add_argument("--tickets", type=int, default=400)
    a = sub.add_parser("create-admin"); a.add_argument("--email", required=True)
    t = sub.add_parser("add-tenant")
    for f in ("name", "subdomain", "email", "api-key"):
        t.add_argument("--" + f, required=True)
    t.add_argument("--timezone", default="America/New_York"); t.add_argument("--users", default=""); t.add_argument("--slack-webhook")
    s = sub.add_parser("sync"); s.add_argument("--tenant", type=int); s.add_argument("--backfill", action="store_true")
    an = sub.add_parser("analyze"); an.add_argument("--tenant", type=int)
    sl = sub.add_parser("simulate-live", help="add new risky mock messages to a demo brand"); sl.add_argument("--subdomain", required=True)
    r = sub.add_parser("report"); r.add_argument("--tenant", type=int, required=True)
    dc = sub.add_parser("delete-customer", help="privacy deletion request"); dc.add_argument("--tenant", type=int, required=True); dc.add_argument("--email", required=True)
    sub.add_parser("run-scheduler")
    sv = sub.add_parser("serve"); sv.add_argument("--host", default="127.0.0.1"); sv.add_argument("--port", type=int, default=8000)
    args = p.parse_args(argv)

    if args.cmd == "demo":
        return cmd_demo(args)
    if args.cmd == "serve":
        import uvicorn
        return uvicorn.run("riskradar.web.app:app", host=args.host, port=args.port)
    if args.cmd == "run-scheduler":
        return scheduler.run_forever()
    if args.cmd == "mock-data":
        print(mockdata.generate(args.subdomain, args.tickets))
        return
    if args.cmd == "simulate-live":
        print("new tickets:", mockdata.simulate_live_activity(args.subdomain))
        return
    with db.session() as conn:
        tenants = lambda: [r["id"] for r in conn.execute("SELECT id FROM tenants").fetchall()]
        if args.cmd == "init-db":
            print("database ready:", settings.database_path)
        elif args.cmd == "create-admin":
            conn.execute("INSERT OR IGNORE INTO users (email, role) VALUES (?, 'internal')", (args.email.lower(),))
            print("internal admin:", args.email)
        elif args.cmd == "add-tenant":
            users = [u.strip() for u in args.users.split(",") if u.strip()]
            print("tenant id:", add_tenant(conn, args.name, args.subdomain, args.email, args.api_key, args.timezone, users, args.slack_webhook))
        elif args.cmd == "sync":
            for tid in ([args.tenant] if args.tenant else tenants()):
                print(tid, sync_with_retry(conn, tid, backfill=args.backfill))
        elif args.cmd == "analyze":
            for tid in ([args.tenant] if args.tenant else tenants()):
                print(tid, analyze_pending(conn, tid, Engine()))
        elif args.cmd == "report":
            print(report.send(conn, args.tenant))
        elif args.cmd == "delete-customer":
            row = conn.execute("SELECT id FROM customers WHERE tenant_id=? AND email_hash=?",
                               (args.tenant, email_hash(args.email))).fetchone()
            if not row:
                print("no such customer"); return
            cid = row["id"]
            conv_ids = [r["id"] for r in conn.execute("SELECT id FROM conversations WHERE customer_id=?", (cid,))]
            for c in conv_ids:
                conn.execute("DELETE FROM audits WHERE analysis_id IN (SELECT id FROM analyses WHERE conversation_id=?)", (c,))
                conn.execute("DELETE FROM alerts WHERE conversation_id=?", (c,))
                conn.execute("DELETE FROM analyses WHERE conversation_id=?", (c,))
                conn.execute("DELETE FROM conversations WHERE id=?", (c,))
            conn.execute("DELETE FROM alerts WHERE customer_id=?", (cid,))
            conn.execute("DELETE FROM customers WHERE id=?", (cid,))
            db.log_admin(conn, "cli", "customer.delete", args.tenant, f"customer {cid}, {len(conv_ids)} conversations")
            print(f"deleted customer {cid} and {len(conv_ids)} conversations")


if __name__ == "__main__":
    main()
