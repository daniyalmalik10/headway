"""Settings, read from HEADWAY_* environment variables."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HEADWAY_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://headway:headway@localhost:5432/headway"

    # --- VBB GTFS-Realtime. Terms: <= 7 req/min with compression, real User-Agent.
    feed_url: str = "https://production.gtfsrt.vbb.de/data"
    user_agent: str = Field(
        default="headway/0.1 (+https://github.com/your-user/headway; contact: you@example.com)",
        description="VBB blocks library default user agents; put real contact details here.",
    )
    poll_interval_s: float = 10.0
    max_requests_per_minute: int = 7
    request_timeout_s: float = 20.0

    # --- static GTFS (schedules, stops, which routes are rail)
    static_gtfs_url: str = "https://www.vbb.de/vbbgtfs"
    static_gtfs_path: Path = Path("data/static/vbb-gtfs.zip")
    # GTFS route types to keep: 1 subway, 2 rail, 100-117 rail (extended), 400-405 urban rail.
    route_types: list[int] = [1, 2, 100, 102, 103, 106, 109, 400, 401, 402, 403]

    # --- processing
    finalize_grace_s: int = 90
    processor_batch_size: int = 500
    archive_dir: Path = Path("data/archive")
    archive_flush_events: int = 20_000
    archive_flush_seconds: int = 600
    event_retention_days: int = 7

    # --- model
    model_dir: Path = Path("data/model")
    scorecard_path: Path = Path("data/model/scorecard.json")

    # --- api
    cors_origins: list[str] = ["*"]
    metrics_port: int = 9100


@lru_cache
def get_settings() -> Settings:
    return Settings()
