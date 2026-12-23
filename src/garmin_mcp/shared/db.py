"""Database tables and engine setup. Feature code accesses these via UserScopedDB."""

from datetime import date, datetime, timezone

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    is_admin: Mapped[bool | None] = mapped_column(Boolean, default=False)
    time_zone: Mapped[str | None] = mapped_column(String(64))  # IANA name from Garmin, e.g. America/Chicago
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# OAuth tables. Used only by auth/provider.py, which is the layer that decides who
# the user is, so they are not accessed through UserScopedDB. Codes and tokens are
# stored as SHA-256 hashes: the server only ever compares, never needs them back.


class OAuthClient(Base):
    """An app that registered itself (Claude, Claude Code)."""

    __tablename__ = "oauth_clients"
    client_id: Mapped[str] = mapped_column(String(100), primary_key=True)
    info: Mapped[dict] = mapped_column(JSON)  # OAuthClientInformationFull
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthRequest(Base):
    """A login in progress: between /authorize and the login form being submitted."""

    __tablename__ = "oauth_requests"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(100))
    params: Mapped[dict] = mapped_column(JSON)  # AuthorizationParams
    expires_at: Mapped[float] = mapped_column(Float)


class OAuthCode(Base):
    __tablename__ = "oauth_codes"
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(String(100))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    params: Mapped[dict] = mapped_column(JSON)  # AuthorizationParams
    expires_at: Mapped[float] = mapped_column(Float)


class AuthToken(Base):
    """An access or refresh token we issued. Both of one grant share pair_id."""

    __tablename__ = "auth_tokens"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    kind: Mapped[str] = mapped_column(String(10))  # access / refresh
    pair_id: Mapped[str] = mapped_column(String(64), index=True)
    client_id: Mapped[str] = mapped_column(String(100))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    scopes: Mapped[list] = mapped_column(JSON)
    resource: Mapped[str | None] = mapped_column(String(500))
    expires_at: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdminSession(Base):
    """A logged-in admin browser. The cookie holds the token; we keep its hash."""

    __tablename__ = "admin_sessions"
    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"))
    csrf_token: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[float] = mapped_column(Float)


class AppSetting(Base):
    """Server-wide settings the admin can change while the server runs (e.g. invite_code)."""

    __tablename__ = "app_settings"
    key: Mapped[str] = mapped_column(String(50), primary_key=True)
    value: Mapped[str] = mapped_column(Text)


