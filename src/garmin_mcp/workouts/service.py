"""Weekly plans and planned workouts.

Planning and pushing are separate (learner decision): creating or editing a workout
only changes the database. A workout reaches Garmin (and the watch) only through
push_workout. Once pushed, edits are sent to the same Garmin workout in place.
"""

from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from typing import Any

from garminconnect.exceptions import GarminConnectNotFoundError

from ..adherence.link import unlink_automatic
from ..adherence.status import needs_decision, statuses
from ..shared.db import Plan, Session, Workout
from ..shared.garmin_client import is_connection_problem
from ..shared.scoped import UserScopedDB
from .format import describe, total_distance, validate_steps
from .to_garmin import to_garmin

WORKOUT_TYPES = ("interval", "tempo", "easy", "long", "other")
PLAN_TYPE = "weekly"
GarminFactory = Callable[[], Any]


def week_start(day: date) -> date:
    """Weeks run Monday to Sunday."""
    return day - timedelta(days=day.weekday())


def _day(d: date) -> str:
    return d.strftime("%Y-%m-%d %a")


def _km(m: float | None) -> float | None:
    return round(m / 1000, 2) if m is not None else None


def find_plan(db: UserScopedDB, day: date) -> Plan | None:
    start = week_start(day)
    return db.first(db.select(Plan, Plan.type == PLAN_TYPE, Plan.start_date == start))


def _plan_for(db: UserScopedDB, day: date) -> Plan:
    """The plan of the week containing `day`, created empty if missing."""
    plan = find_plan(db, day)
    if plan is None:
        plan = Plan(type=PLAN_TYPE, start_date=week_start(day), summary=None)
        db.add(plan)
        db.flush()  # assigns plan.id
    return plan


def save_plan(db: UserScopedDB, day: date, summary: str) -> Plan:
    plan = _plan_for(db, day)
    plan.summary = summary
    db.commit()
    return plan


def plan_view(db: UserScopedDB, day: date, today: date) -> dict:
    start = week_start(day)
    end = start + timedelta(days=6)
    plan = find_plan(db, day)
    workouts = (
        db.all(db.select(Workout, Workout.plan_id == plan.id).order_by(Workout.date, Workout.id))
        if plan
        else []
    )
    metres = sum(w.total_distance_m or 0 for w in workouts)
    partial = any(w.distance_is_partial for w in workouts)
    status = statuses(db, workouts, today)
    return {
        "today": _day(today),
        "week": f"{_day(start)} to {_day(end)}",
        "plan": {"plan_id": plan.id, "summary": plan.summary} if plan else None,
        "workouts": [workout_view(w, status[w.id]) for w in workouts],
        "needs_decision": needs_decision(db, today, week=(start, end)),
        "planned_distance_km": _km(metres),
        "distance_note": (
            "Lower bound: some steps are time or lap-button based." if partial else None
        ),
    }


def workout_view(w: Workout, status: dict | None = None) -> dict:
    return {
        **(status or {}),
        "workout_id": w.id,
        "date": _day(w.date),
        "name": w.name,
        "type": w.type,
        "summary": describe(w.steps),
        "steps": w.steps,
        "distance_km": _km(w.total_distance_m),
        "distance_is_partial": bool(w.distance_is_partial),
        "garmin_status": w.garmin_status,
        "garmin_error": w.garmin_error,
    }


def _check_type(kind: str) -> None:
    if kind not in WORKOUT_TYPES:
        raise ValueError(f"type must be one of {', '.join(WORKOUT_TYPES)} (got {kind!r})")


def _set_steps(w: Workout, steps: list | str) -> None:
    w.steps = validate_steps(steps)
    metres, partial = total_distance(w.steps)
    w.total_distance_m = metres
    w.distance_is_partial = partial


def _default_name(kind: str, day: date) -> str:
    return f"{kind.capitalize()} run {day.strftime('%a %d %b')}"


def get_workout(db: UserScopedDB, workout_id: int) -> Workout:
    w = db.get(Workout, workout_id)
    if w is None:
        raise ValueError(f"No workout with id {workout_id}.")
    return w


def create_workout(
    db: UserScopedDB, day: date, kind: str, steps: list | str, name: str | None
) -> Workout:
    """Validate and save into that week's plan. Not pushed to Garmin."""
    _check_type(kind)
    w = Workout(date=day, type=kind, name=name or _default_name(kind, day), garmin_status="pending")
    _set_steps(w, steps)
    w.plan_id = _plan_for(db, day).id
    db.add(w)
    db.commit()
    return w


def update_workout(
    db: UserScopedDB,
    garmin_factory: GarminFactory,
    workout_id: int,
    today: date,
    *,
    day: date | None = None,
    kind: str | None = None,
    steps: list | str | None = None,
    name: str | None = None,
) -> tuple[Workout, dict | None]:
    """Edit in the database. If the workout is on Garmin, send the new version there too.

    Returns the workout and the Garmin result (None when nothing was sent).
    """
    if day is None and kind is None and steps is None and name is None:
        raise ValueError("Nothing to change: pass date, type, steps and/or name.")
    w = get_workout(db, workout_id)
    if kind is not None:
        _check_type(kind)
        w.type = kind
    if steps is not None:
        _set_steps(w, steps)
    if name is not None:
        w.name = name
    if day is not None and day != w.date:
        w.date = day
        w.plan_id = _plan_for(db, day).id
        unlink_automatic(db, w.id)  # matched by the old date; the next sync re-checks
    db.commit()  # the database is saved first; a Garmin failure doesn't lose the edit

    if w.garmin_workout_id is None:
        return w, None
    if w.date < today:
        return w, {"ok": False, "error": "Saved, but not sent to Garmin: the date is in the past."}
    return w, _send(db, garmin_factory, w, today)


