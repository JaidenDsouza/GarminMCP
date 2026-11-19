import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest
from conftest import lap
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import sessionmaker

from garmin_mcp.activities.stream import bins_view, compute_bins, trim_stream
from garmin_mcp.activities.sync import BACKFILL_PER_SYNC, sync_activities
from garmin_mcp.server import build_server
from garmin_mcp.shared.db import Session, make_engine
from garmin_mcp.shared.users import current_user_id


def stream(samples):
    """samples: (timer_s, distance_m, hr)"""
    return {"version": 1, "t": [s[0] for s in samples], "d": [s[1] for s in samples],
            "hr": [s[2] for s in samples], "v": [None] * len(samples), "cad": [None] * len(samples)}


def steady(duration, speed=4.0, hr=150, every=3):
    """Even samples at constant speed and HR."""
    return [(t, t * speed, hr) for t in range(0, duration + 1, every)]


def rows(bins, label):
    return next(s["rows"] for s in bins["segments"] if s["label"] == label)


def test_hr_is_time_weighted_not_sample_averaged():
    # HR 100 for 1 s, then 200 for 29 s. A plain sample mean would say 150.
    s = stream([(0, 0, 100), (1, 4, 200), (30, 120, 200), (60, 240, 200)])
    bins = compute_bins(s, [lap(1, None, "ACTIVE", 240, 60, 180)])
    assert rows(bins, "lap 1")[0] == ["0:30", 197, 200, "4:10/km"]


def test_max_hr_catches_a_short_spike():
    samples = steady(60)
    samples[4] = (12, 48, 185)  # one 3-second spike
    bins = compute_bins(stream(samples), [lap(1, None, "ACTIVE", 240, 60, 150)])
    first, second = rows(bins, "lap 1")
    assert first[2] == 185 and first[1] < 155  # spike visible in max, barely moves avg
    assert second[2] == 150


def test_pace_is_distance_over_time():
    bins = compute_bins(stream(steady(60, speed=5.0)), [lap(1, None, "ACTIVE", 300, 60, 150)])
    assert rows(bins, "lap 1")[0][3] == "3:20/km"  # 150 m in 30 s


def test_bins_align_to_step_starts_and_auto_laps_merge():
    laps = [
        lap(1, 0, "WARMUP", 180, 45, 130),
        lap(2, 1, "ACTIVE", 240, 60, 165),   # rep 1 split by an auto-lap...
        lap(3, 1, "ACTIVE", 140, 35, 170),   # ...same step, so one 95 s segment
        lap(4, 2, "RECOVERY", 60, 60, 140),
        lap(5, 3, "ACTIVE", 240, 60, 168),
        lap(6, 4, "COOLDOWN", 120, 40, 135),
    ]
    bins = compute_bins(stream(steady(300)), laps)
    assert [s["label"] for s in bins["segments"]] == [
        "warmup", "rep 1", "recovery after rep 1", "rep 2", "cooldown"]
    assert [r[0] for r in rows(bins, "rep 1")] == ["0:30", "1:00", "1:35"]  # 5 s tail merged
    assert [r[0] for r in rows(bins, "warmup")] == ["0:30", "0:45"]  # 15 s tail kept
    assert bins["structured"] is True


def test_runs_without_workout_bin_per_lap():
    laps = [lap(1, None, "ACTIVE", 1000, 300, 150), lap(2, None, "ACTIVE", 1000, 290, 155)]
    bins = compute_bins(stream(steady(590)), laps)
    assert [s["label"] for s in bins["segments"]] == ["lap 1", "lap 2"]
    assert len(rows(bins, "lap 1")) == 10 and bins["structured"] is False


def test_pause_is_skipped_by_timer_time():
    # Timer stops at 30 s for a pause; samples during it share t=30 (zero weight).
    s = stream([(0, 0, 150), (30, 120, 150), (30, 120, 100), (30, 120, 100), (60, 240, 150)])
    bins = compute_bins(s, [lap(1, None, "ACTIVE", 240, 60, 150)])
    assert [r[1] for r in rows(bins, "lap 1")] == [150, 100]  # last sample at t=30 holds until 60


def test_filter_work_only():
    laps = [lap(1, 0, "ACTIVE", 120, 30, 160), lap(2, 1, "RECOVERY", 60, 30, 140)]
    view = bins_view(compute_bins(stream(steady(60)), laps), only="work")
    assert [s["label"] for s in view["segments"]] == ["rep 1"]
    assert view["columns"] == ["time", "avg_hr", "max_hr", "pace"]


def test_trim_stream_keeps_only_used_channels():
    details = {
        "metricDescriptors": [{"key": "sumDuration", "metricsIndex": 0}, {"key": "directHeartRate", "metricsIndex": 1},
                              {"key": "sumDistance", "metricsIndex": 2}, {"key": "directLatitude", "metricsIndex": 3}],
        "activityDetailMetrics": [{"metrics": [3.0, 140.0, 10.123, 40.1]}, {"metrics": [0.0, 99.0, 0.0, 40.1]}],
    }
    s = trim_stream(details)
    assert s["t"] == [0.0, 3.0] and s["hr"] == [99, 140] and s["d"] == [0.0, 10.12]
    assert "lat" not in s and set(s) == {"version", "t", "d", "hr", "v", "cad"}


