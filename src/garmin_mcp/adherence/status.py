"""Workout status (done / needs_decision / missed / upcoming / awaiting_sync) and
the adherence summaries built from linked runs. Worked out on every read, never
stored, because it depends on when runs were last synced."""

from datetime import date, datetime, time, timedelta

from sqlalchemy import or_

from ..activities.sync import DATA_TYPE
from ..shared.db import Session, Workout
from ..shared.scoped import UserScopedDB
from ..shared.sync_state import last_synced
from .compare import compare

DECISION_WINDOW = (timedelta(days=14), timedelta(days=7))  # past, future
RECENT_STRUCTURED = 5


def _day(d: date) -> str:
    return d.strftime("%Y-%m-%d %a")


def _synced_after(day: date, synced: datetime | None, tz) -> bool:
    """Has a sync finished after the end of `day` in the athlete's time zone?"""
    end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    return synced is not None and synced > end


def _candidates(db: UserScopedDB, workouts: list[Workout]) -> dict[int, list[Session]]:
    """Unlinked runs that might belong to each unlinked workout: same day, or
    started on the watch from it on another day."""
    if not workouts:
        return {}
    days = {w.date for w in workouts}
    garmin_ids = {w.garmin_workout_id for w in workouts if w.garmin_workout_id}
    lo = datetime.combine(min(days), time.min)
    hi = datetime.combine(max(days) + timedelta(days=1), time.min)
    runs = db.all(db.select(
        Session,
        Session.link_source.is_(None),
        or_(Session.start_time_local.between(lo, hi), Session.garmin_workout_id.in_(garmin_ids)),
    ).order_by(Session.start_time_local))
    return {
        w.id: [r for r in runs if r.start_time_local.date() == w.date
               or (w.garmin_workout_id and r.garmin_workout_id == w.garmin_workout_id)]
        for w in workouts
    }


def statuses(db: UserScopedDB, workouts: list[Workout], today: date) -> dict[int, dict]:
    ids = [w.id for w in workouts]
    runs = {s.workout_id: s for s in db.all(db.select(Session, Session.workout_id.in_(ids)))} if ids else {}
    open_ = _candidates(db, [w for w in workouts if w.id not in runs])
    synced = last_synced(db, DATA_TYPE)
    out = {}
    for w in workouts:
        run = runs.get(w.id)
        if run:
            status = "done"
        elif open_.get(w.id):
            status = "needs_decision"
        elif _synced_after(w.date, synced, db.tz):
            status = "missed"
        else:
            status = "upcoming" if w.date >= today else "awaiting_sync"
        out[w.id] = {"status": status, "run_id": run.id if run else None,
                     "linked_by": run.link_source if run else None}
    return out


def _reason(w: Workout, r: Session, same_day: list[Session]) -> str:
    from_it = w.garmin_workout_id and r.garmin_workout_id == w.garmin_workout_id
    if from_it and r.start_time_local.date() != w.date:
        return "started from this workout on the watch, but on another day"
    if from_it:
        return "one of several runs that day started from this workout"
    if r.garmin_workout_id:
        return "same day, but started from a different Garmin workout"
    if len(same_day) > 1:
        return "one of several runs that day"
    return "same day"


def needs_decision(db: UserScopedDB, today: date, week: tuple[date, date] | None = None) -> list[dict]:
    """Unlinked workouts with possible runs. Claude asks the athlete, then calls link_run."""
    lo, hi = week or (today - DECISION_WINDOW[0], today + DECISION_WINDOW[1])
    workouts = db.all(db.select(Workout, Workout.date.between(lo, hi)).order_by(Workout.date))
    linked = {s.workout_id for s in db.all(db.select(Session, Session.workout_id.in_([w.id for w in workouts])))}
    open_ = _candidates(db, [w for w in workouts if w.id not in linked])
    out = []
    for w in workouts:
        runs = open_.get(w.id)
        if not runs:
            continue
        same_day = [r for r in runs if r.start_time_local.date() == w.date]
        out.append({
            "workout_id": w.id,
            "workout": f"{_day(w.date)}: {w.name}",
            "possible_runs": [
                {"run_id": r.id, "run": f"{r.start_time_local:%Y-%m-%d %a %H:%M} {r.name}",
                 "distance_km": round(r.distance_m / 1000, 2), "why": _reason(w, r, same_day)}
                for r in runs
            ],
        })
    return out


def week_adherence(db: UserScopedDB, start: date, today: date) -> dict:
    workouts = db.all(db.select(Workout, Workout.date.between(start, start + timedelta(days=6))))
    st = statuses(db, workouts, today)
    count = lambda s: sum(v["status"] == s for v in st.values())  # noqa: E731
    return {
        "week_of": _day(start),
        "planned": len(workouts),
        "done": count("done"),
        "missed": [f"{_day(w.date)}: {w.name}" for w in workouts if st[w.id]["status"] == "missed"],
        "needs_decision": count("needs_decision"),
        "awaiting_sync": count("awaiting_sync"),
    }


def recent_structured(db: UserScopedDB) -> dict:
    """Rep-level results of the last few runs done from a planned workout on the watch."""
    linked = db.all(
        db.select(Session, Session.workout_id.is_not(None)).order_by(Session.start_time_local.desc()).limit(20)
    )
    sessions = []
    for s in linked:
        c = compare(db.get(Workout, s.workout_id), s)
        if c["compared_by"] == "steps" and c["reps"]["planned"]:
            sessions.append({"run_id": s.id, "date": _day(s.start_time_local.date()), "name": s.name, **c["reps"]})
        if len(sessions) == RECENT_STRUCTURED:
            break
    return {
        "sessions": sessions,
        "reps_in_target": sum(x["in_target"] for x in sessions),
        "reps_with_target": sum(x["with_target"] for x in sessions),
    }


def planned_block(db: UserScopedDB, s: Session) -> dict | None:
    """What get_session shows about the plan for this run."""
    if s.workout_id is None:
        return {"linked": False, "note": "marked as not a planned workout"} if s.link_source == "manual" else None
    w = db.get(Workout, s.workout_id)
    return {"workout_id": w.id, "name": w.name, "planned_date": _day(w.date),
            "linked_by": s.link_source, **compare(w, s)}
