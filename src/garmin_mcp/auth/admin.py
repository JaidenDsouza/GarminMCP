"""The admin page at /admin: who has signed up, the invite code, removing someone.

Log in with the admin's Garmin account (GARMIN_MCP_ADMIN_PROFILE_ID) once; a
session cookie then lasts 12 hours. The cookie holds a random token and we store
only its hash. Every form carries a CSRF token tied to the session, so another
site can't make the browser press a button here.
"""

import hashlib
import hmac
import html
import secrets
import time
from typing import Any

import anyio.to_thread
from mcp.server.mcpserver import MCPServer
from sqlalchemy import delete, func, select
from sqlalchemy.orm import sessionmaker
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from ..shared.config import Settings
from ..shared.db import AdminSession, AuthToken, GarminAccount, User
from ..shared.garmin_client import GarminAccess
from .accounts import NoProfile, delete_user, invite_code, record_login, set_invite_code
from .forms import GarminForm, notice, page

COOKIE = "garmin_admin"
SESSION_TTL_S = 12 * 60 * 60
MIN_INVITE_LEN = 6

LOGIN_FORM = """{error}
<p class="lead">Sign in with the admin's Garmin account.</p>
<form method="post" action="/admin/login" data-busy="Signing in to Garmin…">
 <label for="email">Garmin email</label>
 <input id="email" name="email" type="email" autocomplete="username" required value="{email}">
 <label for="password">Garmin password</label>
 <div class="field">
  <input id="password" name="password" type="password" autocomplete="current-password" required>
  <button type="button" class="toggle" data-toggle="password">Show</button>
 </div>
 <button type="submit">Log in</button>
</form>"""

