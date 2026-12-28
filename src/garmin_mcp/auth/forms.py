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


CSS = """
:root { --bg: #f4f6f8; --card: #fff; --text: #17202a; --muted: #5d6b78; --line: #dde3e8;
  --accent: #0f766e; --accent-dark: #0b5e58; --error-bg: #fdeceb; --error: #9b2c22;
  --ok-bg: #e6f4ef; --ok: #1e6b4f; --radius: 12px; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #0f1418; --card: #182027; --text: #e7edf2; --muted: #9aa8b4; --line: #2a353f;
    --accent: #2bb3a3; --accent-dark: #43c7b7; --error-bg: #3a1d1a; --error: #f3a59c;
    --ok-bg: #16322a; --ok: #8fd8bd; } }
* { box-sizing: border-box; }
body { margin: 0; min-height: 100vh; display: flex; flex-direction: column; align-items: center;
  justify-content: center; padding: 2rem 1rem; background: var(--bg); color: var(--text);
  font: 16px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { width: 100%; max-width: 25rem; background: var(--card); border: 1px solid var(--line);
  border-radius: var(--radius); padding: 2rem; box-shadow: 0 8px 30px rgba(0,0,0,.06); }
main.wide { max-width: 48rem; }
.brand { display: flex; align-items: center; gap: .5rem; font-weight: 700; letter-spacing: .01em;
  color: var(--accent); margin-bottom: 1.25rem; }
h1 { font-size: 1.35rem; margin: 0 0 .5rem; }
h2 { font-size: 1.05rem; margin: 2rem 0 .5rem; }
p { margin: .5rem 0; }
.lead { color: var(--muted); margin-bottom: 1.25rem; }
.tabs { display: flex; gap: .25rem; background: var(--bg); padding: .25rem; border-radius: 10px;
  margin-bottom: 1.25rem; }
.tabs a { flex: 1; text-align: center; padding: .45rem; border-radius: 8px; color: var(--muted);
  text-decoration: none; font-weight: 600; font-size: .95rem; }
.tabs a.active { background: var(--card); color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,.08); }
label { display: block; margin-top: 1rem; font-weight: 600; font-size: .92rem; }
input { width: 100%; margin-top: .35rem; padding: .65rem .75rem; font: inherit; color: var(--text);
  background: var(--card); border: 1px solid var(--line); border-radius: 8px; }
input:focus { outline: 2px solid var(--accent); outline-offset: 1px; border-color: transparent; }
.field { position: relative; }
.field input { padding-right: 4.2rem; }
.toggle { position: absolute; right: .4rem; top: 50%; transform: translateY(-50%); margin: .175rem 0 0;
  width: auto; padding: .3rem .55rem; font-size: .8rem; background: none; color: var(--muted);
  border: 0; cursor: pointer; }
button { width: 100%; margin-top: 1.5rem; padding: .75rem; font: inherit; font-weight: 600;
  color: #fff; background: var(--accent); border: 0; border-radius: 8px; cursor: pointer; }
button:hover { background: var(--accent-dark); }
button:disabled { opacity: .7; cursor: progress; }
button.busy::before { content: ""; display: inline-block; width: .9em; height: .9em; margin-right: .5em;
  vertical-align: -.1em; border: 2px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: spin .7s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
.secondary { background: none; color: var(--text); border: 1px solid var(--line); }
.secondary:hover { background: var(--bg); }
.danger { background: #b3261e; }
.danger:hover { background: #8f1d17; }
.notice { padding: .7rem .85rem; border-radius: 8px; margin: 0 0 1rem; font-size: .95rem; }
.error { background: var(--error-bg); color: var(--error); }
.ok { background: var(--ok-bg); color: var(--ok); }
.notice a, .tabs a, a { color: inherit; }
.fine { color: var(--muted); font-size: .82rem; margin-top: 1.25rem; }
.hint { color: var(--muted); font-size: .85rem; font-weight: 400; }
table { border-collapse: collapse; width: 100%; font-size: .93rem; }
th, td { text-align: left; padding: .55rem .4rem; border-bottom: 1px solid var(--line); }
th { color: var(--muted); font-weight: 600; font-size: .82rem; text-transform: uppercase; letter-spacing: .03em; }
td button, .inline button { margin: 0; width: auto; padding: .3rem .75rem; font-size: .85rem; }
code { font-size: 1rem; background: var(--bg); padding: .15rem .45rem; border-radius: 6px; }
footer { margin-top: 1.25rem; color: var(--muted); font-size: .8rem; text-align: center; max-width: 25rem; }
"""

JS = """
document.querySelectorAll("[data-toggle]").forEach(function (b) {
  b.addEventListener("click", function () {
    var input = document.getElementById(b.dataset.toggle);
    var show = input.type === "password";
    input.type = show ? "text" : "password";
    b.textContent = show ? "Hide" : "Show";
  });
});
document.querySelectorAll("form[data-busy]").forEach(function (f) {
  f.addEventListener("submit", function () {
    var b = f.querySelector("button[type=submit]");
    b.disabled = true;
    b.classList.add("busy");
    b.textContent = f.dataset.busy;
  });
});
"""

LOGO = ('<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" '
        'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<polyline points="2 12 6 12 9 4 15 20 18 12 22 12"/></svg>')

PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__ · GarminMCP</title>
<style>__CSS__</style></head><body>
<main class="__WIDTH__"><div class="brand">__LOGO__ GarminMCP</div>
<h1>__TITLE__</h1>
__BODY__
</main>
<footer>GarminMCP is an independent project and isn't made by or affiliated with Garmin.</footer>
<script>__JS__</script>
</body></html>"""

MFA_FORM = """{error}
<p class="lead">Garmin sent you a verification code. Enter it to finish signing in.</p>
<form method="post" action="/login/mfa" data-busy="Checking…">
 <input type="hidden" name="pending" value="{pending}">
 <label for="code">Verification code</label>
 <input id="code" name="code" inputmode="numeric" autocomplete="one-time-code" required autofocus>
 <button type="submit">Continue</button>
</form>"""

SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Only our own inline style and script; no other sources, no framing.
    "Content-Security-Policy": ("default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                "base-uri 'none'; frame-ancestors 'none'"),
}


def page(title: str, body: str, status: int = 200, wide: bool = False) -> HTMLResponse:
    text = (PAGE.replace("__CSS__", CSS).replace("__JS__", JS).replace("__LOGO__", LOGO)
            .replace("__WIDTH__", "wide" if wide else "").replace("__TITLE__", html.escape(title))
            .replace("__BODY__", body))
    return HTMLResponse(text, status_code=status, headers=SECURITY_HEADERS)


def notice(message: str, kind: str = "error", link: tuple[str, str] | None = None) -> str:
    """A message box. `link` is (href, text) and is added after the escaped message."""
    if not message:
        return ""
    extra = f' <a href="{html.escape(link[0])}">{html.escape(link[1])}</a>' if link else ""
    return f'<p class="notice {kind}">{html.escape(message)}{extra}</p>'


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
