"""OAuth authorization server, login and sign-up pages, admin page."""

from mcp.server.mcpserver import MCPServer
from sqlalchemy.orm import sessionmaker

from ..shared.config import Settings
from ..shared.garmin_client import GarminAccess
from . import admin, login
from .accounts import seed_invite_code
from .forms import GarminForm
from .provider import GarminOAuthProvider


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker,
             provider: GarminOAuthProvider) -> None:
    seed_invite_code(session_factory, settings.invite_code)
    form = GarminForm(server, settings.trust_proxy)
    access = GarminAccess(session_factory, settings.token_key)
    login.register(server, settings, session_factory, provider, form, access)
    admin.register(server, settings, session_factory, form, access)
