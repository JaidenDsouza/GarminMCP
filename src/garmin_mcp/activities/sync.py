"""Incremental sync of runs from Garmin into the sessions table."""

import logging
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select

from ..adherence.link import auto_link
from ..shared.db import Session
from ..shared.garmin_client import is_connection_problem
from ..shared.scoped import UserScopedDB
from ..shared.sync_state import last_synced, mark_synced
from .metrics import clean_raw_laps, compute_metrics
from .stream import compute_bins, trim_stream

DATA_TYPE = "activities"
WORKOUT_IDS = "activity_workout_ids"  # one-off fill for runs synced before workoutId was stored
PAGE_SIZE = 20
MAX_ACTIVITIES_PER_SYNC = 200
BACKFILL_PER_SYNC = 10
log = logging.getLogger(__name__)


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _parse_gmt(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)


def _newest_stored(db: UserScopedDB) -> datetime | None:
    row = db.first(db.select(Session).order_by(Session.start_time_gmt.desc()).limit(1))
    return _utc(row.start_time_gmt) if row else None


def _already_stored(db: UserScopedDB, garmin_id: int) -> bool:
    return db.first(db.select(Session, Session.garmin_activity_id == garmin_id)) is not None


def _new_activities(garmin: Any, db: UserScopedDB, cutoff: datetime) -> list[dict]:
    """Page back through Garmin (newest first) until reaching already-stored runs."""
    found: list[dict] = []
    start = 0
    while start < MAX_ACTIVITIES_PER_SYNC:
        page = garmin.get_activities(start, PAGE_SIZE, activitytype="running") or []
        for act in page:
            if _parse_gmt(act["startTimeGMT"]) <= cutoff:
                return found
            if not _already_stored(db, act["activityId"]):
                found.append(act)
        if len(page) < PAGE_SIZE:
            break
        start += PAGE_SIZE
    return found


def _to_session(act: dict, raw_laps: list[dict], weather: dict | None) -> Session:
    speed = act.get("averageSpeed")
    return Session(
        garmin_activity_id=act["activityId"],
        garmin_workout_id=act.get("workoutId"),
        name=act.get("activityName"),
        activity_type=act["activityType"]["typeKey"],
        start_time_local=datetime.strptime(act["startTimeLocal"], "%Y-%m-%d %H:%M:%S"),
        start_time_gmt=_parse_gmt(act["startTimeGMT"]),
        distance_m=act.get("distance") or 0.0,
        duration_s=act.get("duration") or 0.0,
        avg_pace_s_per_km=1000 / speed if speed else None,
        avg_hr=act.get("averageHR"),
        max_hr=act.get("maxHR"),
        avg_cadence=act.get("averageRunningCadenceInStepsPerMinute"),
        elevation_gain_m=act.get("elevationGain"),
        start_lat=act.get("startLatitude"),
        start_lon=act.get("startLongitude"),
        laps=clean_raw_laps(raw_laps),
        metrics=compute_metrics(raw_laps),
        weather=weather,
    )


def sync_activities(
    db: UserScopedDB,
    garmin: Any,
    weather_fn: Callable[..., dict | None],
    initial_sync_days: int,
    now: datetime | None = None,
) -> dict:
    now = now or datetime.now(timezone.utc)
    cutoff = _newest_stored(db) or (now - timedelta(days=initial_sync_days))
    new = _new_activities(garmin, db, cutoff)

    stored: list[Session] = []
    for act in reversed(new):
        raw_laps = (garmin.get_activity_splits(str(act["activityId"])) or {}).get("lapDTOs", [])
        weather = None
        if act.get("startLatitude") is not None and act.get("startLongitude") is not None:
            weather = weather_fn(
                act["startLatitude"], act["startLongitude"], _parse_gmt(act["startTimeGMT"]), act.get("duration") or 0
            )
        session = _to_session(act, raw_laps, weather)
        add_stream(garmin, session)
        db.add(session)
        stored.append(session)

    backfilled = backfill_streams(db, garmin, exclude={s.garmin_activity_id for s in stored})
    backfill_workout_ids(db, garmin)
    linked = auto_link(db)
    synced_at = mark_synced(db, DATA_TYPE, now)
    db.commit()
    return {"new_sessions": stored, "streams_backfilled": backfilled, "runs_linked": linked,
            "last_synced_at": synced_at}


def backfill_workout_ids(db: UserScopedDB, garmin: Any) -> None:
    """Runs synced before garmin_workout_id existed: read it from the activity list once."""
    if last_synced(db, WORKOUT_IDS) is not None:
        return
    stored = {s.garmin_activity_id: s for s in db.all(db.select(Session, Session.garmin_workout_id.is_(None)))}
    start = 0
    while stored and start < MAX_ACTIVITIES_PER_SYNC * 5:
        page = garmin.get_activities(start, 100, activitytype="running") or []
        for act in page:
            s = stored.pop(act["activityId"], None)
            if s is not None and act.get("workoutId"):
                s.garmin_workout_id = act["workoutId"]
        if len(page) < 100:
            break
        start += 100
    mark_synced(db, WORKOUT_IDS)


def add_stream(garmin: Any, session: Session) -> bool:
    """Fetch the sample stream and compute bins. A failure leaves stream None, so
    the next sync retries; it never blocks the run itself from syncing."""
    try:
        details = garmin.get_activity_details(str(session.garmin_activity_id), maxchart=100000, maxpoly=0)
        session.stream = trim_stream(details or {})
    except Exception as e:
        if is_connection_problem(e):
            raise
        log.warning("Stream fetch failed for activity %s: %s", session.garmin_activity_id, e)
        return False
    session.bins = compute_bins(session.stream, session.laps)
    return True


def backfill_streams(db: UserScopedDB, garmin: Any, exclude: set[int]) -> int:
    """Fill in streams for older runs synced before streams existed, newest first,
    a few per sync so no single sync is slow."""
    missing = db.all(
        db.select(Session, Session.stream.is_(None)).order_by(Session.start_time_gmt.desc())
    )
    todo = [s for s in missing if s.garmin_activity_id not in exclude][:BACKFILL_PER_SYNC]
    return sum(add_stream(garmin, s) for s in todo)
