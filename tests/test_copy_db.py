from datetime import date, datetime, timezone

import pytest
from sqlalchemy import func, select

from garmin_mcp.shared.copy_db import CopyError, copy, normalize_url
from garmin_mcp.shared.db import (
    AppSetting, AthleteNote, AuthToken, GarminAccount, Plan, Session, SyncState, User, Workout, init_db, make_engine,
)

BIG_ACTIVITY_ID = 25_000_000_001  # real Garmin ids don't fit in a 32-bit integer


def fill(factory):
    with factory() as orm:
        me, sam = User(name="local", is_admin=True, time_zone="America/Chicago"), User(name="Sam")
        orm.add_all([me, sam])
        orm.flush()
        plan = Plan(user_id=me.id, type="weekly", start_date=date(2026, 12, 21), summary="build")
        orm.add(plan)
        orm.flush()
        w = Workout(user_id=me.id, plan_id=plan.id, date=date(2026, 12, 22), type="easy", steps=[{"type": "run"}],
                    garmin_workout_id=1_900_000_001, garmin_schedule_id=1_900_000_002)
        orm.add(w)
        orm.flush()
        t = datetime(2026, 12, 22, 7, 0)
        orm.add_all([
            Session(user_id=me.id, garmin_activity_id=BIG_ACTIVITY_ID, workout_id=w.id, name="Easy",
                    activity_type="running", start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                    distance_m=8000, duration_s=2800, laps=[{"lapIndex": 1}], metrics={"drift": 1.5}),
            AthleteNote(user_id=me.id, type="goal", text="sub-90 half"),
            SyncState(user_id=me.id, data_type="activities", last_synced_at=datetime.now(timezone.utc)),
            GarminAccount(user_id=me.id, garmin_profile_id=123456789, tokens_encrypted="secret-ciphertext"),
            AuthToken(token_hash="h", kind="access", pair_id="p", client_id="c", user_id=me.id,
                      scopes=["garmin"], expires_at=2_000_000_000),
            AppSetting(key="invite_code", value="local-test"),
        ])
        orm.commit()


@pytest.fixture
def dbs(tmp_path):
    source, target = (make_engine(f"sqlite:///{tmp_path / name}") for name in ("local.db", "hosted.db"))
    fill(init_db(source))
    return source, target, init_db(target)


def test_copies_everything_with_ids_and_links_intact(dbs):
    source, target, hosted = dbs
    copied = copy(source, target, rename_local="Alex")
    assert copied["sessions"] == 1 and copied["users"] == 2
    with hosted() as orm:
        run = orm.scalar(select(Session))
        assert run.garmin_activity_id == BIG_ACTIVITY_ID and run.laps == [{"lapIndex": 1}]
        assert orm.get(Workout, run.workout_id).garmin_schedule_id == 1_900_000_002
        assert run.start_time_gmt.replace(tzinfo=timezone.utc) == datetime(2026, 12, 22, 7, 0, tzinfo=timezone.utc)
        me = orm.get(User, 1)
        assert (me.name, me.is_admin, me.time_zone) == ("Alex", True, "America/Chicago")
        assert orm.scalar(select(AthleteNote.text)) == "sub-90 half"


def test_garmin_login_tokens_and_invite_are_not_copied(dbs):
    source, target, hosted = dbs
    copy(source, target)
    with hosted() as orm:
        account = orm.scalar(select(GarminAccount))
        assert account.garmin_profile_id == 123456789  # so your Garmin login still finds your data
        assert account.tokens_encrypted is None and account.status == "needs_login"
        assert orm.scalar(select(func.count()).select_from(AuthToken)) == 0
        assert orm.get(AppSetting, "invite_code") is None
        assert orm.scalar(select(User.name).where(User.id == 1)) == "local"  # no --rename


def test_new_rows_get_new_ids_after_the_copy(dbs):
    source, target, hosted = dbs
    copy(source, target)
    with hosted() as orm:
        friend = User(name="New friend")
        orm.add(friend)
        orm.commit()
        assert friend.id == 3


def test_refuses_a_target_that_already_has_users(dbs):
    source, target, _ = dbs
    copy(source, target)
    with pytest.raises(CopyError, match="already has users"):
        copy(source, target)


def test_refuses_a_target_that_is_not_migrated(tmp_path, dbs):
    source, _, _ = dbs
    with pytest.raises(CopyError, match="run garmin-mcp-migrate"):
        copy(source, make_engine(f"sqlite:///{tmp_path / 'empty.db'}"))


def test_railway_urls_get_the_driver_named():
    assert normalize_url("postgresql://u:p@h:5432/railway") == "postgresql+psycopg://u:p@h:5432/railway"
    assert normalize_url("postgres://u:p@h/db") == "postgresql+psycopg://u:p@h/db"
    assert normalize_url("sqlite:///x.db") == "sqlite:///x.db"
