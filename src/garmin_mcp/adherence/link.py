"""Linking synced runs to planned workouts.

Automatic links (at sync) only when certain:
- garmin: the run was started on the watch from our pushed workout, on its planned
  date, and is the only run that day started from it.
- date: a run not started from any Garmin workout is the only unlinked run on a date
  with exactly one unlinked workout.
Anything else (other day, several runs, a workout made outside GarminMCP) waits for
Claude to ask the athlete and call link_run. Sync never changes a manual decision.
"""

from collections import defaultdict

from ..shared.db import Session, Workout
from ..shared.scoped import UserScopedDB

AUTOMATIC = ("garmin", "date")


def _linked_workout_ids(db: UserScopedDB) -> set[int]:
    return {s.workout_id for s in db.all(db.select(Session, Session.workout_id.is_not(None)))}


def auto_link(db: UserScopedDB) -> int:
    runs = db.all(db.select(Session, Session.link_source.is_(None)))
    if not runs:
        return 0
    taken = _linked_workout_ids(db)
    days = {r.start_time_local.date() for r in runs}
    runs_on, workouts_on = defaultdict(list), defaultdict(list)
    for r in runs:
        runs_on[r.start_time_local.date()].append(r)
    for w in db.all(db.select(Workout, Workout.date.in_(days)).order_by(Workout.id)):
        if w.id not in taken:
            workouts_on[w.date].append(w)

    linked = 0
    for day in days:
        day_runs, day_workouts = runs_on[day], workouts_on[day]
        for w in list(day_workouts):
            started = [r for r in day_runs if w.garmin_workout_id and r.garmin_workout_id == w.garmin_workout_id]
            if len(started) == 1:
                _link(started[0], w.id, "garmin")
                day_runs.remove(started[0])
                day_workouts.remove(w)
                linked += 1
        if len(day_runs) == 1 and len(day_workouts) == 1 and day_runs[0].garmin_workout_id is None:
            _link(day_runs[0], day_workouts[0].id, "date")
            linked += 1
    return linked


def _link(run: Session, workout_id: int | None, source: str | None) -> None:
    run.workout_id, run.link_source = workout_id, source


def link_run(db: UserScopedDB, run_id: int, workout_id: int | None) -> dict:
    """Manual decision after asking the athlete. workout_id None = not a planned run.
    A workout has at most one run, so linking moves it away from any previous run."""
    run = db.get(Session, run_id)
    if run is None:
        raise ValueError(f"No run with id {run_id}.")
    unlinked_run = None
    if workout_id is not None:
        if db.get(Workout, workout_id) is None:
            raise ValueError(f"No workout with id {workout_id}.")
        other = db.first(db.select(Session, Session.workout_id == workout_id, Session.id != run.id))
        if other is not None:
            _link(other, None, None)
            unlinked_run = other.id
    _link(run, workout_id, "manual")
    db.commit()
    return {"run_id": run.id, "workout_id": workout_id, "previous_run_unlinked": unlinked_run}


def unlink_automatic(db: UserScopedDB, workout_id: int) -> None:
    for s in db.all(db.select(Session, Session.workout_id == workout_id, Session.link_source.in_(AUTOMATIC))):
        _link(s, None, None)
