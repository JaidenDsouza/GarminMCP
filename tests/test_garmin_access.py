import asyncio
import json
import threading
import time
from datetime import datetime, timezone

import pytest
from garminconnect.exceptions import (
    GarminConnectAuthenticationError,
    GarminConnectConnectionError,
    GarminConnectTooManyRequestsError,
)
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker

from conftest import build_test_server
from garmin_mcp.shared import garmin_client
from garmin_mcp.shared.crypto import new_key
from garmin_mcp.shared.db import GarminAccount, User, init_db, make_engine
from garmin_mcp.shared.garmin_client import GarminAccess, GarminNotConnected, GarminUnavailable
from garmin_mcp.shared.users import current_user_id

KEY = new_key()
TOKENS = {"di_token": "access-1", "di_refresh_token": "refresh-1", "di_client_id": "c"}


class FakeTokens:
    def __init__(self, tokens: dict):
        self.tokens = dict(tokens)

    def dumps(self) -> str:
        return json.dumps(self.tokens)


class FakeGarmin:
    """Stands in for garminconnect.Garmin; renew() mimics the library refreshing tokens."""

    def __init__(self, tokens: str):
        self.client = FakeTokens(json.loads(tokens))
        self.profile_id = 4242

    def renew(self, n: int) -> None:
        self.client.tokens.update(di_token=f"access-{n}", di_refresh_token=f"refresh-{n}")


@pytest.fixture
def factory(tmp_path) -> sessionmaker:
    # A file database: token saves use their own connection, as in the server.
    return init_db(make_engine(f"sqlite:///{tmp_path / 'test.db'}"))


@pytest.fixture
def users(factory):
    with factory() as orm:
        a, b = User(name="alice"), User(name="bob")
        orm.add_all([a, b])
        orm.commit()
        return a.id, b.id


def access(factory, key=KEY, client=FakeGarmin):
    return GarminAccess(factory, key, client_factory=client)


def connect(factory, user_id, tokens=TOKENS):
    access(factory).save_login(user_id, FakeGarmin(json.dumps(tokens)))


def account(factory, user_id) -> GarminAccount:
    with factory() as orm:
        return orm.query(GarminAccount).filter_by(user_id=user_id).one()


def stored_tokens(factory, user_id) -> dict:
    seen = {}

    def capture(tokens):
        seen.update(json.loads(tokens))
        return FakeGarmin(tokens)

    with access(factory, client=capture).for_user(user_id):
        pass
    return seen


def test_tokens_are_stored_encrypted(factory, users):
    alice, _ = users
    connect(factory, alice)
    with factory() as orm:
        raw = orm.execute(text("SELECT tokens_encrypted FROM garmin_accounts")).scalar()
    assert "refresh-1" not in raw and "access-1" not in raw
    assert account(factory, alice).garmin_profile_id == 4242
    assert stored_tokens(factory, alice) == TOKENS


def test_not_connected_says_how_to_fix(factory, users):
    alice, _ = users
    with pytest.raises(GarminNotConnected, match="garmin-mcp-login"):
        with access(factory).for_user(alice):
            pass


def test_missing_key_is_reported(factory, users):
    alice, _ = users
    connect(factory, alice)
    with pytest.raises(GarminNotConnected, match="GARMIN_MCP_TOKEN_KEY"):
        with access(factory, key=None).for_user(alice):
            pass


def test_wrong_key_keeps_the_tokens(factory, users):
    alice, _ = users
    connect(factory, alice)
    with pytest.raises(GarminNotConnected, match="decrypted"):
        with access(factory, key=new_key()).for_user(alice):
            pass
    assert account(factory, alice).tokens_encrypted is not None


def test_users_have_separate_logins(factory, users):
    alice, bob = users
    connect(factory, alice)
    with pytest.raises(GarminNotConnected):
        with access(factory).for_user(bob):
            pass


def test_renewed_tokens_are_saved(factory, users):
    alice, _ = users
    connect(factory, alice)
    with access(factory).for_user(alice) as garmin:
        garmin.renew(2)
    assert stored_tokens(factory, alice)["di_refresh_token"] == "refresh-2"


def test_unchanged_tokens_are_not_rewritten(factory, users):
    alice, _ = users
    connect(factory, alice)
    before = account(factory, alice).last_renewed_at
    with access(factory).for_user(alice):
        pass
    assert account(factory, alice).last_renewed_at == before


def test_renewed_tokens_are_saved_even_if_the_operation_fails(factory, users):
    alice, _ = users
    connect(factory, alice)
    with pytest.raises(RuntimeError, match="boom"):
        with access(factory).for_user(alice) as garmin:
            garmin.renew(2)
            raise RuntimeError("boom")
    assert stored_tokens(factory, alice)["di_refresh_token"] == "refresh-2"


