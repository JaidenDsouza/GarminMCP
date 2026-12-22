"""User-scoped data access: reads are filtered by user_id, inserts are stamped with it."""

from datetime import date, datetime, tzinfo
from typing import Any, TypeVar

from sqlalchemy import Select, select
from sqlalchemy.orm import Session as OrmSession

from .db import Base

M = TypeVar("M", bound=Base)


class UserScopedDB:
    def __init__(self, orm: OrmSession, user_id: int, tz: tzinfo | None = None):
        self._orm = orm
        self.user_id = user_id
        # The user's time zone; without one, the server's (on Railway that is UTC).
        self.tz = tz or datetime.now().astimezone().tzinfo

    def today(self) -> date:
        """Today's date where the athlete is, not where the server is."""
        return datetime.now(self.tz).date()

    def select(self, model: type[M], *where: Any) -> Select[tuple[M]]:
        return select(model).where(model.user_id == self.user_id, *where)

    def all(self, stmt: Select[tuple[M]]) -> list[M]:
        self._check(stmt)
        return list(self._orm.scalars(stmt))

    def first(self, stmt: Select[tuple[M]]) -> M | None:
        self._check(stmt)
        return self._orm.scalars(stmt).first()

    def scalar(self, stmt: Select) -> Any:
        self._check(stmt)
        return self._orm.scalar(stmt)

    def get(self, model: type[M], row_id: int) -> M | None:
        return self.first(self.select(model, model.id == row_id))

    def add(self, obj: Base) -> None:
        obj.user_id = self.user_id
        self._orm.add(obj)

    def delete(self, obj: Base) -> None:
        if obj.user_id != self.user_id:
            raise PermissionError("Row does not belong to the current user")
        self._orm.delete(obj)

    def flush(self) -> None:
        self._orm.flush()

    def commit(self) -> None:
        self._orm.commit()

    def rollback(self) -> None:
        self._orm.rollback()

    def _check(self, stmt: Select) -> None:
        # Reject statements not built with self.select().
        where = stmt.whereclause
        rendered = "" if where is None else str(where.compile(compile_kwargs={"literal_binds": True}))
        if f"user_id = {self.user_id}" not in rendered:
            raise PermissionError("Query is not scoped to the current user")
