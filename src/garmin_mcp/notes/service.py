"""Athlete notes and the athlete summary.

Notes are append-only (learner design): never edited or deleted. The latest note
of each type is the current state of that type; older notes are its history.
"""

from datetime import date, datetime, time, timedelta, timezone

from ..activities.service import summarize
from ..adherence.status import needs_decision, recent_structured, week_adherence
from ..shared.db import AthleteNote, Session
from ..shared.scoped import UserScopedDB
from ..workouts.service import plan_view, week_start

NOTE_TYPES = ("goal", "injury", "constraint", "preference", "other")
MAX_TEXT = 2000
RECENT_WEEKS = 4
RECENT_RUNS = 3


def local_date(stored_utc: datetime) -> date:
    """created_at is stored in UTC (SQLite drops the tzinfo); show the local date.
    Locally that is the athlete's timezone; a hosted server will need the user's."""
    utc = stored_utc if stored_utc.tzinfo else stored_utc.replace(tzinfo=timezone.utc)
    return utc.astimezone().date()


def note_view(n: AthleteNote) -> dict:
    return {
        "note_id": n.id,
        "type": n.type,
        "text": n.text,
        "written": local_date(n.created_at).strftime("%Y-%m-%d %a"),
    }


def _newest_first(stmt):
    return stmt.order_by(AthleteNote.created_at.desc(), AthleteNote.id.desc())


def save_note(db: UserScopedDB, kind: str, text: str) -> AthleteNote:
    if kind not in NOTE_TYPES:
        raise ValueError(f"type must be one of {', '.join(NOTE_TYPES)} (got {kind!r})")
    text = text.strip()
    if not text:
        raise ValueError("text must not be empty.")
    if len(text) > MAX_TEXT:
        raise ValueError(f"text is {len(text)} characters; keep it under {MAX_TEXT}.")
    note = AthleteNote(type=kind, text=text)
    db.add(note)
    db.commit()
    return note


def list_notes(db: UserScopedDB, kind: str | None = None) -> list[dict]:
    where = [AthleteNote.type == kind] if kind else []
    return [note_view(n) for n in db.all(_newest_first(db.select(AthleteNote, *where)))]


def current_notes(db: UserScopedDB) -> dict:
    """Latest note per type, or None for types never written."""
    current = {}
    for kind in NOTE_TYPES:
        latest = db.first(_newest_first(db.select(AthleteNote, AthleteNote.type == kind)).limit(1))
        current[kind] = note_view(latest) if latest else None
    return current


def recent_performance(db: UserScopedDB, today: date) -> dict:
    """Computed from synced runs each time, so it is never stale relative to the database."""
    first_week = week_start(today) - timedelta(weeks=RECENT_WEEKS - 1)
    lo = datetime.combine(first_week, time.min)
    runs = db.all(db.select(Session, Session.start_time_local >= lo).order_by(Session.start_time_local))

    weeks = []
    for i in range(RECENT_WEEKS):
        start = first_week + timedelta(weeks=i)
        in_week = [r for r in runs if start <= r.start_time_local.date() < start + timedelta(days=7)]
        weeks.append({
            "week_of": start.strftime("%Y-%m-%d %a"),
            "runs": len(in_week),
            "distance_km": round(sum(r.distance_m for r in in_week) / 1000, 1),
            "longest_km": round(max((r.distance_m for r in in_week), default=0) / 1000, 1),
            "is_current_week": start == week_start(today),
        })
    last = db.all(db.select(Session).order_by(Session.start_time_local.desc()).limit(RECENT_RUNS))
    return {"weeks": weeks, "last_runs": [summarize(s) for s in last]}


def athlete_summary(db: UserScopedDB, today: date) -> dict:
    plan = plan_view(db, today, today)
    return {
        "today": today.strftime("%Y-%m-%d %a"),
        "notes": current_notes(db),
        "this_week": {
            "week": plan["week"],
            "summary": plan["plan"]["summary"] if plan["plan"] else None,
            "workouts": [
                {k: w[k] for k in ("workout_id", "date", "name", "type", "summary", "status", "run_id", "garmin_status")}
                for w in plan["workouts"]
            ],
        },
        "last_week": week_adherence(db, week_start(today) - timedelta(weeks=1), today),
        "recent_structured_workouts": recent_structured(db),
        "needs_decision": needs_decision(db, today),
        "recent_performance": recent_performance(db, today),
    }
