"""MCP tools for athlete notes and the athlete summary."""

import datetime as dt
from typing import Literal

from mcp.server.mcpserver import MCPServer
from sqlalchemy.orm import sessionmaker

from ..activities.sync import DATA_TYPE
from ..shared.config import Settings
from ..shared.sync_state import freshness
from ..shared.tool_errors import expected_errors
from ..shared.users import user_db
from . import service

NoteType = Literal["goal", "injury", "constraint", "preference", "other"]


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker) -> None:
    @server.tool()
    @expected_errors
    def get_athlete_summary() -> dict:
        """What a coach checks before coaching: the current note of each type (goal,
        injury, constraint, preference, other), this week's plan, and recent training
        computed from synced runs (km per week for 4 weeks, last runs).

        Always call this before creating, editing or pushing workouts and before giving
        training advice; otherwise call it whenever athlete context would help.
        If `stale` is true, recent runs may be missing: call sync_activities.
        """
        with user_db(session_factory) as db:
            return {
                **freshness(db, DATA_TYPE, settings.stale_after_minutes),
                **service.athlete_summary(db, dt.date.today()),
            }

    @server.tool()
    @expected_errors
    def save_note(type: NoteType, text: str) -> dict:
        """Record what the athlete tells you about their goals, injuries, constraints
        (e.g. schedule, availability) or preferences.

        Notes are never edited: the newest note of a type REPLACES the previous one as
        the current state. So `text` must describe the full current state of that type,
        including anything from the previous note that is still true. E.g. if the
        current injury note is "Sore left knee" and the athlete's Achilles is now tight,
        save "Left knee improving; right Achilles tight", not just "Achilles tight".
        To clear a type, save e.g. "No current injuries". To fix a mistake, save a
        corrected note. Older notes stay readable via list_notes.

        Args:
            type: goal, injury, constraint, preference, or other.
            text: the full current state for that type, in plain language.
        """
        with user_db(session_factory) as db:
            note = service.save_note(db, type, text)
            return {"saved": service.note_view(note), "replaces_previous_of_type": True}

    @server.tool()
    @expected_errors
    def list_notes(type: NoteType | None = None) -> dict:
        """History of notes, newest first, e.g. to see how goals or an injury changed
        over time. The first note of each type is the current one.

        Args:
            type: optional filter: goal, injury, constraint, preference, or other.
        """
        with user_db(session_factory) as db:
            return {"notes": service.list_notes(db, type)}
