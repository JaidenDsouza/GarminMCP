"""Session queries and feedback, formatted for the model."""

from datetime import date, datetime, time, timedelta, timezone

from ..shared.db import Session
from ..shared.scoped import UserScopedDB
from .metrics import format_duration, format_pace, normalize_lap


def _km(m: float | None) -> float | None:
    return round(m / 1000, 2) if m is not None else None


def _block(block: dict | None) -> dict | None:
    if not block:
        return None
    return {
        "count": block["count"],
        "distance_km": _km(block["distance_m"]),
        "time": format_duration(block["duration_s"]),
        "avg_pace": format_pace(block["avg_pace_s_per_km"]),
        "fastest_pace": format_pace(block["fastest_pace_s_per_km"]),
        "slowest_pace": format_pace(block["slowest_pace_s_per_km"]),
        "avg_hr": block["avg_hr"],
    }


def summarize(s: Session) -> dict:
    work = (s.metrics or {}).get("work")
    return {
        "session_id": s.id,
        "date": s.start_time_local.strftime("%Y-%m-%d %a %H:%M"),
        "name": s.name,
        "type": s.activity_type,
        "distance_km": _km(s.distance_m),
        "time": format_duration(s.duration_s),
        "avg_pace": format_pace(s.avg_pace_s_per_km),
        "avg_hr": s.avg_hr,
        "work_avg_pace": format_pace(work["avg_pace_s_per_km"]) if work else None,
        "planned": s.workout_id is not None,
        "effort": s.effort,
        "has_evaluation": bool(s.evaluation),
    }


def list_sessions(
    db: UserScopedDB, start: date, end: date, activity_type: str | None = None
) -> list[dict]:
    lo = datetime.combine(start, time.min)
    hi = datetime.combine(end + timedelta(days=1), time.min)
    where = [Session.start_time_local >= lo, Session.start_time_local < hi]
    if activity_type:
        where.append(Session.activity_type == activity_type)
    rows = db.all(db.select(Session, *where).order_by(Session.start_time_local.desc()))
    return [summarize(s) for s in rows]


def session_detail(s: Session) -> dict:
    m = s.metrics or {}
    segments = [
        {
            "step": seg["step_index"],
            "kind": seg["intensity"],
            "distance_km": _km(seg["distance_m"]),
            "time": format_duration(seg["duration_s"]),
            "pace": format_pace(seg["pace_s_per_km"]),
            "avg_hr": seg["avg_hr"],
            "max_hr": seg["max_hr"],
        }
        for seg in m.get("segments", [])
    ]
    laps = [
        {
            "lap": l["index"],
            "kind": l["intensity"],
            "distance_km": _km(l["distance_m"]),
            "time": format_duration(l["duration_s"]),
            "pace": format_pace(l["pace_s_per_km"]),
            "avg_hr": l["avg_hr"],
            "cadence": l["cadence"],
        }
        for l in (normalize_lap(raw) for raw in s.laps or [])
    ]
    return {
        **summarize(s),
        "garmin_activity_id": s.garmin_activity_id,
        "max_hr": s.max_hr,
        "avg_cadence": round(s.avg_cadence) if s.avg_cadence else None,
        "elevation_gain_m": s.elevation_gain_m,
        "structured_workout": m.get("structured", False),
        "work": _block(m.get("work")),
        "recovery": _block(m.get("recovery")),
        "segments": segments,
        "fastest_km_split": format_pace(m.get("fastest_split_s_per_km")),
        "slowest_km_split": format_pace(m.get("slowest_split_s_per_km")),
        "hr_drift_bpm": m.get("hr_drift_bpm"),
        "weather": s.weather,
        "laps": laps,
        "evaluation": s.evaluation,
    }


def sessions_on(db: UserScopedDB, day: date) -> list[Session]:
    lo = datetime.combine(day, time.min)
    hi = lo + timedelta(days=1)
    stmt = db.select(Session, Session.start_time_local >= lo, Session.start_time_local < hi)
    return db.all(stmt.order_by(Session.start_time_local))


def get_session(db: UserScopedDB, session_id: int) -> Session | None:
    return db.get(Session, session_id)


def log_feedback(db: UserScopedDB, session_id: int, effort: int | None, evaluation: str | None) -> Session:
    if effort is None and evaluation is None:
        raise ValueError("Provide effort, evaluation, or both.")
    if effort is not None and not 1 <= effort <= 10:
        raise ValueError("effort must be between 1 and 10.")
    s = db.get(Session, session_id)
    if s is None:
        raise ValueError(f"No session with id {session_id}.")
    if effort is not None:
        s.effort = effort
    if evaluation is not None:
        s.evaluation = evaluation
    db.commit()
    return s
