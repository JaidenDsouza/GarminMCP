from datetime import datetime, timedelta, timezone

import pytest
from conftest import lap

from garmin_mcp.activities import service
from garmin_mcp.activities.sync import sync_activities
from garmin_mcp.shared.db import Session
from garmin_mcp.shared.sync_state import freshness, is_stale

NOW = datetime(2026, 11, 9, 12, 0, tzinfo=timezone.utc)


def activity(aid, when: datetime, lat=None):
    return {
        "activityId": aid, "activityName": f"Run {aid}",
        "activityType": {"typeKey": "running"},
        "startTimeLocal": when.strftime("%Y-%m-%d %H:%M:%S"),
        "startTimeGMT": when.strftime("%Y-%m-%d %H:%M:%S"),
        "distance": 5000.0, "duration": 1500.0, "averageSpeed": 5000 / 1500,
        "averageHR": 150.0, "startLatitude": lat, "startLongitude": lat,
    }


class FakeGarmin:
    def __init__(self, activities):
        self.activities = sorted(activities, key=lambda a: a["startTimeGMT"], reverse=True)
        self.split_calls = 0

    def get_activities(self, start, limit, activitytype=None):
        return self.activities[start : start + limit]

    def get_activity_splits(self, aid):
        self.split_calls += 1
        return {"lapDTOs": [lap(1, None, "ACTIVE", 5000, 1500, 150)]}


def fake_weather(lat, lon, start, duration):
    return {"source": "fake", "temperature_c": 12.0}


def test_first_sync_respects_lookback_and_weather_only_with_gps(two_users):
    db, _ = two_users
    garmin = FakeGarmin([
        activity(1, NOW - timedelta(days=200)),          # too old for initial sync
        activity(2, NOW - timedelta(days=3), lat=40.1),  # outdoor
        activity(3, NOW - timedelta(days=1)),            # treadmill: no GPS
    ])
    result = sync_activities(db, garmin, fake_weather, initial_sync_days=90, now=NOW)

    stored = {s.garmin_activity_id: s for s in db.all(db.select(Session))}
    assert set(stored) == {2, 3}
    assert stored[2].weather["temperature_c"] == 12.0
    assert stored[3].weather is None
    assert result["last_synced_at"] == NOW


def test_second_sync_only_fetches_new_runs(two_users):
    db, _ = two_users
    garmin = FakeGarmin([activity(2, NOW - timedelta(days=3))])
    sync_activities(db, garmin, fake_weather, 90, now=NOW)

    garmin.activities.insert(0, activity(4, NOW + timedelta(hours=2)))
    garmin.split_calls = 0
    result = sync_activities(db, garmin, fake_weather, 90, now=NOW + timedelta(hours=3))

    assert [s.garmin_activity_id for s in result["new_sessions"]] == [4]
    assert garmin.split_calls == 1  # didn't re-download the old run
    assert len(db.all(db.select(Session))) == 2


def test_freshness_reports_staleness(two_users):
    db, _ = two_users
    assert freshness(db, "activities", 60) == {"last_synced_at": None, "stale": True}
    sync_activities(db, FakeGarmin([]), fake_weather, 90, now=NOW)
    assert not is_stale(NOW, 60, now=NOW + timedelta(minutes=30))
    assert is_stale(NOW, 60, now=NOW + timedelta(minutes=61))


def test_feedback_validation_and_isolation(two_users):
    alice, bob = two_users
    sync_activities(alice, FakeGarmin([activity(5, NOW - timedelta(days=1))]), fake_weather, 90, now=NOW)
    sid = alice.first(alice.select(Session)).id

    service.log_feedback(alice, sid, effort=7, evaluation="Felt controlled")
    assert alice.get(Session, sid).effort == 7

    with pytest.raises(ValueError):
        service.log_feedback(alice, sid, effort=11, evaluation=None)
    with pytest.raises(ValueError):  # bob can't touch alice's session
        service.log_feedback(bob, sid, effort=5, evaluation=None)
