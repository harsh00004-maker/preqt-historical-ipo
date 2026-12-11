import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()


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
    )