class Plan(Base):
    __tablename__ = "plans"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))  # weekly, monthly, ...
    start_date: Mapped[date] = mapped_column(Date)
    summary: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Workout(Base):
    __tablename__ = "workouts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    plan_id: Mapped[int] = mapped_column(ForeignKey("plans.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    name: Mapped[str | None] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(20))  # interval, tempo, easy, long
    total_distance_m: Mapped[float | None] = mapped_column(Float)  # distance steps only
    distance_is_partial: Mapped[bool | None] = mapped_column(Boolean, default=False)
    steps: Mapped[list] = mapped_column(JSON)  # our step format, see workouts/format.py
    garmin_workout_id: Mapped[int | None] = mapped_column(Integer)  # kept after cleanup, for linking runs
    garmin_schedule_id: Mapped[int | None] = mapped_column(Integer)
    # pending (not on Garmin) / pushed / failed (last Garmin call failed) / removed (cleaned up)
    garmin_status: Mapped[str] = mapped_column(String(20), default="pending")
    garmin_error: Mapped[str | None] = mapped_column(Text)
    pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Session(Base):
    """A completed run copied from Garmin. Only effort and evaluation are writable."""

    __tablename__ = "sessions"
    __table_args__ = (UniqueConstraint("user_id", "garmin_activity_id"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    workout_id: Mapped[int | None] = mapped_column(ForeignKey("workouts.id"))
    # garmin / date (linked at sync) or manual (link_run; workout_id None = not a planned run)
    link_source: Mapped[str | None] = mapped_column(String(10))
    garmin_activity_id: Mapped[int] = mapped_column(Integer)
    garmin_workout_id: Mapped[int | None] = mapped_column(Integer)  # workout started on the watch
    name: Mapped[str | None] = mapped_column(String(200))
    activity_type: Mapped[str] = mapped_column(String(50))
    start_time_local: Mapped[datetime] = mapped_column(DateTime)
    start_time_gmt: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    distance_m: Mapped[float] = mapped_column(Float)
    duration_s: Mapped[float] = mapped_column(Float)
    avg_pace_s_per_km: Mapped[float | None] = mapped_column(Float)
    avg_hr: Mapped[float | None] = mapped_column(Float)
    max_hr: Mapped[float | None] = mapped_column(Float)
    avg_cadence: Mapped[float | None] = mapped_column(Float)
    elevation_gain_m: Mapped[float | None] = mapped_column(Float)
    start_lat: Mapped[float | None] = mapped_column(Float)
    start_lon: Mapped[float | None] = mapped_column(Float)
    laps: Mapped[list] = mapped_column(JSON)
    metrics: Mapped[dict] = mapped_column(JSON)
    weather: Mapped[dict | None] = mapped_column(JSON)
    stream: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # trimmed samples; None = not fetched yet
    bins: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))  # 30 s HR/pace bins per step or lap
    effort: Mapped[int | None] = mapped_column(Integer)  # 1-10
    evaluation: Mapped[str | None] = mapped_column(Text)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AthleteNote(Base):
    """Append-only coaching memory. The latest note of a type is its current state."""

    __tablename__ = "athlete_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    type: Mapped[str] = mapped_column(String(20))  # goal, injury, constraint, preference, other
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class GarminAccount(Base):
    """A user's Garmin login. The only copy of its tokens (see shared/garmin_client.py)."""

    __tablename__ = "garmin_accounts"
    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True)
    garmin_profile_id: Mapped[int | None] = mapped_column(Integer)
    tokens_encrypted: Mapped[str | None] = mapped_column(Text)  # Fernet; None after a dead login
    status: Mapped[str] = mapped_column(String(20), default="active")  # active / needs_login
    last_error: Mapped[str | None] = mapped_column(Text)
    last_renewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class SyncState(Base):
    __tablename__ = "sync_state"
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), primary_key=True)
    data_type: Mapped[str] = mapped_column(String(30), primary_key=True)  # e.g. "activities"
    last_synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def make_engine(database_url: str) -> Engine:
    engine = create_engine(database_url)
    if database_url.startswith("sqlite"):
        # SQLite doesn't enforce foreign keys by default.
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _):
            dbapi_conn.execute("PRAGMA foreign_keys=ON")

    return engine


def _add_missing_columns(engine: Engine) -> None:
    """Minimal migration: add new nullable columns to existing tables.

    create_all() only creates missing tables, never alters existing ones.
    """
    existing_tables = set(inspect(engine).get_table_names())
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if table.name not in existing_tables:
                continue
            have = {c["name"] for c in inspect(conn).get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    if not col.nullable:
                        raise RuntimeError(f"Cannot auto-add NOT NULL column {table.name}.{col.name}")
                    col_type = col.type.compile(dialect=engine.dialect)
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {col_type}'))


def _replace_old_notes_table(engine: Engine) -> None:
    """athlete_notes was redesigned (type + text). Replace the old table only if empty."""
    if "athlete_notes" not in inspect(engine).get_table_names():
        return
    columns = {c["name"] for c in inspect(engine).get_columns("athlete_notes")}
    if "type" in columns:
        return
    with engine.begin() as conn:
        if conn.execute(text("SELECT COUNT(*) FROM athlete_notes")).scalar():
            raise RuntimeError("athlete_notes has rows in the old format; migrate them by hand.")
        conn.execute(text("DROP TABLE athlete_notes"))


def init_db(engine: Engine) -> sessionmaker:
    _replace_old_notes_table(engine)
    _add_missing_columns(engine)
    Base.metadata.create_all(engine)
    return sessionmaker(engine, expire_on_commit=False)
