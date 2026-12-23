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
    public_url: str | None = None  # e.g. https://garmin.example.com; turns on OAuth over HTTP
    invite_code: str | None = None  # first invite code; after that the admin page changes it
    admin_profile_id: int | None = None  # Garmin profile id of the admin
    trust_proxy: bool = False  # behind Railway's proxy: take the client IP from X-Real-IP

    @property
    def auth_enabled(self) -> bool:
        return self.transport == "http" and self.public_url is not None


def normalize_db_url(url: str) -> str:
    """Railway gives postgresql://...; SQLAlchemy needs the driver named."""
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _database_url(data_dir: Path) -> str:
    url = os.getenv("GARMIN_MCP_DB_URL") or os.getenv("DATABASE_URL")  # DATABASE_URL: set by Railway
    return normalize_db_url(url) if url else f"sqlite:///{data_dir / 'garmin_mcp.db'}"


def _optional_int(name: str) -> int | None:
    value = os.getenv(name)
    return int(value) if value else None


def load_settings() -> Settings:
    data_dir = Path(os.getenv("GARMIN_MCP_HOME", "~/.garmin_mcp")).expanduser()
    transport = os.getenv("GARMIN_MCP_TRANSPORT", "stdio")
    if transport not in TRANSPORTS:
        raise ValueError(f"GARMIN_MCP_TRANSPORT must be one of {', '.join(TRANSPORTS)} (got {transport!r})")
    public_url = (os.getenv("GARMIN_MCP_PUBLIC_URL") or "").rstrip("/") or None
    host = os.getenv("GARMIN_MCP_HOST", "127.0.0.1")
    if transport == "http" and public_url is None and host not in LOOPBACK_HOSTS:
        # Without auth, anyone who can reach the port could read and change the data.
        raise ValueError(
            f"GARMIN_MCP_HOST must be a loopback address unless auth is on "
            f"(set GARMIN_MCP_PUBLIC_URL) (got {host!r})"
        )
    token_key = os.getenv("GARMIN_MCP_TOKEN_KEY") or None
    if public_url is not None and transport == "http" and token_key is None:
        raise ValueError("GARMIN_MCP_TOKEN_KEY is required when the server is public")
    return Settings(
        transport=transport,
        host=host,
        port=int(os.getenv("PORT", "8000")),
        data_dir=data_dir,
        database_url=_database_url(data_dir),
        token_key=token_key,
        public_url=public_url,
        invite_code=os.getenv("GARMIN_MCP_INVITE_CODE") or None,
        admin_profile_id=_optional_int("GARMIN_MCP_ADMIN_PROFILE_ID"),
        trust_proxy=os.getenv("GARMIN_MCP_TRUST_PROXY", "").lower() in ("1", "true", "yes"),
        initial_sync_days=int(os.getenv("GARMIN_MCP_INITIAL_SYNC_DAYS", "90")),
        stale_after_minutes=int(os.getenv("GARMIN_MCP_STALE_AFTER_MINUTES", "60")),
    )
