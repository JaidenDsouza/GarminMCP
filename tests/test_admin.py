"""The admin page over real HTTP, with a fake Garmin (fixtures from test_auth_flow)."""

import re
from datetime import date, datetime, timezone

import httpx
from sqlalchemy import select, text, update

from garmin_mcp.auth.accounts import invite_code, user_tables
from garmin_mcp.shared.db import AdminSession, AthleteNote, Plan, Session, User
from test_auth_flow import INVITE, connect, site  # noqa: F401  (site is a fixture)


def admin_client(base) -> httpx.Client:
    http = httpx.Client(base_url=base)
    r = http.post("/admin/login", data={"email": "me@example.com", "password": "pw-me"})
    assert r.status_code == 303, r.text
    return http


def csrf(http) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', http.get("/admin").text).group(1)


def add_friend(base, db) -> int:
    _, tokens = connect(base, "sam@example.com", "pw-sam", INVITE)
    with db() as orm:
        sam = orm.scalar(select(User).where(User.name == "Sam"))
        t = datetime(2026, 12, 20, 7, 0)
        orm.add_all([
            Session(user_id=sam.id, garmin_activity_id=99, name="Sam's run", activity_type="running",
                    start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                    distance_m=5000, duration_s=1500, laps=[], metrics={}),
            AthleteNote(user_id=sam.id, type="goal", text="sub-25 5k"),
            Plan(user_id=sam.id, type="weekly", start_date=date(2026, 12, 21), summary="easy week"),
        ])
        orm.commit()
        return sam.id, tokens["access_token"]


def test_without_a_session_shows_the_login_form(site):
    base, _ = site
    r = httpx.get(f"{base}/admin")
    assert r.status_code == 200 and 'action="/admin/login"' in r.text and "People" not in r.text


def test_only_the_admin_garmin_account_gets_in(site):
    base, db = site
    add_friend(base, db)
    with httpx.Client(base_url=base) as http:
        r = http.post("/admin/login", data={"email": "sam@example.com", "password": "pw-sam"})
        assert r.status_code == 403 and "isn&#x27;t the admin" in r.text
        assert "garmin_admin" not in r.headers.get("set-cookie", "")
        assert "People" not in http.get("/admin").text


def test_admin_login_sets_a_strict_cookie_and_shows_people_and_invite(site):
    base, db = site
    add_friend(base, db)
    http = httpx.Client(base_url=base)
    r = http.post("/admin/login", data={"email": "me@example.com", "password": "pw-me"})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/admin" in cookie
    page = http.get("/admin").text
    assert "local" in page and "Sam" in page and INVITE in page
    with db() as orm:  # the session token is stored only as a hash
        row = orm.scalar(select(AdminSession))
        assert http.cookies["garmin_admin"] not in (row.token_hash, row.csrf_token)


def test_forged_or_expired_session_is_sent_to_login(site):
    base, db = site
    http = admin_client(base)
    with httpx.Client(base_url=base, cookies={"garmin_admin": "made-up"}) as forged:
        assert "People" not in forged.get("/admin").text
    with db() as orm:
        orm.execute(update(AdminSession).values(expires_at=0))
        orm.commit()
    assert "People" not in http.get("/admin").text


def test_changing_the_invite_needs_the_csrf_token(site):
    base, db = site
    http = admin_client(base)
    r = http.post("/admin/invite", data={"code": "attacker-code"})
    assert r.status_code == 403 and invite_code(db) == INVITE
    assert http.post("/admin/invite", data={"code": "abc", "csrf": csrf(http)}).status_code == 400  # too short
    r = http.post("/admin/invite", data={"code": "spring-2027", "csrf": csrf(http)})
    assert r.status_code == 200 and invite_code(db) == "spring-2027"


def test_remove_asks_first_then_deletes_everything_and_logs_them_out(site):
    base, db = site
    sam_id, sam_token = add_friend(base, db)
    http = admin_client(base)

    confirm = http.get("/admin/remove", params={"user": sam_id})
    assert "Remove <strong>Sam</strong>" in confirm.text
    with db() as orm:
        assert orm.get(User, sam_id) is not None  # nothing deleted by just asking

    assert http.post("/admin/remove", data={"user": sam_id}).status_code == 403  # no CSRF token
    r = http.post("/admin/remove", data={"user": sam_id, "csrf": csrf(http)})
    assert r.status_code == 200 and "Removed Sam" in r.text

    with db() as orm:
        assert orm.get(User, sam_id) is None
        for table in user_tables():
            assert orm.execute(select(table).where(table.c.user_id == sam_id)).first() is None, table.name
        assert orm.execute(text("SELECT COUNT(*) FROM sessions")).scalar() == 1  # the admin's run stays
    r = httpx.post(f"{base}/mcp", headers={"Authorization": f"Bearer {sam_token}"},
                   json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert r.status_code == 401


def test_admin_cannot_remove_themselves(site):
    base, db = site
    http = admin_client(base)
    assert http.get("/admin/remove", params={"user": 1}).status_code == 400
    assert http.post("/admin/remove", data={"user": 1, "csrf": csrf(http)}).status_code == 400
    with db() as orm:
        assert orm.get(User, 1) is not None


def test_logout_ends_the_session(site):
    base, db = site
    http = admin_client(base)
    http.post("/admin/logout", data={"csrf": csrf(http)})
    assert "People" not in http.get("/admin").text
    with db() as orm:
        assert orm.scalar(select(AdminSession)) is None


def test_admin_login_is_rate_limited(site):
    base, _ = site
    with httpx.Client(base_url=base) as http:
        statuses = [http.post("/admin/login", data={"email": "me@example.com", "password": "nope"}).status_code
                    for _ in range(11)]
    assert statuses[:10] == [400] * 10 and statuses[10] == 429


def test_names_from_garmin_are_shown_as_text_not_html(site):
    base, db = site
    with db() as orm:
        orm.add(User(name="<script>alert(1)</script>"))
        orm.commit()
    page = admin_client(base).get("/admin").text
    assert "<script>alert" not in page and "&lt;script&gt;alert(1)&lt;/script&gt;" in page