@pytest.mark.parametrize("error", [
    GarminConnectAuthenticationError("Failed to retrieve social profile"),
    GarminConnectConnectionError("API Error 401"),  # how uploads report it
])
def test_rejected_login_needs_a_new_login(factory, users, error):
    alice, _ = users
    connect(factory, alice)
    with pytest.raises(GarminNotConnected, match="garmin-mcp-login"):
        with access(factory).for_user(alice):
            raise error
    acct = account(factory, alice)
    assert (acct.status, acct.tokens_encrypted) == ("needs_login", None)
    assert "401" in acct.last_error or "social profile" in acct.last_error
    with pytest.raises(GarminNotConnected, match="not connected"):
        with access(factory).for_user(alice):
            pass


def test_rejection_at_login_also_counts(factory, users):
    alice, _ = users
    connect(factory, alice)

    def dead(_tokens):
        raise GarminConnectAuthenticationError("Failed to retrieve social profile")

    with pytest.raises(GarminNotConnected):
        with access(factory, client=dead).for_user(alice):
            pass
    assert account(factory, alice).status == "needs_login"


def test_rate_limit_keeps_the_login(factory, users):
    alice, _ = users
    connect(factory, alice)
    with pytest.raises(GarminUnavailable, match="rate-limiting"):
        with access(factory).for_user(alice):
            raise GarminConnectTooManyRequestsError("429")
    acct = account(factory, alice)
    assert acct.status == "active" and acct.tokens_encrypted is not None


def test_same_user_waits_and_sees_renewed_tokens(factory, users):
    alice, _ = users
    connect(factory, alice)
    inside, release = threading.Event(), threading.Event()
    seen_by_second = {}

    def first():
        with access(factory).for_user(alice) as garmin:
            inside.set()
            release.wait(5)
            garmin.renew(2)

    def capture(tokens):
        seen_by_second.update(json.loads(tokens))
        return FakeGarmin(tokens)

    def second():
        with access(factory, client=capture).for_user(alice):
            pass

    t1 = threading.Thread(target=first)
    t1.start()
    inside.wait(5)
    t2 = threading.Thread(target=second)
    t2.start()
    time.sleep(0.2)
    assert not seen_by_second, "second call must wait for the first"
    release.set()
    t1.join(5)
    t2.join(5)
    assert seen_by_second["di_refresh_token"] == "refresh-2"


def test_different_users_do_not_wait_for_each_other(factory, users):
    alice, bob = users
    connect(factory, alice)
    connect(factory, bob)
    with access(factory).for_user(alice):
        done = threading.Event()

        def bob_call():
            with access(factory).for_user(bob):
                done.set()

        threading.Thread(target=bob_call).start()
        assert done.wait(2)


# --- Through the real tools -------------------------------------------------

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    monkeypatch.setenv("GARMIN_MCP_TOKEN_KEY", KEY)
    srv = build_test_server()
    db = init_db(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))
    connect(db, current_user_id(db))
    return srv, db


def call(srv, name, args):
    result = asyncio.run(srv.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


class SyncGarmin(FakeGarmin):
    """Renews tokens, stores one run, then fails mid-sync."""

    def get_activities(self, start, limit, activitytype=None):
        if limit == 100:  # the workoutId backfill, after the run was added
            raise RuntimeError("Garmin fell over")
        self.renew(2)
        return [{"activityId": 1, "startTimeGMT": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                 "startTimeLocal": "2026-12-20 07:00:00", "activityType": {"typeKey": "running"},
                 "distance": 5000, "duration": 1500}]

    def get_activity_splits(self, _id):
        return {"lapDTOs": []}

    def get_activity_details(self, _id, **_):
        return {}


def test_failed_sync_still_saves_renewed_tokens(server, monkeypatch):
    srv, db = server
    monkeypatch.setattr(garmin_client, "login_with_tokens", SyncGarmin)
    with pytest.raises(Exception):  # unexpected errors reach Claude without details
        asyncio.run(srv.call_tool("sync_activities", {}))
    assert stored_tokens(db, current_user_id(db))["di_refresh_token"] == "refresh-2"
    with db() as orm:
        assert orm.execute(text("SELECT COUNT(*) FROM sessions")).scalar() == 0  # sync rolled back


class Dead401(FakeGarmin):
    def upload_workout(self, _payload):
        raise GarminConnectConnectionError("API Error 401")


def test_push_with_dead_login_says_log_in_again(server, monkeypatch):
    srv, db = server
    monkeypatch.setattr(garmin_client, "login_with_tokens", Dead401)
    day = datetime.now().date().isoformat()
    created = call(srv, "create_workout", {"date": day, "type": "easy",
                                           "steps": [{"type": "run", "distance_km": "5"}]})
    with pytest.raises(Exception, match="garmin-mcp-login"):
        asyncio.run(srv.call_tool("push_workout", {"workout_id": str(created["created"]["workout_id"])}))
    assert account(db, current_user_id(db)).status == "needs_login"
