"""The whole OAuth flow over real HTTP, as Claude would do it, with a fake Garmin."""

import asyncio
import base64
import hashlib
import json
import secrets
import threading
import time
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import inspect, text

from garmin_mcp.auth import forms as login_module
from conftest import build_test_server
from garmin_mcp.shared.config import load_settings
from garmin_mcp.shared.crypto import new_key
from garmin_mcp.shared.db import GarminAccount, Session, User, init_db, make_engine

INVITE = "run-club-2027"
CALLBACK = "http://localhost:33418/callback"
ADMIN_PROFILE = 1001


class FakeTokens:
    def dumps(self):
        return json.dumps({"di_token": "a", "di_refresh_token": "r"})


class FakeGarmin:
    def __init__(self, profile_id, name, tz="America/Chicago"):
        self.profile_id, self.full_name, self._tz = profile_id, name, tz
        self.client = FakeTokens()

    def get_user_timezone(self):
        return self._tz


ACCOUNTS = {  # email -> (password, profile id, name)
    "me@example.com": ("pw-me", ADMIN_PROFILE, "Me"),
    "sam@example.com": ("pw-sam", 2002, "Sam"),
    "mfa@example.com": ("pw-mfa", 3003, "Mfa"),
}


def fake_garmin_login(email, password):
    from garminconnect.exceptions import GarminConnectAuthenticationError

    known = ACCOUNTS.get(email)
    if known is None or known[0] != password:
        raise GarminConnectAuthenticationError("401")
    if email == "mfa@example.com":
        return FakeGarmin(3003, "Mfa"), {"state": 1}
    return FakeGarmin(known[1], known[2]), None


def _free_port():
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def site(tmp_path, monkeypatch):
    port = _free_port()
    base = f"http://127.0.0.1:{port}"
    for k, v in {"GARMIN_MCP_HOME": str(tmp_path), "GARMIN_MCP_TRANSPORT": "http",
                 "GARMIN_MCP_PUBLIC_URL": base, "GARMIN_MCP_INVITE_CODE": INVITE,
                 "GARMIN_MCP_ADMIN_PROFILE_ID": str(ADMIN_PROFILE), "GARMIN_MCP_TOKEN_KEY": new_key()}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(login_module, "garmin_login", fake_garmin_login)
    server = build_test_server(load_settings())
    db = init_db(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))

    # The existing local user (all the data so far) already has the admin's Garmin account.
    with db() as orm:
        local = User(name="local")
        orm.add(local)
        orm.flush()
        orm.add(GarminAccount(user_id=local.id, garmin_profile_id=ADMIN_PROFILE, status="active"))
        t = datetime(2026, 12, 20, 7, 0)
        orm.add(Session(user_id=local.id, garmin_activity_id=1, name="My long run", activity_type="running",
                        start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                        distance_m=16000, duration_s=5000, laps=[], metrics={}))
        orm.commit()

    web = uvicorn.Server(uvicorn.Config(server.streamable_http_app(host="127.0.0.1"),
                                        host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not web.started:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    yield base, db
    web.should_exit = True
    thread.join(5)


def register(http):
    r = http.post("/register", json={"redirect_uris": [CALLBACK], "token_endpoint_auth_method": "none",
                                     "grant_types": ["authorization_code", "refresh_token"],
                                     "response_types": ["code"], "client_name": "test"})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def start_login(http, base, client_id):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    r = http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": CALLBACK, "state": "s1",
        "code_challenge": challenge, "code_challenge_method": "S256", "scope": "garmin",
        "resource": f"{base}/mcp"})
    assert r.status_code == 302, r.text
    login_url = r.headers["location"]
    assert login_url.startswith(f"{base}/login?request=")
    return parse_qs(urlparse(login_url).query)["request"][0], verifier


def submit(http, request_id, email, password, invite=None):
    """Log in, or sign up when an invite is given."""
    if invite is None:
        return http.post("/login", data={"request": request_id, "email": email, "password": password})
    return http.post("/signup", data={"request": request_id, "email": email, "password": password, "invite": invite})


def get_tokens(http, base, client_id, code, verifier):
    r = http.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                  "client_id": client_id, "code_verifier": verifier, "resource": f"{base}/mcp"})
    assert r.status_code == 200, r.text
    return r.json()


def connect(base, email, password, invite=None):
    """Register, log in through the page, return the token response."""
    with httpx.Client(base_url=base) as http:
        client_id = register(http)
        request_id, verifier = start_login(http, base, client_id)
        r = submit(http, request_id, email, password, invite)
        assert r.status_code == 302, r.text
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        return client_id, get_tokens(http, base, client_id, code, verifier)


