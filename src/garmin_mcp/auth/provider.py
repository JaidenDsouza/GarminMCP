"""Our OAuth 2.1 authorization server, plugged into the MCP SDK.

The SDK serves the endpoints (discovery, /register, /authorize, /token, /revoke)
and checks PKCE, redirect URIs, expiry and scopes. This provider stores clients,
logins in progress, codes and tokens, and decides which user a token belongs to
(the token's `subject` is our user id).

Codes and tokens are random 256-bit strings, stored only as SHA-256 hashes: we
never need them back, we only compare. (A slow password hash isn't needed: they
are random, not guessable like passwords.) Refresh tokens rotate: using one
deletes it and its access token and issues a new pair.
"""

import hashlib
import secrets
import time
from collections.abc import Callable
from typing import Any, TypeVar

import anyio.to_thread
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from sqlalchemy import delete
from sqlalchemy.orm import sessionmaker

from ..shared.db import AuthToken, OAuthClient, OAuthCode, OAuthRequest

SCOPE = "garmin"
ACCESS_TTL_S = 60 * 60  # 1 hour
REFRESH_TTL_S = 30 * 24 * 60 * 60  # 30 days
CODE_TTL_S = 5 * 60
REQUEST_TTL_S = 10 * 60  # time to fill in the login form

T = TypeVar("T")


def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _new_secret() -> str:
    return secrets.token_urlsafe(32)


class LoginExpired(Exception):
    """The login link is unknown or too old; start again from the app."""


class GarminOAuthProvider:
    def __init__(self, session_factory: sessionmaker, public_url: str, now: Callable[[], float] = time.time):
        self._sessions = session_factory
        self._login_url = f"{public_url}/login"
        self._now = now

    async def _run(self, fn: Callable[[], T]) -> T:
        # Database calls are synchronous; keep them off the event loop.
        return await anyio.to_thread.run_sync(fn)

    # --- Clients -------------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        def load():
            with self._sessions() as orm:
                row = orm.get(OAuthClient, client_id)
                return OAuthClientInformationFull.model_validate(row.info) if row else None

        return await self._run(load)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        def save():
            with self._sessions() as orm:
                orm.merge(OAuthClient(client_id=client_info.client_id, info=client_info.model_dump(mode="json")))
                orm.commit()

        await self._run(save)

    # --- Authorization -------------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """Remember the request and send the browser to our login page."""
        request_id = _new_secret()

        def save():
            with self._sessions() as orm:
                # Tidy up expired rows; they are already refused, this only keeps tables small.
                orm.execute(delete(OAuthRequest).where(OAuthRequest.expires_at < self._now()))
                orm.execute(delete(OAuthCode).where(OAuthCode.expires_at < self._now()))
                orm.execute(delete(AuthToken).where(AuthToken.expires_at < int(self._now())))
                orm.add(OAuthRequest(id=request_id, client_id=client.client_id,
                                     params=params.model_dump(mode="json"),
                                     expires_at=self._now() + REQUEST_TTL_S))
                orm.commit()

        await self._run(save)
        return construct_redirect_uri(self._login_url, request=request_id)

    def login_request(self, request_id: str) -> dict[str, Any]:
        """The pending request behind a login link (sync: called by the login page)."""
        with self._sessions() as orm:
            row = orm.get(OAuthRequest, request_id)
            if row is None or row.expires_at < self._now():
                raise LoginExpired()
            return {"client_id": row.client_id, "params": row.params}

    def complete_login(self, request_id: str, user_id: int) -> str:
        """The user logged in: issue a one-time code and return the redirect back to the app."""
        code = _new_secret()
        with self._sessions() as orm:
            row = orm.get(OAuthRequest, request_id)
            if row is None or row.expires_at < self._now():
                raise LoginExpired()
            params = AuthorizationParams.model_validate(row.params)
            orm.add(OAuthCode(code_hash=_hash(code), client_id=row.client_id, user_id=user_id,
                              params=row.params, expires_at=self._now() + CODE_TTL_S))
            orm.delete(row)  # a login link works once
            orm.commit()
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        def load():
            with self._sessions() as orm:
                row = orm.get(OAuthCode, _hash(authorization_code))
                if row is None:
                    return None
                p = AuthorizationParams.model_validate(row.params)
                return AuthorizationCode(
                    code=authorization_code, scopes=p.scopes or [SCOPE], expires_at=row.expires_at,
                    client_id=row.client_id, code_challenge=p.code_challenge, redirect_uri=p.redirect_uri,
                    redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
                    resource=p.resource, subject=str(row.user_id),
                )

        return await self._run(load)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        def exchange():
            with self._sessions() as orm:
                # Delete first: if two requests race with the same code, only one finds it.
                gone = orm.execute(delete(OAuthCode).where(OAuthCode.code_hash == _hash(authorization_code.code)))
                if gone.rowcount != 1:
                    raise TokenError("invalid_grant", "authorization code already used")
                tokens = self._issue(orm, int(authorization_code.subject), client.client_id,
                                     authorization_code.scopes, authorization_code.resource)
                orm.commit()
                return tokens

        return await self._run(exchange)

    # --- Tokens --------------------------------------------------------------

    def _issue(self, orm: Any, user_id: int, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh, pair = _new_secret(), _new_secret(), _new_secret()
        now = int(self._now())
        for secret, kind, ttl in ((access, "access", ACCESS_TTL_S), (refresh, "refresh", REFRESH_TTL_S)):
            orm.add(AuthToken(token_hash=_hash(secret), kind=kind, pair_id=pair, client_id=client_id,
                              user_id=user_id, scopes=scopes, resource=resource, expires_at=now + ttl))
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL_S, refresh_token=refresh, scope=" ".join(scopes))

    def _load_token(self, secret: str, kind: str) -> AuthToken | None:
        with self._sessions() as orm:
            row = orm.get(AuthToken, _hash(secret))
            if row is None or row.kind != kind or row.expires_at < int(self._now()):
                return None
            return row

    async def load_access_token(self, token: str) -> AccessToken | None:
        def load():
            row = self._load_token(token, "access")
            if row is None:
                return None
            return AccessToken(token=token, client_id=row.client_id, scopes=row.scopes,
                               expires_at=row.expires_at, resource=row.resource, subject=str(row.user_id))

        return await self._run(load)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        def load():
            row = self._load_token(refresh_token, "refresh")
            if row is None:
                return None
            return RefreshToken(token=refresh_token, client_id=row.client_id, scopes=row.scopes,
                                expires_at=row.expires_at, resource=row.resource, subject=str(row.user_id))

        return await self._run(load)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        def rotate():
            with self._sessions() as orm:
                row = orm.get(AuthToken, _hash(refresh_token.token))
                if row is None or row.kind != "refresh":
                    raise TokenError("invalid_grant", "refresh token already used")
                orm.execute(delete(AuthToken).where(AuthToken.pair_id == row.pair_id))
                tokens = self._issue(orm, row.user_id, client.client_id, scopes, row.resource)
                orm.commit()
                return tokens

        return await self._run(rotate)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        def revoke():
            with self._sessions() as orm:
                row = orm.get(AuthToken, _hash(token.token))
                if row is not None:
                    orm.execute(delete(AuthToken).where(AuthToken.pair_id == row.pair_id))
                    orm.commit()

        await self._run(revoke)
