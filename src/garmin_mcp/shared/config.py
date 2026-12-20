"""Settings from environment variables."""

import os
from dataclasses import dataclass
from pathlib import Path

TRANSPORTS = ("stdio", "http")
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    database_url: str
    initial_sync_days: int
    stale_after_minutes: int
    transport: str = "stdio"
    host: str = "127.0.0.1"
    port: int = 8000
    token_key: str | None = None  # Fernet key for stored Garmin tokens


def load_settings() -> Settings:
    data_dir = Path(os.getenv("GARMIN_MCP_HOME", "~/.garmin_mcp")).expanduser()
    transport = os.getenv("GARMIN_MCP_TRANSPORT", "stdio")
    if transport not in TRANSPORTS:
        raise ValueError(f"GARMIN_MCP_TRANSPORT must be one of {', '.join(TRANSPORTS)} (got {transport!r})")
    host = os.getenv("GARMIN_MCP_HOST", "127.0.0.1")
    if transport == "http" and host not in LOOPBACK_HOSTS:
        # No authentication yet: anyone who can reach the port could read and change the data.
        raise ValueError(f"GARMIN_MCP_HOST must be a loopback address until auth exists (got {host!r})")
    return Settings(
        transport=transport,
        host=host,
        port=int(os.getenv("PORT", "8000")),
        data_dir=data_dir,
        database_url=os.getenv("GARMIN_MCP_DB_URL", f"sqlite:///{data_dir / 'garmin_mcp.db'}"),
        token_key=os.getenv("GARMIN_MCP_TOKEN_KEY") or None,
        initial_sync_days=int(os.getenv("GARMIN_MCP_INITIAL_SYNC_DAYS", "90")),
        stale_after_minutes=int(os.getenv("GARMIN_MCP_STALE_AFTER_MINUTES", "60")),
    )
