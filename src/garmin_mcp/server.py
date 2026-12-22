"""Server entry point."""

import logging

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer

from .activities import tools as activity_tools
from .auth import login as login_page
from .auth.provider import SCOPE, GarminOAuthProvider
from .adherence import tools as adherence_tools
from .notes import tools as note_tools
from .workouts import tools as workout_tools
from .shared.call_log import log_tool_calls
from .shared.config import Settings, load_settings
from .shared.db import init_db, make_engine
from .shared.users import require_auth

INSTRUCTIONS = """You are connected to the athlete's Garmin running data and coaching memory.
Run data is a local copy of Garmin: check `stale`/`last_synced_at` in responses and
refresh when recent runs might be missing. Paces are min:sec per km.
To look at a specific run: call list_sessions for the dates, then get_session
with its run_id.
Coaching context: call get_athlete_summary before creating, editing or pushing
workouts and before giving training advice (it has goals, injuries, constraints and
recent training); otherwise call it when context would help. When the athlete shares
a goal, injury, constraint or preference, save it with save_note.
Planning: plans are weekly (Mon-Sun). Check get_plan before planning. Add each
workout with create_workout; it is saved to the plan only. Send a workout to the
watch with push_workout only when the athlete asks for it.
Planned vs actual: runs are linked to planned workouts at sync when it is certain;
get_session shows the comparison. Unclear cases are listed in `needs_decision`:
ask the athlete which workout the run was, then call link_run."""


def build_server(settings: Settings | None = None) -> MCPServer:
    settings = settings or load_settings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    session_factory = init_db(make_engine(settings.database_url))

    auth_kwargs, provider = {}, None
    if settings.auth_enabled:
        url = settings.public_url
        provider = GarminOAuthProvider(session_factory, url)
        auth_kwargs = {
            "auth_server_provider": provider,
            "auth": AuthSettings(
                issuer_url=url,
                resource_server_url=f"{url}/mcp",
                validate_token_resource=True,  # refuse tokens issued for another server
                required_scopes=[SCOPE],
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
                ),
                revocation_options=RevocationOptions(enabled=True),
            ),
        }
    require_auth(settings.auth_enabled)

    server = MCPServer(name="garmin-mcp", instructions=INSTRUCTIONS, middleware=[log_tool_calls], **auth_kwargs)
    activity_tools.register(server, settings, session_factory)
    workout_tools.register(server, settings, session_factory)
    note_tools.register(server, settings, session_factory)
    adherence_tools.register(server, settings, session_factory)
    if provider is not None:
        login_page.register(server, settings, session_factory, provider)
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    settings = load_settings()
    server = build_server(settings)
    if settings.transport == "http":
        server.run("streamable-http", host=settings.host, port=settings.port)
    else:
        server.run("stdio")
