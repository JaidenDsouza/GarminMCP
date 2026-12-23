"""The login page that OAuth's /authorize sends the browser to.

A friend logs in with their Garmin account (identity = Garmin profile id). The
invite code is only needed the first time a Garmin account signs up. The password
goes to Garmin once and is never stored or logged; the Garmin tokens are saved
encrypted (shared/garmin_client.py). Then a one-time code is issued and the browser
goes back to the app (Claude), which exchanges it for our tokens.
"""

import hmac
import html
import logging
import secrets
import time
from collections import defaultdict, deque
from typing import Any

import anyio.to_thread
from garminconnect import Garmin
from garminconnect.exceptions import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from mcp.server.mcpserver import MCPServer
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from ..shared.config import Settings
from ..shared.db import GarminAccount, User
from ..shared.garmin_client import GarminAccess
from .provider import GarminOAuthProvider, LoginExpired

log = logging.getLogger(__name__)
ATTEMPTS_PER_WINDOW = 10
WINDOW_S = 15 * 60
MFA_TTL_S = 5 * 60


def garmin_login(email: str, password: str) -> tuple[Any, Any]:
    """Log in to Garmin. Returns (client, None), or (client, state) if Garmin wants an MFA code."""
    garmin = Garmin(email=email, password=password, return_on_mfa=True)
    status, state = garmin.login()
    if status == "needs_mfa":
        return garmin, state
    # With return_on_mfa the library returns before loading the profile even when
    # no MFA was needed; resume_login() loads it in the MFA case.
    garmin._load_profile_and_settings()
    return garmin, None


def garmin_resume(garmin: Any, state: Any, code: str) -> None:
    garmin.resume_login(state, code)


class LoginError(Exception):
    """Shown to the person on the login page."""