def delete_workout(db: UserScopedDB, garmin_factory: GarminFactory, workout_id: int) -> dict:
    """Delete from Garmin first (if pushed), then from the database. If Garmin fails,
    nothing is deleted so the call can be retried."""
    w = get_workout(db, workout_id)
    removed_from_garmin = False
    if w.garmin_workout_id is not None and w.garmin_status != "removed":
        try:
            garmin_factory().delete_workout(w.garmin_workout_id)
            removed_from_garmin = True
        except GarminConnectNotFoundError:
            removed_from_garmin = True  # already gone (e.g. deleted in the app)
        except Exception as e:
            if is_connection_problem(e):
                raise
            raise ValueError(
                f"Could not delete workout {w.id} from Garmin ({e}). Nothing was deleted; try again."
            ) from e
    for s in db.all(db.select(Session, Session.workout_id == w.id)):
        s.workout_id, s.link_source = None, None
    view = workout_view(w)
    db.delete(w)
    db.commit()
    return {"deleted": view, "removed_from_garmin": removed_from_garmin}


def _record_failure(db: UserScopedDB, w: Workout, step: str, e: Exception) -> dict:
    """Record the failure on the workout. Login problems are re-raised after that,
    so the caller sees "log in again" instead of a pointless "retry"."""
    w.garmin_status = "failed"
    w.garmin_error = f"{step}: {e}"[:500]
    db.commit()
    if is_connection_problem(e):
        raise e
    return {"ok": False, "error": w.garmin_error}


def _send(db: UserScopedDB, garmin_factory: GarminFactory, w: Workout, today: date) -> dict:
    """Create or update the workout on Garmin and schedule it on its date.

    Idempotent: retrying after a failure updates the same Garmin workout instead of
    creating a duplicate, because its id is saved as soon as it exists.
    """
    if w.date < today:
        raise ValueError(
            f"Workout {w.id} is dated {w.date}, in the past; it can't be pushed. "
            "Change its date first."
        )
    payload = to_garmin(w.name, w.steps, description="Planned with GarminMCP")
    try:
        garmin = garmin_factory()
    except Exception as e:
        return _record_failure(db, w, "login", e)

    # 1. The workout itself: update in place, or upload if new (or deleted in the app).
    try:
        if w.garmin_workout_id is not None:
            try:
                garmin.update_workout(w.garmin_workout_id, payload)
            except GarminConnectNotFoundError:
                w.garmin_workout_id = None
                w.garmin_schedule_id = None
        if w.garmin_workout_id is None:
            created = garmin.upload_workout(payload)
            w.garmin_workout_id = int(created["workoutId"])
            db.commit()
    except Exception as e:
        return _record_failure(db, w, "upload", e)

    # 2. The calendar entry: always reschedule, so a changed date is picked up.
    try:
        if w.garmin_schedule_id is not None:
            try:
                garmin.unschedule_workout(w.garmin_schedule_id)
            except GarminConnectNotFoundError:
                pass
            w.garmin_schedule_id = None
        scheduled = garmin.schedule_workout(w.garmin_workout_id, w.date.isoformat())
        schedule_id = (scheduled or {}).get("workoutScheduleId")
        w.garmin_schedule_id = int(schedule_id) if schedule_id else None
    except Exception as e:
        return _record_failure(db, w, "schedule", e)

    w.garmin_status = "pushed"
    w.garmin_error = None
    w.pushed_at = datetime.now(timezone.utc)
    db.commit()
    return {"ok": True, "garmin_workout_id": w.garmin_workout_id}


def clean_up_past(db: UserScopedDB, garmin: Any, today: date) -> dict:
    """Remove past-dated GarminMCP workouts from Garmin so the watch stays uncluttered.
    They stay in the database as plan history. Failures are reported, not raised."""
    past = db.all(db.select(
        Workout, Workout.date < today, Workout.garmin_workout_id.is_not(None), Workout.garmin_status != "removed"
    ))
    removed, errors = [], []
    for w in past:
        try:
            garmin.delete_workout(w.garmin_workout_id)
        except GarminConnectNotFoundError:
            pass
        except Exception as e:
            if is_connection_problem(e):
                raise
            errors.append(f"workout {w.id}: {e}"[:300])
            continue
        w.garmin_schedule_id = None  # garmin_workout_id is kept: runs done from it are matched by it
        w.garmin_status = "removed"
        removed.append(w.id)
    db.commit()
    return {"removed_workout_ids": removed, "errors": errors}


def push_workout(
    db: UserScopedDB, garmin_factory: GarminFactory, workout_id: int, today: date
) -> dict:
    w = get_workout(db, workout_id)
    result = _send(db, garmin_factory, w, today)
    if not result["ok"]:
        raise ValueError(
            f"Push failed, saved as garmin_status 'failed' ({result['error']}). "
            "Retrying push_workout is safe."
        )
    cleanup = clean_up_past(db, garmin_factory(), today)
    return {"workout": workout_view(w), "cleanup": cleanup}
