"""Accounts: matching a Garmin login to a user, the invite code, removing a user."""

import hmac
import logging
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import sessionmaker

from ..shared.config import Settings
from ..shared.db import AppSetting, Base, GarminAccount, User
from ..shared.garmin_client import GarminAccess

log = logging.getLogger(__name__)
INVITE_KEY = "invite_code"


class NoAccount(Exception):
    """This Garmin account hasn't signed up."""


class NoProfile(Exception):
    """Garmin logged in but didn't give us a profile id."""


def seed_invite_code(session_factory: sessionmaker, value: str | None) -> None:
    """Use GARMIN_MCP_INVITE_CODE as the first code; after that the admin page owns it."""
    with session_factory() as orm:
        if value and orm.get(AppSetting, INVITE_KEY) is None:
            orm.add(AppSetting(key=INVITE_KEY, value=value))
            orm.commit()


def invite_code(session_factory: sessionmaker) -> str:
    with session_factory() as orm:
        row = orm.get(AppSetting, INVITE_KEY)
        return row.value if row else ""


def set_invite_code(session_factory: sessionmaker, value: str) -> None:
    with session_factory() as orm:
        orm.merge(AppSetting(key=INVITE_KEY, value=value))
        orm.commit()


def invite_ok(session_factory: sessionmaker, given: str) -> bool:
    """Empty stored code = sign-ups closed."""
    code = invite_code(session_factory)
    return bool(code) and hmac.compare_digest(given.encode(), code.encode())


def record_login(session_factory: sessionmaker, settings: Settings, access: GarminAccess,
                 garmin: Any, create: bool) -> int:
    """Find (or, if `create`, make) the user for this Garmin account and save its tokens.

    Raises NoAccount when the account is unknown and `create` is false.
    """
    profile_id = getattr(garmin, "profile_id", None)
    if profile_id is None:
        raise NoProfile()
    with session_factory() as orm:
        account = orm.scalar(select(GarminAccount).where(GarminAccount.garmin_profile_id == profile_id))
        if account is not None:
            user = orm.get(User, account.user_id)
        elif create:
            user = User(name=getattr(garmin, "full_name", None) or "athlete")
            orm.add(user)
        else:
            raise NoAccount()
        user.is_admin = profile_id == settings.admin_profile_id
        try:
            user.time_zone = garmin.get_user_timezone() or user.time_zone
        except Exception:  # best effort; the old value (or the server's zone) is used
            pass
        orm.commit()
        user_id = user.id
    access.save_login(user_id, garmin)
    log.info("Login completed for user %s", user_id)
    return user_id


def user_tables() -> list:
    """Every table with a user_id column, children before parents."""
    return [t for t in reversed(Base.metadata.sorted_tables) if "user_id" in t.c]


def delete_user(session_factory: sessionmaker, user_id: int) -> None:
    """Remove a user and everything that belongs to them, in one transaction."""
    with session_factory() as orm:
        for table in user_tables():
            orm.execute(delete(table).where(table.c.user_id == user_id))
        orm.execute(delete(User).where(User.id == user_id))
        orm.commit()
    log.info("Removed user %s", user_id)
