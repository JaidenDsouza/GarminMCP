"""Resolves the calling user. Locally there is a single user, created on first run."""

from contextlib import contextmanager
from collections.abc import Iterator

from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from .db import User
from .scoped import UserScopedDB

LOCAL_USER_NAME = "local"


def current_user_id(session_factory: sessionmaker) -> int:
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
        yield UserScopedDB(orm, user_id)
