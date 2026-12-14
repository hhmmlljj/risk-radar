import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """Fresh database, outbox and mock data directory per test."""
    monkeypatch.chdir(tmp_path)
    from riskradar import config
    object.__setattr__(config.settings, "database_path", str(tmp_path / "t.db"))
    object.__setattr__(config.settings, "outbox_dir", str(tmp_path / "outbox"))
    from riskradar import db
    conn = db.connect(config.settings.database_path)
    db.init(conn)
    yield conn
    conn.close()


def make_tenant(conn, sub="demo-test", n=60, users=("cx@demo-test.com",)):
    from riskradar import mockdata
    from riskradar.cli import add_tenant
    mockdata.generate(sub, n_tickets=n)
    return add_tenant(conn, sub.title(), sub, f"api@{sub}.com", "key-abcdef123", users=list(users))
