"""'Today' and day boundaries follow the athlete's time zone, not the server's."""

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from garmin_mcp.adherence.status import statuses
from garmin_mcp.shared.db import User, init_db, make_engine
from garmin_mcp.shared.scoped import UserScopedDB
from garmin_mcp.shared.sync_state import mark_synced
from garmin_mcp.shared.users import user_db
from garmin_mcp.workouts import service

CHICAGO = ZoneInfo("America/Chicago")
WED = date(2026, 11, 18)


def test_today_depends_on_the_athletes_zone(two_users):
    a, _ = two_users
    ahead = UserScopedDB(a._orm, a.user_id, ZoneInfo("Pacific/Kiritimati"))  # UTC+14
    behind = UserScopedDB(a._orm, a.user_id, ZoneInfo("Pacific/Pago_Pago"))  # UTC-11
    assert ahead.today() != behind.today()  # 25 hours apart: never the same date


def test_missed_uses_the_end_of_the_day_where_the_athlete_is(two_users):
    a, _ = two_users
    db = UserScopedDB(a._orm, a.user_id, CHICAGO)
    w = service.create_workout(db, WED, "easy", [{"type": "run", "distance_km": "5"}], "Easy")
    # 23:30 Wednesday in Chicago is already Thursday 05:30 UTC.
    mark_synced(db, "activities", datetime(2026, 11, 18, 23, 30, tzinfo=CHICAGO).astimezone(timezone.utc))
    db.commit()
    assert statuses(db, [w], date(2026, 11, 19))[w.id]["status"] == "awaiting_sync"  # day not over there

    utc_db = UserScopedDB(a._orm, a.user_id, timezone.utc)
    assert statuses(utc_db, [w], date(2026, 11, 19))[w.id]["status"] == "missed"  # what a UTC server would say


def test_user_db_uses_the_stored_zone_and_ignores_unknown_names(tmp_path):
    factory = init_db(make_engine(f"sqlite:///{tmp_path / 'tz.db'}"))
    with factory() as orm:
        orm.add_all([User(name="local", time_zone="America/Chicago"), User(name="x", time_zone="Not/AZone")])
        orm.commit()
    with user_db(factory) as db:  # stdio: the local user
        assert db.tz == CHICAGO
    with factory() as orm:
        bad = UserScopedDB(orm, 2, None)
        assert bad.tz is not None  # falls back to the server's zone
