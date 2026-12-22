"""Resolves the calling user.

Over HTTP with auth on, the user is the `subject` of the request's access token,
which the SDK's auth middleware has already checked. Over stdio (Claude Desktop on
this machine) there is no token and the single local user is used.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from mcp.server.auth.middleware.auth_context import get_access_token
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from .db import User
from .scoped import UserScopedDB

LOCAL_USER_NAME = "local"
_auth_required = False


def require_auth(required: bool) -> None:
    """Set by build_server(). When true, a call without a token is refused rather
    than falling back to the local user (whose data would otherwise be exposed)."""
    global _auth_required
    _auth_required = required


def current_user_id(session_factory: sessionmaker) -> int:
    token = get_access_token()
    if token is not None and token.subject:
        return int(token.subject)
    if _auth_required:
        raise PermissionError("No authenticated user for this request")
    with session_factory() as orm:
        user = orm.scalar(select(User).where(User.name == LOCAL_USER_NAME))
        if user is None:
            user = User(name=LOCAL_USER_NAME)
            orm.add(user)
            orm.commit()
        return user.id


@contextmanager
def user_db(session_factory: sessionmaker) -> Iterator[UserScopedDB]:
    user_id = current_user_id(session_factory)
    with session_factory() as orm:
        user = orm.get(User, user_id)
        yield UserScopedDB(orm, user_id, _zone(user.time_zone if user else None))


def _zone(name: str | None):
    try:
        return ZoneInfo(name) if name else None
    except ZoneInfoNotFoundError:
        return None