class RateLimiter:
    """At most N attempts per address per window. In memory: one server process."""

    def __init__(self, limit: int = ATTEMPTS_PER_WINDOW, window_s: int = WINDOW_S):
        self.limit, self.window_s = limit, window_s
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str) -> bool:
        now, hits = time.monotonic(), self._hits[key]
        while hits and hits[0] < now - self.window_s:
            hits.popleft()
        if len(hits) >= self.limit:
            return False
        hits.append(now)
        return True


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>GarminMCP: connect your Garmin</title>
<style>
 body {{ font: 16px/1.5 system-ui, sans-serif; max-width: 26rem; margin: 3rem auto; padding: 0 1rem; color: #1d1d1f; }}
 h1 {{ font-size: 1.4rem; }} label {{ display: block; margin-top: 1rem; font-weight: 600; }}
 input {{ width: 100%; padding: .6rem; font-size: 1rem; box-sizing: border-box; }}
 button {{ margin-top: 1.5rem; width: 100%; padding: .7rem; font-size: 1rem; }}
 .error {{ background: #fdecea; color: #8a1c1c; padding: .7rem; border-radius: 6px; }}
 .hint {{ color: #555; font-size: .9rem; font-weight: 400; }}
</style></head><body>
<h1>Connect your Garmin account</h1>
{body}
</body></html>"""

LOGIN_FORM = """{error}
<p>Your coach in Claude will read your runs and can send workouts to your watch.
Your Garmin password is sent to Garmin once and never stored.</p>
<form method="post" action="/login">
 <input type="hidden" name="request" value="{request}">
 <label>Garmin email <input name="email" type="email" autocomplete="username" required value="{email}"></label>
 <label>Garmin password <input name="password" type="password" autocomplete="current-password" required></label>
 <label>Invite code <span class="hint">(only needed the first time)</span>
  <input name="invite" autocomplete="off" value="{invite}"></label>
 <button type="submit">Connect</button>
</form>"""

MFA_FORM = """{error}
<p>Garmin sent you a verification code. Enter it to finish connecting.</p>
<form method="post" action="/login/mfa">
 <input type="hidden" name="pending" value="{pending}">
 <label>Verification code <input name="code" inputmode="numeric" autocomplete="one-time-code" required></label>
 <button type="submit">Finish</button>
</form>"""


def _page(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(PAGE.format(body=body), status_code=status, headers={"Cache-Control": "no-store"})


def _error(message: str) -> str:
    return f'<p class="error">{html.escape(message)}</p>' if message else ""


def _login_form(request_id: str, email: str = "", invite: str = "", error: str = "", status: int = 200):
    return _page(LOGIN_FORM.format(error=_error(error), request=html.escape(request_id),
                                   email=html.escape(email), invite=html.escape(invite)), status)


def _expired() -> HTMLResponse:
    return _page(_error("This login link has expired. Go back to Claude and connect again."), 400)


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker,
             provider: GarminOAuthProvider) -> None:
    limiter = RateLimiter()
    pending_mfa: dict[str, dict[str, Any]] = {}  # in memory: one server process
    access = GarminAccess(session_factory, settings.token_key)

    def invite_ok(invite: str) -> bool:
        return bool(settings.invite_code) and hmac.compare_digest(invite.encode(), settings.invite_code.encode())

    def finish(request_id: str, garmin: Any, invite: str) -> str:
        """Find or create the user for this Garmin account, save its tokens, issue the code."""
        profile_id = getattr(garmin, "profile_id", None)
        if profile_id is None:
            raise LoginError("Garmin didn't return your profile. Please try again.")
        with session_factory() as orm:
            account = orm.scalar(select(GarminAccount).where(GarminAccount.garmin_profile_id == profile_id))
            if account is not None:
                user = orm.get(User, account.user_id)
            elif not invite_ok(invite):
                raise LoginError("First time here? Enter the invite code you were given.")
            else:
                user = User(name=getattr(garmin, "full_name", None) or "athlete")
                orm.add(user)
            user.is_admin = profile_id == settings.admin_profile_id
            try:
                user.time_zone = garmin.get_user_timezone() or user.time_zone
            except Exception:  # best effort; the old value (or UTC) is used
                pass
            orm.commit()
            user_id = user.id
        access.save_login(user_id, garmin)
        log.info("Login completed for user %s", user_id)
        return provider.complete_login(request_id, user_id)

    def garmin_problem(e: Exception) -> str:
        if isinstance(e, GarminConnectTooManyRequestsError):
            return "Garmin is busy right now. Please wait a few minutes and try again."
        if isinstance(e, GarminConnectAuthenticationError):
            return "Garmin didn't accept that email and password."
        log.warning("Garmin login failed: %s", type(e).__name__)
        return "Couldn't reach Garmin. Please try again."

    @server.custom_route("/login", methods=["GET"], include_in_schema=False)
    async def login_page(request: Request) -> Response:
        request_id = request.query_params.get("request", "")
        try:
            provider.login_request(request_id)
        except LoginExpired:
            return _expired()
        return _login_form(request_id)

    @server.custom_route("/login", methods=["POST"], include_in_schema=False)
    async def login_submit(request: Request) -> Response:
        form = await request.form()
        request_id = str(form.get("request", ""))
        email, password = str(form.get("email", "")).strip(), str(form.get("password", ""))
        invite = str(form.get("invite", "")).strip()
        if not limiter.allow(request.client.host if request.client else "unknown"):
            return _login_form(request_id, email, invite, "Too many attempts. Please wait 15 minutes.", 429)
        try:
            provider.login_request(request_id)
        except LoginExpired:
            return _expired()
        if invite and not invite_ok(invite):
            return _login_form(request_id, email, "", "That invite code isn't right.", 400)
        try:
            garmin, mfa_state = await anyio.to_thread.run_sync(garmin_login, email, password)
        except Exception as e:
            return _login_form(request_id, email, invite, garmin_problem(e), 400)
        if mfa_state is not None:
            pending = secrets.token_urlsafe(32)
            pending_mfa[pending] = {"request": request_id, "garmin": garmin, "state": mfa_state,
                                    "invite": invite, "email": email, "expires": time.monotonic() + MFA_TTL_S}
            return _page(MFA_FORM.format(error="", pending=pending))
        try:
            redirect = await anyio.to_thread.run_sync(finish, request_id, garmin, invite)
        except LoginError as e:
            return _login_form(request_id, email, invite, str(e), 400)
        except LoginExpired:
            return _expired()
        return RedirectResponse(redirect, status_code=302)

    @server.custom_route("/login/mfa", methods=["POST"], include_in_schema=False)
    async def login_mfa(request: Request) -> Response:
        form = await request.form()
        key, code = str(form.get("pending", "")), str(form.get("code", "")).strip()
        if not limiter.allow(request.client.host if request.client else "unknown"):
            return _page(MFA_FORM.format(error=_error("Too many attempts. Please wait 15 minutes."), pending=html.escape(key)), 429)
        entry = pending_mfa.get(key)
        if entry is None or entry["expires"] < time.monotonic():
            pending_mfa.pop(key, None)
            return _expired()
        try:
            await anyio.to_thread.run_sync(garmin_resume, entry["garmin"], entry["state"], code)
        except Exception as e:
            return _page(MFA_FORM.format(error=_error(garmin_problem(e).replace("email and password", "code")),
                                         pending=html.escape(key)), 400)
        pending_mfa.pop(key, None)
        try:
            redirect = await anyio.to_thread.run_sync(finish, entry["request"], entry["garmin"], entry["invite"])
        except LoginError as e:
            return _login_form(entry["request"], entry["email"], entry["invite"], str(e), 400)
        except LoginExpired:
            return _expired()
        return RedirectResponse(redirect, status_code=302)