def list_runs(base, access_token):
    async def go():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {access_token}"})
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
            r = await client.call_tool("list_sessions", {"start_date": "2026-12-01", "end_date": "2026-12-31"})
            return r.structured_content or json.loads(r.content[0].text)

    return asyncio.run(go())


def test_mcp_without_a_token_is_refused_with_discovery_info(site):
    base, _ = site
    r = httpx.post(f"{base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401
    assert "resource_metadata" in r.headers.get("www-authenticate", "")
    meta = httpx.get(f"{base}/.well-known/oauth-authorization-server").json()
    assert meta["authorization_endpoint"] == f"{base}/authorize"


def test_admin_login_finds_the_existing_data_without_an_invite(site, monkeypatch):
    base, db = site
    # Sync would contact Garmin; pretend data is fresh so list_sessions reads only the DB.
    with db() as orm:
        orm.execute(text("INSERT INTO sync_state (user_id, data_type, last_synced_at) "
                         "VALUES (1, 'activities', '2026-12-21 00:00:00')"))
        orm.commit()
    _, tokens = connect(base, "me@example.com", "pw-me")
    runs = list_runs(base, tokens["access_token"])
    assert [s["name"] for s in runs["sessions"]] == ["My long run"]
    with db() as orm:
        me = orm.get(User, 1)
        assert me.is_admin and me.time_zone == "America/Chicago"
        assert orm.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1


def test_new_friend_needs_the_invite_and_gets_their_own_empty_data(site):
    base, db = site
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        r = submit(http, request_id, "sam@example.com", "pw-sam")  # log in, not signed up yet
        assert r.status_code == 400 and "no account for this Garmin login" in r.text
        assert f"/signup?request={request_id}" in r.text
        r = submit(http, request_id, "sam@example.com", "pw-sam", "wrong")
        assert r.status_code == 400 and "isn&#x27;t right" in r.text

    _, tokens = connect(base, "sam@example.com", "pw-sam", INVITE)
    with db() as orm:
        orm.execute(text("INSERT INTO sync_state (user_id, data_type, last_synced_at) "
                         "VALUES (2, 'activities', '2026-12-21 00:00:00')"))
        orm.commit()
        sam = orm.get(User, 2)
        assert sam.name == "Sam" and not sam.is_admin
    assert list_runs(base, tokens["access_token"])["sessions"] == []  # not the admin's run


def test_wrong_garmin_password_keeps_the_email_but_not_the_password(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        r = submit(http, request_id, "me@example.com", "nope")
    assert r.status_code == 400 and "didn&#x27;t accept" in r.text
    assert 'value="me@example.com"' in r.text and "nope" not in r.text


def test_code_works_once_and_needs_the_pkce_verifier(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        client_id = register(http)
        request_id, verifier = start_login(http, base, client_id)
        code = parse_qs(urlparse(submit(http, request_id, "me@example.com", "pw-me").headers["location"]).query)["code"][0]
        bad = http.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                        "client_id": client_id, "code_verifier": "wrong" * 10,
                                        "resource": f"{base}/mcp"})
        assert bad.status_code == 400
        get_tokens(http, base, client_id, code, verifier)
        again = http.post("/token", data={"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK,
                                          "client_id": client_id, "code_verifier": verifier,
                                          "resource": f"{base}/mcp"})
        assert again.status_code == 400


def test_refresh_rotates_over_http(site):
    base, _ = site
    client_id, tokens = connect(base, "me@example.com", "pw-me")
    with httpx.Client(base_url=base) as http:
        r = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                      "client_id": client_id})
        assert r.status_code == 200 and r.json()["refresh_token"] != tokens["refresh_token"]
        reuse = http.post("/token", data={"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                          "client_id": client_id})
        assert reuse.status_code == 400


def test_login_page_is_rate_limited(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        statuses = [submit(http, request_id, "me@example.com", "nope").status_code for _ in range(11)]
    assert statuses[:10] == [400] * 10 and statuses[10] == 429


def test_expired_or_unknown_login_link(site):
    base, _ = site
    r = httpx.get(f"{base}/login", params={"request": "made-up"})
    assert r.status_code == 400 and "expired" in r.text


def test_password_is_not_stored_anywhere(site):
    base, db = site
    connect(base, "sam@example.com", "pw-sam", INVITE)
    with db() as orm:
        tables = inspect(orm.get_bind()).get_table_names()
        dump = " ".join(str(v) for t in tables for row in orm.execute(text(f"SELECT * FROM {t}")) for v in row)
    assert "pw-sam" not in dump


def test_mfa_needs_a_second_step(site, monkeypatch):
    base, db = site
    codes = []
    monkeypatch.setattr(login_module, "garmin_resume", lambda garmin, state, code: codes.append(code))
    with httpx.Client(base_url=base) as http:
        client_id = register(http)
        request_id, verifier = start_login(http, base, client_id)
        r = submit(http, request_id, "mfa@example.com", "pw-mfa", INVITE)
        assert r.status_code == 200 and "verification code" in r.text
        pending = r.text.split('name="pending" value="')[1].split('"')[0]
        r = http.post("/login/mfa", data={"pending": pending, "code": "123456"})
        assert r.status_code == 302 and codes == ["123456"]
        code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
        get_tokens(http, base, client_id, code, verifier)
        again = http.post("/login/mfa", data={"pending": pending, "code": "123456"})
        assert again.status_code == 400  # a pending MFA login works once


def test_real_library_login_without_mfa_loads_the_profile(monkeypatch):
    """The library skips loading the profile when return_on_mfa is set; we must load it."""
    from garminconnect import Garmin

    def fake_client_login(self, username, password, **kw):
        return None, None

    def fake_load(self):
        self.profile_id, self.full_name = 4242, "Real"

    monkeypatch.setattr(type(Garmin().client), "login", fake_client_login)
    monkeypatch.setattr(Garmin, "_load_profile_and_settings", fake_load)
    garmin, mfa_state = login_module.garmin_login("a@example.com", "pw")
    assert mfa_state is None and garmin.profile_id == 4242


def test_login_and_signup_pages_differ(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        login_page = http.get("/login", params={"request": request_id}).text
        signup_page = http.get("/signup", params={"request": request_id}).text
    assert 'name="invite"' not in login_page and f"/signup?request={request_id}" in login_page
    assert 'name="invite"' in signup_page and f"/login?request={request_id}" in signup_page


def test_signing_up_with_an_existing_account_just_logs_in(site):
    base, db = site
    connect(base, "me@example.com", "pw-me", INVITE)
    with db() as orm:
        assert orm.execute(text("SELECT COUNT(*) FROM users")).scalar() == 1


def test_wrong_invite_never_reaches_garmin(site, monkeypatch):
    base, _ = site
    calls = []
    monkeypatch.setattr(login_module, "garmin_login", lambda *a: calls.append(a))
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        r = submit(http, request_id, "sam@example.com", "pw-sam", "wrong")
    assert r.status_code == 400 and calls == []


def test_invite_code_lives_in_the_database(site):
    from garmin_mcp.auth.accounts import seed_invite_code, set_invite_code

    base, db = site
    set_invite_code(db, "new-code-123")
    seed_invite_code(db, "from-env")  # an env value never overrides the stored one
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        assert submit(http, request_id, "sam@example.com", "pw-sam", INVITE).status_code == 400
    connect(base, "sam@example.com", "pw-sam", "new-code-123")


def test_empty_invite_closes_signups(site):
    from garmin_mcp.auth.accounts import set_invite_code

    base, db = site
    set_invite_code(db, "")
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        r = submit(http, request_id, "sam@example.com", "pw-sam", "")
    assert r.status_code == 403 and "closed" in r.text


def test_pages_name_no_particular_assistant_and_lock_down_the_browser(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        request_id, _ = start_login(http, base, register(http))
        for path in ("/login", "/signup"):
            r = http.get(path, params={"request": request_id})
            assert "Claude" not in r.text and "independent project" in r.text
            csp = r.headers["content-security-policy"]
            assert "default-src 'none'" in csp and "frame-ancestors 'none'" in csp
            assert r.headers["x-frame-options"] == "DENY"


def call_tool(base, access_token, name, arguments):
    async def go():
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {access_token}"})
        async with Client(streamable_http_client(f"{base}/mcp", http_client=http)) as client:
            return await client.call_tool(name, arguments)

    return asyncio.run(go())


def test_hosted_server_logs_tool_names_but_not_what_people_wrote(site, caplog):
    base, _ = site
    _, tokens = connect(base, "me@example.com", "pw-me")
    with caplog.at_level("INFO", logger="garmin_mcp.calls"):
        call_tool(base, tokens["access_token"], "save_note", {"type": "injury", "text": "sore left calf"})
    assert "tools/call save_note" in caplog.text
    assert "sore left calf" not in caplog.text
