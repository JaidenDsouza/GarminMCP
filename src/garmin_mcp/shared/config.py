"""Settings from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    database_url: str
    garmin_tokenstore: str
    initial_sync_days: int
    stale_after_minutes: int


def load_settings() -> Settings:
    data_dir = Path(os.getenv("GARMIN_MCP_HOME", "~/.garmin_mcp")).expanduser()
    return Settings(
        data_dir=data_dir,
        database_url=os.getenv("GARMIN_MCP_DB_URL", f"sqlite:///{data_dir / 'garmin_mcp.db'}"),
        garmin_tokenstore=os.getenv("GARMINTOKENS", str(Path("~/.garminconnect").expanduser())),
        initial_sync_days=int(os.getenv("GARMIN_MCP_INITIAL_SYNC_DAYS", "90")),
        stale_after_minutes=int(os.getenv("GARMIN_MCP_STALE_AFTER_MINUTES", "60")),
    )