CONFIRM = """<p>Remove <strong>{name}</strong> and all their data: runs, plans, workouts,
notes and their Garmin login? They are signed out of every connected app straight away.
This can't be undone.</p>
<form method="post" action="/admin/remove">
 <input type="hidden" name="csrf" value="{csrf}"><input type="hidden" name="user" value="{user_id}">
 <button type="submit" class="danger">Remove {name}</button>
</form>
<form method="get" action="/admin"><button type="submit" class="secondary">Cancel</button></form>"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _csrf_field(csrf: str) -> str:
    return f'<input type="hidden" name="csrf" value="{html.escape(csrf)}">'


def _when(value: Any) -> str:
    return value.strftime("%Y-%m-%d %H:%M") if value else "never"


def register(server: MCPServer, settings: Settings, session_factory: sessionmaker,
             form: GarminForm, access: GarminAccess) -> None:
    secure = bool(settings.public_url and settings.public_url.startswith("https://"))

    def login_page(error: str = "", email: str = "", status: int = 200) -> Response:
        return page("Admin", LOGIN_FORM.format(error=error, email=html.escape(email)), status)

    def current(request: Request) -> AdminSession | None:
        token = request.cookies.get(COOKIE)
        if not token:
            return None
        with session_factory() as orm:
            row = orm.get(AdminSession, _hash(token))
            if row is None or row.expires_at < time.time():
                return None
            user = orm.get(User, row.user_id)
            return row if user is not None and user.is_admin else None

    async def checked(request: Request) -> tuple[AdminSession | None, Any]:
        """The session, if the request has one and the form's CSRF token matches it."""
        data = await request.form()
        session = current(request)
        if session is None or not hmac.compare_digest(str(data.get("csrf", "")), session.csrf_token):
            return None, data
        return session, data

    def dashboard(session: AdminSession, message: str = "", status: int = 200) -> Response:
        with session_factory() as orm:
            last_used = dict(orm.execute(select(AuthToken.user_id, func.max(AuthToken.created_at))
                                         .group_by(AuthToken.user_id)).all())
            garmin = dict(orm.execute(select(GarminAccount.user_id, GarminAccount.status)).all())
            users = orm.scalars(select(User).order_by(User.id)).all()
        code = invite_code(session_factory)
        csrf = _csrf_field(session.csrf_token)
        rows = []
        for u in users:
            name = html.escape(u.name) + (" <span class='hint'>(admin)</span>" if u.is_admin else "")
            action = "" if u.id == session.user_id else (
                f'<form method="get" action="/admin/remove" class="inline">'
                f'<input type="hidden" name="user" value="{u.id}"><button class="secondary">Remove</button></form>')
            rows.append(f"<tr><td>{name}</td><td>{_when(u.created_at)[:10]}</td>"
                        f"<td>{html.escape(garmin.get(u.id, 'not connected'))}</td>"
                        f"<td>{_when(last_used.get(u.id))}</td><td>{action}</td></tr>")
        current_code = f"<code>{html.escape(code)}</code>" if code else "<em>none: sign-ups are closed</em>"
        body = f"""{message}
<h2>Invite code</h2>
<p>Current: {current_code}</p>
<form method="post" action="/admin/invite">{csrf}
 <label for="code">New code <span class="hint">at least {MIN_INVITE_LEN} characters, or empty to close sign-ups</span></label>
 <input id="code" name="code" autocomplete="off">
 <button type="submit">Save invite code</button>
</form>
<h2>People</h2>
<table><tr><th>Name</th><th>Joined</th><th>Garmin</th><th>Last connected</th><th></th></tr>
{''.join(rows)}</table>
<form method="post" action="/admin/logout">{csrf}<button type="submit" class="secondary">Log out</button></form>"""
        return page("Admin", body, status, wide=True)

    @server.custom_route("/admin", methods=["GET"], include_in_schema=False)
    async def admin_home(request: Request) -> Response:
        session = current(request)
        return dashboard(session) if session else login_page()

    @server.custom_route("/admin/login", methods=["POST"], include_in_schema=False)
    async def admin_login(request: Request) -> Response:
        data = await request.form()
        email, password = str(data.get("email", "")).strip(), str(data.get("password", ""))

        async def start_session(garmin: Any) -> Response:
            if settings.admin_profile_id is None or getattr(garmin, "profile_id", None) != settings.admin_profile_id:
                return login_page(notice("This Garmin account isn't the admin."), email, 403)
            try:
                user_id = await anyio.to_thread.run_sync(
                    record_login, session_factory, settings, access, garmin, True)
            except NoProfile:
                return login_page(notice("Garmin didn't return your profile. Please try again."), email, 400)
            token = secrets.token_urlsafe(32)
            with session_factory() as orm:
                orm.execute(delete(AdminSession).where(AdminSession.expires_at < time.time()))
                orm.add(AdminSession(token_hash=_hash(token), user_id=user_id,
                                     csrf_token=secrets.token_urlsafe(32), expires_at=time.time() + SESSION_TTL_S))
                orm.commit()
            response = RedirectResponse("/admin", status_code=303)
            response.set_cookie(COOKIE, token, max_age=SESSION_TTL_S, path="/admin",
                                httponly=True, secure=secure, samesite="strict")
            return response

        return await form.submit(request, email, password, start_session,
                                 lambda error, status: login_page(error, email, status))

    @server.custom_route("/admin/logout", methods=["POST"], include_in_schema=False)
    async def admin_logout(request: Request) -> Response:
        session, _ = await checked(request)
        if session is not None:
            with session_factory() as orm:
                orm.execute(delete(AdminSession).where(AdminSession.token_hash == session.token_hash))
                orm.commit()
        response = RedirectResponse("/admin", status_code=303)
        response.delete_cookie(COOKIE, path="/admin")
        return response

    @server.custom_route("/admin/invite", methods=["POST"], include_in_schema=False)
    async def admin_invite(request: Request) -> Response:
        session, data = await checked(request)
        if session is None:
            return login_page(notice("Please log in again."), status=403)
        code = str(data.get("code", "")).strip()
        if code and len(code) < MIN_INVITE_LEN:
            return dashboard(session, notice(f"The invite code needs at least {MIN_INVITE_LEN} characters."), 400)
        set_invite_code(session_factory, code)
        return dashboard(session, notice("Invite code saved." if code else "Sign-ups are closed.", "ok"))

    def target(session: AdminSession, raw: Any) -> User | None:
        """The user to remove: must exist and not be the admin doing the removing."""
        try:
            user_id = int(str(raw))
        except ValueError:
            return None
        with session_factory() as orm:
            user = orm.get(User, user_id)
        return user if user is not None and user.id != session.user_id else None

    @server.custom_route("/admin/remove", methods=["GET"], include_in_schema=False)
    async def admin_remove_confirm(request: Request) -> Response:
        session = current(request)
        if session is None:
            return login_page()
        user = target(session, request.query_params.get("user", ""))
        if user is None:
            return dashboard(session, notice("That person can't be removed."), 400)
        body = CONFIRM.format(name=html.escape(user.name), csrf=html.escape(session.csrf_token), user_id=user.id)
        return page("Remove someone?", body)

    @server.custom_route("/admin/remove", methods=["POST"], include_in_schema=False)
    async def admin_remove(request: Request) -> Response:
        session, data = await checked(request)
        if session is None:
            return login_page(notice("Please log in again."), status=403)
        user = target(session, data.get("user", ""))
        if user is None:
            return dashboard(session, notice("That person can't be removed."), 400)
        await anyio.to_thread.run_sync(delete_user, session_factory, user.id)
        return dashboard(session, notice(f"Removed {user.name} and all their data.", "ok"))
