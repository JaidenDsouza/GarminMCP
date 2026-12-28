"""Log in and Sign up: the pages OAuth's /authorize sends the browser to.

An account is a Garmin account (matched by Garmin profile id). Sign up also needs
the invite code. After either, the Garmin tokens are saved encrypted, a one-time
code is issued and the browser goes back to the MCP client, which exchanges it
for our tokens.
"""

import html
from typing import Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..shared.config import Settings
from ..shared.garmin_client import GarminAccess
from .accounts import NoAccount, NoProfile, invite_code, invite_ok, record_login
from .forms import TOO_MANY, GarminForm, notice, page
from .provider import GarminOAuthProvider, LoginExpired

TITLE = "Connect your Garmin account"

FORM = """{tabs}
<p class="lead">This connects your Garmin account to your AI assistant. It can then look
at your runs, help plan your training and send workouts to your watch.</p>
{error}
<form method="post" action="/{mode}" data-busy="Signing in to Garmin…">
 <input type="hidden" name="request" value="{request}">
 <label for="email">Garmin email</label>
 <input id="email" name="email" type="email" autocomplete="username" required value="{email}"{autofocus}>
 <label for="password">Garmin password</label>
 <div class="field">
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="button" class="toggle" data-toggle="password">Show</button>
 </div>
 {invite_field}
 <button type="submit">{button}</button>
</form>
<p class="fine">Your password is sent to Garmin to sign you in and is never stored here.</p>"""

INVITE_FIELD = """<label for="invite">Invite code</label>
 <input id="invite" name="invite" autocomplete="off" required value="{invite}">"""

TABS = """<nav class="tabs">
 <a href="/login?request={rid}"{login_active}>Log in</a>
 <a href="/signup?request={rid}"{signup_active}>Sign up</a>
</nav>"""


def form_page(mode: str, request_id: str, email: str = "", invite: str = "", error: str = "",
              status: int = 200) -> Response:
    rid = html.escape(request_id)
    active = ' class="active" aria-current="page"'
    tabs = TABS.format(rid=rid, login_active=active if mode == "login" else "",
                       signup_active=active if mode == "signup" else "")
    invite_field = INVITE_FIELD.format(invite=html.escape(invite)) if mode == "signup" else ""
    body = FORM.format(tabs=tabs, error=error, mode=mode, request=rid, email=html.escape(email),
                       autofocus="" if email else " autofocus", invite_field=invite_field,
                       button="Sign up" if mode == "signup" else "Log in")
    return page(TITLE, body, status)


def expired() -> Response:
    return page("Login expired", notice("This login link has expired. Go back to your app and connect again."), 400)


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker,
             provider: GarminOAuthProvider, form: GarminForm, access: GarminAccess) -> None:

    def finisher(mode: str, request_id: str, email: str, invite: str):
        async def finish(garmin: Any) -> Response:
            try:
                user_id = await anyio.to_thread.run_sync(
                    record_login, session_factory, settings, access, garmin, mode == "signup")
                redirect = await anyio.to_thread.run_sync(provider.complete_login, request_id, user_id)
            except NoAccount:
                return form_page("login", request_id, email, error=notice(
                    "There's no account for this Garmin login yet.",
                    link=(f"/signup?request={request_id}", "Sign up with your invite code")), status=400)
            except NoProfile:
                return form_page(mode, request_id, email, invite,
                                 notice("Garmin didn't return your profile. Please try again."), 400)
            except LoginExpired:
                return expired()
            return RedirectResponse(redirect, status_code=302)

        return finish

    def show(mode: str):
        async def get(request: Request) -> Response:
            request_id = request.query_params.get("request", "")
            try:
                provider.login_request(request_id)
            except LoginExpired:
                return expired()
            return form_page(mode, request_id)

        return get

    async def submit(request: Request, mode: str) -> Response:
        data = await request.form()
        request_id = str(data.get("request", ""))
        email, password = str(data.get("email", "")).strip(), str(data.get("password", ""))
        invite = str(data.get("invite", "")).strip()
        try:
            provider.login_request(request_id)
        except LoginExpired:
            return expired()
        if not form.allow(request):
            return form_page(mode, request_id, email, invite, notice(TOO_MANY), 429)
        if mode == "signup":
            # Checked before Garmin, so a wrong code costs no Garmin login.
            if not invite_code(session_factory):
                return form_page(mode, request_id, email, "", notice("Sign-ups are closed right now."), 403)
            if not invite_ok(session_factory, invite):
                return form_page(mode, request_id, email, "", notice("That invite code isn't right."), 400)
        return await form.submit(
            request, email, password, finisher(mode, request_id, email, invite),
            lambda error, status: form_page(mode, request_id, email, invite, error, status), counted=True)

    async def login_submit(request: Request) -> Response:
        return await submit(request, "login")

    async def signup_submit(request: Request) -> Response:
        return await submit(request, "signup")

    for mode, post in (("login", login_submit), ("signup", signup_submit)):
        server.custom_route(f"/{mode}", methods=["GET"], include_in_schema=False)(show(mode))
        server.custom_route(f"/{mode}", methods=["POST"], include_in_schema=False)(post)
