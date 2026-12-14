"""Background loop: every SYNC_INTERVAL_MINUTES sync + analyse each brand (FR-03, 30-minute alert budget),
check topic anomalies, and send weekly reports when due (Monday 9 a.m. brand time)."""
import logging
import time

from . import alerts, db, report
from .analysis.pipeline import Engine, analyze_pending
from .config import settings
from .sync import sync_with_retry

log = logging.getLogger(__name__)


def tick(conn, engine: Engine | None = None) -> None:
    engine = engine or Engine()
    for t in conn.execute("SELECT * FROM tenants ORDER BY id").fetchall():
        res = sync_with_retry(conn, t["id"], backfill=(t["backfill_status"] != "done"))
        log.info("tenant %s sync: %s", t["id"], res)
        log.info("tenant %s analysis: %s", t["id"], analyze_pending(conn, t["id"], engine))
        fresh = db.tenant(conn, t["id"])
        alerts.topic_anomalies(conn, fresh)
        if report.due(fresh):
            report.send(conn, t["id"])
        conn.commit()


def run_forever() -> None:
    engine = Engine()
    while True:
        started = time.monotonic()
        conn = db.connect()
        db.init(conn)
        try:
            tick(conn, engine)
        except Exception:  # noqa: BLE001
            log.exception("scheduler tick failed")
        finally:
            conn.close()
        time.sleep(max(5, settings.sync_interval_minutes * 60 - (time.monotonic() - started)))