def test_no_samples_counts_as_fetched():
    s = trim_stream({})
    assert s is not None and s["t"] == [] and compute_bins(s, [lap(1, None, "ACTIVE", 1, 1, 1)]) is None


NOW = datetime(2026, 11, 19, 12, 0, tzinfo=timezone.utc)
DETAILS = {
    "metricDescriptors": [{"key": "sumDuration", "metricsIndex": 0}, {"key": "sumDistance", "metricsIndex": 1},
                          {"key": "directHeartRate", "metricsIndex": 2}],
    "activityDetailMetrics": [{"metrics": [float(t), t * 3.33, 150.0]} for t in range(0, 1501, 5)],
}


def activity(aid, when):
    return {"activityId": aid, "activityName": f"Run {aid}", "activityType": {"typeKey": "running"},
            "startTimeLocal": when.strftime("%Y-%m-%d %H:%M:%S"), "startTimeGMT": when.strftime("%Y-%m-%d %H:%M:%S"),
            "distance": 5000.0, "duration": 1500.0, "averageSpeed": 3.33}


class FakeGarmin:
    def __init__(self, activities, fail_details=()):
        self.activities = sorted(activities, key=lambda a: a["startTimeGMT"], reverse=True)
        self.fail_details = set(fail_details)
        self.detail_calls = []

    def get_activities(self, start, limit, activitytype=None):
        return self.activities[start:start + limit]

    def get_activity_splits(self, aid):
        return {"lapDTOs": [lap(1, None, "ACTIVE", 5000, 1500, 150)]}

    def get_activity_details(self, aid, maxchart, maxpoly):
        self.detail_calls.append(int(aid))
        if int(aid) in self.fail_details:
            raise ConnectionError("Garmin hiccup")
        return DETAILS


def no_weather(*_):
    return None


def test_new_runs_get_bins_at_sync(two_users):
    db, _ = two_users
    sync_activities(db, FakeGarmin([activity(1, NOW - timedelta(days=1))]), no_weather, 90, now=NOW)
    s = db.first(db.select(Session))
    assert len(s.stream["t"]) == 301
    assert rows(s.bins, "lap 1")[0] == ["0:30", 150, 150, "5:00/km"]


def test_stream_failure_does_not_block_sync_and_is_retried(two_users):
    db, _ = two_users
    garmin = FakeGarmin([activity(1, NOW - timedelta(days=1))], fail_details={1})
    result = sync_activities(db, garmin, no_weather, 90, now=NOW)
    s = db.first(db.select(Session))
    assert len(result["new_sessions"]) == 1 and s.stream is None and s.bins is None

    garmin.fail_details = set()
    result = sync_activities(db, garmin, no_weather, 90, now=NOW + timedelta(hours=1))
    assert result["streams_backfilled"] == 1 and s.bins is not None


def test_backfill_is_limited_per_sync_and_newest_first(two_users):
    db, _ = two_users
    acts = [activity(i, NOW - timedelta(days=i)) for i in range(1, 16)]
    garmin = FakeGarmin(acts, fail_details=set(range(1, 16)))
    sync_activities(db, garmin, no_weather, 90, now=NOW)

    garmin.fail_details, garmin.detail_calls = set(), []
    result = sync_activities(db, garmin, no_weather, 90, now=NOW + timedelta(hours=1))
    assert result["streams_backfilled"] == BACKFILL_PER_SYNC
    assert garmin.detail_calls == list(range(1, 11))  # newest runs first

    result = sync_activities(db, garmin, no_weather, 90, now=NOW + timedelta(hours=2))
    assert result["streams_backfilled"] == 5
    assert sync_activities(db, garmin, no_weather, 90, now=NOW + timedelta(hours=3))["streams_backfilled"] == 0


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    srv = build_server()
    factory = sessionmaker(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))
    uid = current_user_id(factory)
    laps = [lap(1, 0, "ACTIVE", 120, 30, 160), lap(2, 1, "RECOVERY", 60, 30, 140)]
    t = datetime(2026, 11, 18, 7, 0)
    with factory() as orm:
        for gid, s in [(1, stream(steady(60))), (2, None)]:
            orm.add(Session(user_id=uid, garmin_activity_id=gid, name=f"Run {gid}", activity_type="running",
                            start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc), distance_m=180,
                            duration_s=60, laps=laps, metrics={}, stream=s, bins=compute_bins(s, laps)))
        orm.commit()
    return srv


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


def test_get_session_bins_tool(server):
    out = call(server, "get_session_bins", {"session_id": "1", "only": "recovery"})
    assert [s["label"] for s in out["segments"]] == ["recovery after rep 1"]
    assert out["aligned_to"] == "workout steps"


def test_get_session_bins_not_fetched_yet(server):
    with pytest.raises(ToolError, match="call sync_activities"):
        asyncio.run(server.call_tool("get_session_bins", {"session_id": "2"}))
