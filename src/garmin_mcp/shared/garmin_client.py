"""Per-user Garmin clients built from tokens stored encrypted in the database.

Each Garmin login has one owner: its garmin_accounts row. Renewing tokens
invalidates the previous refresh token, so any second copy would be cut off.
The library may renew on any request, so for_user() holds the user's lock for
the whole Garmin operation and saves renewed tokens before releasing it, in a
transaction of their own, even if the operation fails.

The lock lives in this process: this assumes a single server process.
"""

import json
import logging
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

from garminconnect import Garmin
from garminconnect.exceptions import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from sqlalchemy.orm import sessionmaker

from .crypto import InvalidToken, decrypt, encrypt
from .db import GarminAccount
from .scoped import UserScopedDB

log = logging.getLogger(__name__)
LOGIN_HINT = "Run `garmin-mcp-login` in a terminal to connect Garmin again."


class GarminNotConnected(RuntimeError):
    """No usable Garmin login for this user; they need to log in again."""


class GarminUnavailable(RuntimeError):
    """A temporary Garmin problem (rate limit). The login is kept."""


def is_auth_failure(e: BaseException) -> bool:
    """Garmin refused the tokens. Uploads report this as a plain 'API Error 401'."""
    if isinstance(e, GarminConnectAuthenticationError):
        return True
    status = getattr(getattr(e, "response", None), "status_code", None)
    return status == 401 or str(e).startswith("API Error 401")


def is_connection_problem(e: BaseException) -> bool:
    """Errors that callers must not swallow, so for_user() can react to them."""
    return is_auth_failure(e) or isinstance(
        e, (GarminNotConnected, GarminUnavailable, GarminConnectTooManyRequestsError)
    )


def login_with_tokens(tokens: str) -> Garmin:
    garmin = Garmin()
    garmin.login(tokenstore=tokens)  # a JSON string is loaded directly, no file
    return garmin


_locks: dict[int, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock_for(user_id: int) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(user_id, threading.Lock())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class GarminAccess:
    def __init__(
        self,
        session_factory: sessionmaker,
        key: str | None,
        client_factory: Callable[[str], Any] | None = None,
    ):
        self._sessions = session_factory
        self._key = key
        self._client_factory = client_factory

    @contextmanager
    def for_user(self, user_id: int) -> Iterator[Any]:
        with _lock_for(user_id):
            tokens = self._load(user_id)  # read after taking the lock: may have just been renewed
            garmin, dead = None, False
            try:
                garmin = (self._client_factory or login_with_tokens)(tokens)
                yield garmin
            except GarminConnectTooManyRequestsError as e:
                raise GarminUnavailable("Garmin is rate-limiting requests; try again in a few minutes.") from e
            except Exception as e:
                if not is_auth_failure(e):
                    raise
                dead = True
                self._mark_needs_login(user_id, e)
                raise GarminNotConnected(f"Garmin login expired or was revoked. {LOGIN_HINT}") from e
            finally:
                if garmin is not None and not dead:
                    self._save_if_renewed(user_id, tokens, garmin.client.dumps())

    def save_login(self, user_id: int, garmin: Any) -> None:
        """Store a fresh login (from garmin-mcp-login), replacing any previous one."""
        key = self._require_key()
        with _lock_for(user_id), self._sessions() as orm:
            db = UserScopedDB(orm, user_id)
            account = db.first(db.select(GarminAccount))
            if account is None:
                account = GarminAccount()
                db.add(account)
            account.garmin_profile_id = getattr(garmin, "profile_id", None)
            account.tokens_encrypted = encrypt(key, garmin.client.dumps())
            account.status = "active"
            account.last_error = None
            account.last_renewed_at = _now()
            db.commit()

    def _require_key(self) -> str:
        if not self._key:
            raise GarminNotConnected(
                "GARMIN_MCP_TOKEN_KEY is not set, so stored Garmin tokens can't be read. "
                "Set it in the server's environment."
            )
        return self._key

    def _account(self, orm: Any, user_id: int) -> GarminAccount | None:
        db = UserScopedDB(orm, user_id)
        return db.first(db.select(GarminAccount))

    def _load(self, user_id: int) -> str:
        key = self._require_key()
        with self._sessions() as orm:
            account = self._account(orm, user_id)
            if account is None or account.tokens_encrypted is None:
                reason = f" ({account.last_error})" if account and account.last_error else ""
                raise GarminNotConnected(f"Garmin is not connected{reason}. {LOGIN_HINT}")
            try:
                return decrypt(key, account.tokens_encrypted)
            except InvalidToken:
                # Not cleared: a wrong key is a server mistake, not a dead login.
                raise GarminNotConnected(
                    "Stored Garmin tokens can't be decrypted (was GARMIN_MCP_TOKEN_KEY changed?)."
                ) from None

    def _save_if_renewed(self, user_id: int, before: str, after: str) -> None:
        if json.loads(after) == json.loads(before):
            return
        with self._sessions() as orm:
            account = self._account(orm, user_id)
            account.tokens_encrypted = encrypt(self._require_key(), after)
            account.status = "active"
            account.last_error = None
            account.last_renewed_at = _now()
            orm.commit()
        log.info("Saved renewed Garmin tokens for user %s", user_id)

    def _mark_needs_login(self, user_id: int, e: BaseException) -> None:
        with self._sessions() as orm:
            account = self._account(orm, user_id)
            account.tokens_encrypted = None
            account.status = "needs_login"
            account.last_error = f"{type(e).__name__}: {e}"[:300]
            orm.commit()
        log.warning("Garmin login for user %s is no longer valid", user_id)
