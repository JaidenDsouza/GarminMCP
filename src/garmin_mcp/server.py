"""Server entry point."""

import logging
import socket
from urllib.parse import urlparse

import uvicorn
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from .activities import tools as activity_tools
from . import auth
from .auth.provider import SCOPE, GarminOAuthProvider
from .adherence import tools as adherence_tools
from .notes import tools as note_tools
from .workouts import tools as workout_tools
from .shared.call_log import tool_call_logger
from .shared.config import Settings, load_settings
from .shared.db import make_engine, session_factory as open_db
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
    session_factory = open_db(make_engine(settings.database_url))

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

    # Hosted: log tool names only, since arguments can hold other people's notes.
    logger = tool_call_logger(include_arguments=not settings.auth_enabled)
    server = MCPServer(name="garmin-mcp", instructions=INSTRUCTIONS, middleware=[logger], **auth_kwargs)
    activity_tools.register(server, settings, session_factory)
    workout_tools.register(server, settings, session_factory)
    note_tools.register(server, settings, session_factory)
    adherence_tools.register(server, settings, session_factory)
    if settings.transport == "http":

        @server.custom_route("/health", methods=["GET"], include_in_schema=False)
        async def health(request: Request) -> PlainTextResponse:
            return PlainTextResponse("ok")

    if provider is not None:
        auth.register(server, settings, session_factory, provider)
    return server


def transport_security(settings: Settings) -> TransportSecuritySettings | None:
    """Public server: only answer requests addressed to our own hostname.
    (On localhost the SDK already does this itself.)"""
    if not settings.auth_enabled:
        return None
    origin = settings.public_url
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=[urlparse(origin).netloc],
        allowed_origins=[origin, "https://claude.ai", "https://claude.com"],
    )


def listening_socket(host: str, port: int) -> socket.socket | None:
    """For "::", one socket for IPv6 *and* IPv4. Python's asyncio would make it IPv6-only,
    and Railway's health check and proxy may connect over either."""
    if host != "::":
        return None  # uvicorn opens it
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
    sock.bind(("::", port))
    return sock


def http_server(server: MCPServer, settings: Settings) -> tuple[uvicorn.Server, list[socket.socket] | None]:
    app = server.streamable_http_app(transport_security=transport_security(settings), host=settings.host)
    web = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port, log_level="info"))
    sock = listening_socket(settings.host, settings.port)
    return web, [sock] if sock else None


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(name)s %(levelname)s %(message)s")
    settings = load_settings()
    server = build_server(settings)
    if settings.transport == "http":
        web, sockets = http_server(server, settings)
        web.run(sockets=sockets)
    else:
        server.run("stdio")
