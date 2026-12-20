"""MCP tools for completed runs."""

from datetime import date, timedelta
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from sqlalchemy.orm import sessionmaker

from ..adherence.status import planned_block
from ..shared.config import Settings
from ..shared.garmin_client import GarminAccess
from ..shared.sync_state import freshness, last_synced
from ..shared.tool_args import parse_date
from ..shared.tool_errors import expected_errors
from ..shared.users import user_db
from ..shared.weather import fetch_weather
from . import service
from .stream import bins_view
from .sync import DATA_TYPE, sync_activities as run_sync

# Claude Desktop silently drops tool arguments named "session_id", so runs are
# identified by run_id. Arguments are strings for consistency; patterns keep the
# type guidance.
RunId = Annotated[
    str,
    Field(
        pattern=r"^[0-9]+$",
        description="A run_id from list_sessions, as a string, e.g. \"28\".",
    ),
]
RunDate = Annotated[
    str,
    Field(pattern=r"^\d{4}-\d{2}-\d{2}$", description="Local date of the run, YYYY-MM-DD."),
]
Effort = Annotated[
    str,
    Field(pattern=r"^([1-9]|10)$", description="Perceived effort from 1 to 10, as a string, e.g. \"7\"."),
]


def _detail(db, s) -> dict:
    return {**service.session_detail(s), "planned": planned_block(db, s)}


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker) -> None:
    access = GarminAccess(session_factory, settings.token_key)

    def _sync(db) -> dict:
        with access.for_user(db.user_id) as garmin:
            try:
                return run_sync(db, garmin, fetch_weather, settings.initial_sync_days)
            except Exception:
                # End the sync's write transaction first, so saving renewed tokens
                # (in their own transaction) isn't blocked by it.
                db.rollback()
                raise

    @server.tool()
    @expected_errors
    def sync_activities() -> dict:
        """Pull new runs from Garmin Connect into the local database.

        Call this when the user may have run since the last sync (check
        `last_synced_at` / `stale` returned by list_sessions), or when they say
        they just finished a run. Returns the newly stored runs.
        """
        with user_db(session_factory) as db:
            result = _sync(db)
            return {
                "new_sessions": [service.summarize(s) for s in result["new_sessions"]],
                "older_runs_given_hr_pace_bins": result["streams_backfilled"],
                "runs_linked_to_planned_workouts": result["runs_linked"],
                "last_synced_at": result["last_synced_at"].isoformat(),
            }

    @server.tool()
    @expected_errors
    def list_sessions(
        start_date: RunDate | None = None,
        end_date: RunDate | None = None,
        activity_type: str | None = None,
        refresh: bool = False,
    ) -> dict:
        """List completed runs as one-line summaries, newest first.

        Args:
            start_date: YYYY-MM-DD, inclusive. Defaults to 14 days ago.
            end_date: YYYY-MM-DD, inclusive. Defaults to today.
            activity_type: optional filter, e.g. "running" or "treadmill_running".
            refresh: if true, sync from Garmin first. Use it when `stale` is true
                or the user mentions a run that isn't listed.

        Every response includes `today`, `last_synced_at` and `stale`, so you can
        resolve relative dates and tell whether recent runs might be missing.
        Use get_session with a run_id from here for one run's detail.
        """
        end = parse_date(end_date) if end_date else date.today()
        start = parse_date(start_date) if start_date else end - timedelta(days=14)
        with user_db(session_factory) as db:
            if refresh or last_synced(db, DATA_TYPE) is None:
                _sync(db)
            return {
                **freshness(db, DATA_TYPE, settings.stale_after_minutes),
                "today": date.today().strftime("%Y-%m-%d %a"),
                "range": [start.isoformat(), end.isoformat()],
                "sessions": service.list_sessions(db, start, end, activity_type),
            }

    @server.tool()
    @expected_errors
    def get_session(run_id: RunId | None = None, date: RunDate | None = None) -> dict:
        """Full detail for one run: per-interval segments (grouped by workout step),
        lap splits, HR, cadence, work/recovery summaries, HR drift, weather, any
        saved effort/evaluation, and `planned`: the planned workout it is linked to,
        compared step by step (target vs actual per rep) or by totals.

        Pass exactly one of:
            date: when the user names a day ("today", "last Friday"). If that day
                has several runs, their summaries are returned instead; call again
                with the chosen run_id.
            run_id: when you already have one from list_sessions.
        """
        if (run_id is None) == (date is None):
            raise ValueError("Pass exactly one of run_id or date.")
        with user_db(session_factory) as db:
            fresh = freshness(db, DATA_TYPE, settings.stale_after_minutes)
            if run_id is not None:
                s = service.get_session(db, int(run_id))
                if s is None:
                    raise ValueError(f"No run with id {run_id}.")
                return {**fresh, "session": _detail(db, s)}

            runs = service.sessions_on(db, parse_date(date))
            if not runs:
                hint = " Data may be stale: call sync_activities first." if fresh["stale"] else ""
                raise ValueError(f"No runs on {date}.{hint}")
            if len(runs) > 1:
                return {
                    **fresh,
                    "multiple_runs": [service.summarize(s) for s in runs],
                    "next_step": "Several runs on this date. Call get_session with one run_id.",
                }
            return {**fresh, "session": _detail(db, runs[0])}

    @server.tool()
    @expected_errors
    def get_session_bins(
        run_id: RunId, only: Literal["work", "recovery"] | None = None
    ) -> dict:
        """Heart rate and pace in 30-second bins within each workout step (or each lap
        for runs without a structured workout). Each step's clock starts at 0:00, so
        reps are directly comparable, e.g. how fast HR rose in rep 1 vs rep 6, HR
        spikes (max_hr well above avg_hr), or how quickly HR dropped in each recovery.

        Costs more tokens than get_session; use it when lap-level detail isn't enough.

        Args:
            run_id: from list_sessions or get_session.
            only: "work" for just the reps, "recovery" for just the recoveries.
        """
        with user_db(session_factory) as db:
            s = service.get_session(db, int(run_id))
            if s is None:
                raise ValueError(f"No run with id {run_id}.")
            if not s.bins:
                hint = (
                    "Its HR/pace stream hasn't been fetched yet; call sync_activities "
                    "(it fills in older runs a few at a time) and try again."
                    if s.stream is None
                    else "Garmin has no HR/pace samples for this run."
                )
                raise ValueError(f"No bins for run {run_id}. {hint}")
            return {"session": service.summarize(s), **bins_view(s.bins, only)}

    @server.tool()
    @expected_errors
    def log_session_feedback(
        run_id: RunId, effort: Effort | None = None, evaluation: str | None = None
    ) -> dict:
        """Save how a run felt and/or an evaluation of it. The only editable session fields.

        Args:
            run_id: identifies the run exactly; find it with list_sessions or
                get_session(date=...). Writes never select a run by date.
            effort: perceived effort 1-10, as reported by the athlete.
            evaluation: short written assessment, e.g. what went well, pacing
                issues, whether the session achieved its purpose.
        """
        with user_db(session_factory) as db:
            s = service.log_feedback(
                db, int(run_id), int(effort) if effort is not None else None, evaluation
            )
            return {"saved": True, "session": service.summarize(s), "evaluation": s.evaluation}
