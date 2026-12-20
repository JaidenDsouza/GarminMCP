"""MCP tools for weekly plans and planned workouts."""

from contextlib import ExitStack, contextmanager
import datetime as dt
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from sqlalchemy.orm import sessionmaker

from ..shared.config import Settings
from ..shared.garmin_client import GarminAccess
from ..shared.tool_args import DateArg, parse_date
from ..shared.tool_errors import expected_errors
from ..shared.users import user_db
from . import service
from .format import StepIn

WorkoutId = Annotated[
    str,
    Field(pattern=r"^[0-9]+$", description='A workout_id from get_plan, as a string, e.g. "12".'),
]
WorkoutType = Literal["interval", "tempo", "easy", "long", "other"]
Steps = Annotated[
    list[StepIn] | str,
    Field(
        description=(
            "Ordered steps. Each has a type and exactly one duration (distance_km, time, "
            "or lap_button), plus at most one target (pace, hr_zone, hr_range). "
            'A "repeat" step has count and steps (one level deep) instead. All values are '
            'strings. Example: [{"type":"warmup","distance_km":"2"}, {"type":"repeat",'
            '"count":"6","steps":[{"type":"run","distance_km":"0.8","pace":"3:50-3:55"},'
            '{"type":"recover","time":"2:00"}]}, {"type":"cooldown","lap_button":true}]'
        )
    ),
]


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker) -> None:
    access = GarminAccess(session_factory, settings.token_key)

    @contextmanager
    def garmin_session(user_id: int):
        """A factory that connects to Garmin only if the operation needs it. Once
        connected, the user's Garmin lock is held until the tool call ends."""
        with ExitStack() as stack:
            used = []

            def factory():
                if not used:
                    used.append(stack.enter_context(access.for_user(user_id)))
                return used[0]

            yield factory

    @server.tool()
    @expected_errors
    def get_plan(week_of: DateArg | None = None) -> dict:
        """The weekly plan (Monday to Sunday) containing `week_of`: its summary and every
        planned workout with its steps and garmin_status.

        garmin_status: pending = only in the plan; pushed = on Garmin/the watch;
        failed = last Garmin call failed (see garmin_error; push_workout retries);
        removed = past workout cleaned off Garmin.

        Args:
            week_of: any date in the week, YYYY-MM-DD. Defaults to this week.
        """
        today = dt.date.today()
        day = parse_date(week_of) if week_of else today
        with user_db(session_factory) as db:
            return service.plan_view(db, day, today)

    @server.tool()
    @expected_errors
    def save_plan(week_of: DateArg, summary: str) -> dict:
        """Create the weekly plan containing `week_of`, or replace its summary.

        Args:
            week_of: any date in the week, YYYY-MM-DD.
            summary: the week's intent, e.g. focus, key sessions, total volume,
                constraints taken into account.
        """
        today = dt.date.today()
        day = parse_date(week_of)
        with user_db(session_factory) as db:
            service.save_plan(db, day, summary)
            return service.plan_view(db, day, today)

    @server.tool()
    @expected_errors
    def create_workout(
        date: DateArg, type: WorkoutType, steps: Steps, name: str | None = None
    ) -> dict:
        """Add one planned workout to the week's plan (the plan is created if missing).

        This does NOT send it to Garmin or the watch; call push_workout only when the
        athlete asks for it on their watch. Include easy runs too (e.g. one "run" step
        with a distance) so the plan shows the whole week; they usually aren't pushed.

        Args:
            date: day of the workout, YYYY-MM-DD.
            type: interval, tempo, easy, long or other.
            steps: see the parameter description.
            name: short title shown on the watch; defaults to e.g. "Interval run Tue 18 Nov".
        """
        day = parse_date(date)
        with user_db(session_factory) as db:
            w = service.create_workout(db, day, type, steps, name)
            return {"created": service.workout_view(w)}

    @server.tool()
    @expected_errors
    def update_workout(
        workout_id: WorkoutId,
        date: DateArg | None = None,
        type: WorkoutType | None = None,
        steps: Steps | None = None,
        name: str | None = None,
    ) -> dict:
        """Change a planned workout. Only the fields you pass change; `steps` replaces
        all steps. If the workout was already pushed, the same Garmin workout is updated
        in place (and rescheduled if the date changed); `garmin` reports the result.
        """
        today = dt.date.today()
        day = parse_date(date) if date else None
        with user_db(session_factory) as db, garmin_session(db.user_id) as garmin:
            w, garmin_result = service.update_workout(
                db, garmin, int(workout_id), today, day=day, kind=type, steps=steps, name=name
            )
            return {"updated": service.workout_view(w), "garmin": garmin_result}

    @server.tool()
    @expected_errors
    def delete_workout(workout_id: WorkoutId) -> dict:
        """Delete a planned workout, from Garmin too if it was pushed. If Garmin can't
        be reached, nothing is deleted and you can retry."""
        with user_db(session_factory) as db, garmin_session(db.user_id) as garmin:
            return service.delete_workout(db, garmin, int(workout_id))

    @server.tool()
    @expected_errors
    def push_workout(workout_id: WorkoutId) -> dict:
        """Send a planned workout to Garmin Connect and schedule it on its date, so it
        syncs to the watch. Only call this when the athlete asks. Safe to retry; pushing
        again re-sends the current version. Also removes past GarminMCP workouts from
        Garmin to keep the watch uncluttered (`cleanup`)."""
        today = dt.date.today()
        with user_db(session_factory) as db, garmin_session(db.user_id) as garmin:
            return service.push_workout(db, garmin, int(workout_id), today)
