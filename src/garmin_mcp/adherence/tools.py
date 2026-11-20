"""MCP tool for linking a run to its planned workout by hand."""

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field
from sqlalchemy.orm import sessionmaker

from ..activities.tools import RunId
from ..shared.config import Settings
from ..shared.tool_errors import expected_errors
from ..shared.users import user_db
from . import link

WorkoutOrNone = Annotated[
    str,
    Field(
        pattern=r"^([0-9]+|none)$",
        description='A workout_id from get_plan, e.g. "12", or "none" if the run was not a planned workout.',
    ),
]


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker) -> None:
    @server.tool()
    @expected_errors
    def link_run(run_id: RunId, workout_id: WorkoutOrNone) -> dict:
        """Record which planned workout a run was, after asking the athlete. Use it for
        the cases in `needs_decision` (get_plan / get_athlete_summary), or when the
        athlete says a run was a different workout. Clear cases are linked at sync.

        A workout has one run: linking moves it away from any run linked before.
        Sync never changes this decision. If the athlete gives a reason worth
        remembering (e.g. moved for the weather), also save it with save_note.

        Args:
            run_id: from list_sessions or needs_decision.
            workout_id: the planned workout, or "none" if the run wasn't one.
        """
        with user_db(session_factory) as db:
            wid = None if workout_id == "none" else int(workout_id)
            return link.link_run(db, int(run_id), wid)
