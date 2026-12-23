"""Shared by the login, sign-up and admin pages: HTML, rate limit, Garmin login + MFA step.

The Garmin password goes to Garmin once and is never stored, logged or echoed back.
"""

import html
import logging
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from typing import Any

import anyio.to_thread
from garminconnect import Garmin
from garminconnect.exceptions import GarminConnectAuthenticationError, GarminConnectTooManyRequestsError
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import HTMLResponse, Response

log = logging.getLogger(__name__)
ATTEMPTS_PER_WINDOW = 10
WINDOW_S = 15 * 60
MFA_TTL_S = 5 * 60
TOO_MANY = "Too many attempts. Please wait 15 minutes."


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


def garmin_problem(e: Exception, what: str = "email and password") -> str:
    if isinstance(e, GarminConnectTooManyRequestsError):
        return "Garmin is busy right now. Please wait a few minutes and try again."
    if isinstance(e, GarminConnectAuthenticationError):
        return f"Garmin didn't accept that {what}."
    log.warning("Garmin login failed: %s", type(e).__name__)
    return "Couldn't reach Garmin. Please try again."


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
<title>GarminMCP: {title}</title>
<style>
 body {{ font: 16px/1.5 system-ui, sans-serif; max-width: {width}; margin: 3rem auto; padding: 0 1rem; color: #1d1d1f; }}
 h1 {{ font-size: 1.4rem; }} h2 {{ font-size: 1.1rem; margin-top: 2rem; }}
 label {{ display: block; margin-top: 1rem; font-weight: 600; }}
 input {{ width: 100%; padding: .6rem; font-size: 1rem; box-sizing: border-box; }}
 button {{ margin-top: 1.5rem; width: 100%; padding: .7rem; font-size: 1rem; }}
 table {{ border-collapse: collapse; width: 100%; font-size: .95rem; }}
 th, td {{ text-align: left; padding: .45rem .4rem; border-bottom: 1px solid #ddd; }}
 td form button, .inline button {{ margin: 0; width: auto; padding: .3rem .7rem; font-size: .9rem; }}
 .error {{ background: #fdecea; color: #8a1c1c; padding: .7rem; border-radius: 6px; }}
 .ok {{ background: #e8f5e9; color: #1b5e20; padding: .7rem; border-radius: 6px; }}
 .hint {{ color: #555; font-size: .9rem; font-weight: 400; }}
 .danger {{ background: #b3261e; color: #fff; border: 0; border-radius: 4px; }}
 code {{ font-size: 1.05rem; background: #f2f2f2; padding: .15rem .4rem; border-radius: 4px; }}
</style></head><body>
<h1>{title}</h1>
{body}
</body></html>"""

MFA_FORM = """{error}
<p>Garmin sent you a verification code. Enter it to finish.</p>
<form method="post" action="/login/mfa">
 <input type="hidden" name="pending" value="{pending}">
 <label>Verification code <input name="code" inputmode="numeric" autocomplete="one-time-code" required></label>
 <button type="submit">Finish</button>
</form>"""


def page(title: str, body: str, status: int = 200, wide: bool = False) -> HTMLResponse:
    return HTMLResponse(
        PAGE.format(title=html.escape(title), body=body, width="44rem" if wide else "26rem"),
        status_code=status,
        headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY",
                 "Content-Security-Policy": "frame-ancestors 'none'"},
    )


def notice(message: str, kind: str = "error", link: tuple[str, str] | None = None) -> str:
    """A message box. `link` is (href, text) and is added after the escaped message."""
    if not message:
        return ""
    extra = f' <a href="{html.escape(link[0])}">{html.escape(link[1])}</a>' if link else ""
    return f'<p class="{kind}">{html.escape(message)}{extra}</p>'


def client_ip(request: Request, trust_proxy: bool = False) -> str:
    """The address to rate-limit. Behind Railway's proxy every connection comes from the
    proxy, so the real client is in X-Real-IP, which the proxy sets. Without a proxy that
    header is whatever the client sent, so it is only trusted when configured."""
    if trust_proxy and (real := request.headers.get("x-real-ip")):
        return real.strip()
    return request.client.host if request.client else "unknown"


OnSuccess = Callable[[Any], Awaitable[Response]]
ShowForm = Callable[[str, int], Response]  # (notice html, status) -> the page to show again


class GarminForm:
    """Runs a Garmin login from a submitted form, with an MFA step when Garmin asks.

    `on_success(garmin)` decides what happens next (finish OAuth, start an admin
    session); `show_form(notice, status)` redraws the page the person came from.
    """

    def __init__(self, server: MCPServer, trust_proxy: bool = False):
        self.limiter = RateLimiter()
        self.trust_proxy = trust_proxy
        self._pending: dict[str, dict[str, Any]] = {}  # in memory: one server process
        server.custom_route("/login/mfa", methods=["POST"], include_in_schema=False)(self._mfa)

    def allow(self, request: Request) -> bool:
        return self.limiter.allow(client_ip(request, self.trust_proxy))

    async def submit(self, request: Request, email: str, password: str, on_success: OnSuccess,
                     show_form: ShowForm, counted: bool = False) -> Response:
        """`counted`: the caller already took a rate-limit slot for this attempt."""
        if not counted and not self.allow(request):
            return show_form(notice(TOO_MANY), 429)
        try:
            garmin, mfa_state = await anyio.to_thread.run_sync(garmin_login, email, password)
        except Exception as e:
            return show_form(notice(garmin_problem(e)), 400)
        if mfa_state is None:
            return await on_success(garmin)
        now = time.monotonic()
        for key in [k for k, v in self._pending.items() if v["expires"] < now]:
            del self._pending[key]
        key = secrets.token_urlsafe(32)
        self._pending[key] = {"garmin": garmin, "state": mfa_state, "on_success": on_success,
                              "expires": now + MFA_TTL_S}
        return _mfa_page(key)

    async def _mfa(self, request: Request) -> Response:
        form = await request.form()
        key, code = str(form.get("pending", "")), str(form.get("code", "")).strip()
        if not self.allow(request):
            return _mfa_page(key, notice(TOO_MANY), 429)
        entry = self._pending.get(key)
        if entry is None or entry["expires"] < time.monotonic():
            self._pending.pop(key, None)
            return page("Login expired", notice("This login has expired. Please start again."), 400)
        try:
            await anyio.to_thread.run_sync(garmin_resume, entry["garmin"], entry["state"], code)
        except Exception as e:
            return _mfa_page(key, notice(garmin_problem(e, "code")), 400)
        del self._pending[key]
        return await entry["on_success"](entry["garmin"])


def _mfa_page(key: str, error: str = "", status: int = 200) -> HTMLResponse:
    return page("Garmin verification", MFA_FORM.format(error=error, pending=html.escape(key)), status)
