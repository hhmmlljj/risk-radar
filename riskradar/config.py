import os
from dataclasses import dataclass
from pathlib import Path


def _load_dotenv() -> None:
    path = Path(".env")
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()


@dataclass(frozen=True)
class Settings:
    secret_key: str = os.environ.get("APP_SECRET_KEY", "dev-secret-change-me")
    base_url: str = os.environ.get("APP_BASE_URL", "http://localhost:8000").rstrip("/")
    database_path: str = os.environ.get("DATABASE_PATH", "data/riskradar.db")
    outbox_dir: str = os.environ.get("OUTBOX_DIR", "data/outbox")
    analyzer: str = os.environ.get("ANALYZER", "rules")
    tier1_model: str = os.environ.get("TIER1_MODEL", "claude-haiku-5-5")
    tier2_model: str = os.environ.get("TIER2_MODEL", "claude-opus-5-5")
    internal_slack_webhook: str = os.environ.get("INTERNAL_SLACK_WEBHOOK", "")
    smtp_host: str = os.environ.get("SMTP_HOST", "")
    smtp_port: int = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user: str = os.environ.get("SMTP_USER", "")
    smtp_password: str = os.environ.get("SMTP_PASSWORD", "")
    smtp_from: str = os.environ.get("SMTP_FROM", "reports@example.com")
    dev_show_magic_link: bool = os.environ.get("DEV_SHOW_MAGIC_LINK", "1") == "1"
    gorgias_calls_per_second: float = float(os.environ.get("GORGIAS_CALLS_PER_SECOND", "1.0"))
    sync_interval_minutes: int = int(os.environ.get("SYNC_INTERVAL_MINUTES", "15"))
    backfill_days: int = int(os.environ.get("BACKFILL_DAYS", "90"))


settings = Settings()
