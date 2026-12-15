import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


class MissingCredentials(RuntimeError):
    """Raised when staging API credentials are required but not configured."""


@dataclass(frozen=True)
class Settings:
    database_url: str
    user_agent: str
    request_timeout: int
    request_min_interval: float
    json_out_dir: Path
    raw_data_dir: Path
    cache_dir: Path
    log_dir: Path
    log_level: str
    preqt_base_url: str = "https://apistaging.preqt.club"
    preqt_email: str = ""
    preqt_password: str = ""
    state_db_path: Path = Path("data/state.sqlite")
    anthropic_api_key: str = ""
    llm_model: str = "claude-sonnet-4-6"


def require_credentials(settings: Settings) -> None:
    """Validate Preqt credentials before a non-dry-run staging push."""
    if not settings.preqt_email or not settings.preqt_password:
        raise MissingCredentials(
            "PREQT_EMAIL and PREQT_PASSWORD must be set in .env to push to staging "
            "(not needed for enrich or post --dry-run)"
        )


def load_settings() -> Settings:
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL",
            "postgresql+psycopg://postgres:postgres@localhost:5432/preqt_historical",
        ).strip(),
        user_agent=os.environ.get(
            "HTTP_USER_AGENT",
            "preqt-historical-ipo/0.1 (+contact: ops@preqt.club)",
        ),
        request_timeout=int(os.environ.get("REQUEST_TIMEOUT_SECONDS", "30")),
        request_min_interval=float(os.environ.get("REQUEST_MIN_INTERVAL_SECONDS", "2.5")),
        json_out_dir=Path(os.environ.get("JSON_OUT_DIR", "data/json")),
        raw_data_dir=Path(os.environ.get("RAW_DATA_DIR", "data/raw")),
        cache_dir=Path(os.environ.get("CACHE_DIR", "data/cache")),
        log_dir=Path(os.environ.get("LOG_DIR", "data/logs")),
        log_level=os.environ.get("LOG_LEVEL", "INFO"),
        preqt_base_url=os.environ.get(
            "PREQT_BASE_URL", "https://apistaging.preqt.club"
        ).rstrip("/"),
        preqt_email=os.environ.get("PREQT_EMAIL", "").strip(),
        preqt_password=os.environ.get("PREQT_PASSWORD", "").strip(),
        state_db_path=Path(os.environ.get("STATE_DB_PATH", "data/state.sqlite")),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", "").strip(),
        llm_model=os.environ.get("LLM_MODEL", "claude-sonnet-4-6").strip(),
    )
