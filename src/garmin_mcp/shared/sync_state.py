"""Records when each data type was last synced and whether it is stale."""

from datetime import datetime, timedelta, timezone

from .db import SyncState
from .scoped import UserScopedDB


def _as_utc(dt: datetime) -> datetime:
    # SQLite drops tzinfo; stored values are UTC.
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def last_synced(db: UserScopedDB, data_type: str) -> datetime | None:
    row = db.first(db.select(SyncState, SyncState.data_type == data_type))
    return _as_utc(row.last_synced_at) if row else None


def is_stale(last: datetime | None, stale_after_minutes: int, now: datetime | None = None) -> bool:
    if last is None:
        return True
    now = now or datetime.now(timezone.utc)
    return now - last > timedelta(minutes=stale_after_minutes)


def mark_synced(db: UserScopedDB, data_type: str, at: datetime | None = None) -> datetime:
    at = at or datetime.now(timezone.utc)
    row = db.first(db.select(SyncState, SyncState.data_type == data_type))
    if row is None:
        db.add(SyncState(data_type=data_type, last_synced_at=at))
    else:
        row.last_synced_at = at
    return at


def freshness(db: UserScopedDB, data_type: str, stale_after_minutes: int) -> dict:
    last = last_synced(db, data_type)
    return {
        "last_synced_at": last.isoformat() if last else None,
        "stale": is_stale(last, stale_after_minutes),
    }
