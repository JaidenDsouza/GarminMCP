import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from conftest import lap
from sqlalchemy.orm import sessionmaker

from garmin_mcp.activities.metrics import compute_metrics
from garmin_mcp.activities.sync import sync_activities
from garmin_mcp.adherence.compare import by_watch_index, compare
from garmin_mcp.adherence.link import auto_link, link_run
from garmin_mcp.adherence.status import needs_decision, recent_structured, statuses, week_adherence
from conftest import build_test_server
from garmin_mcp.shared.db import Session, Workout, make_engine
from garmin_mcp.shared.sync_state import mark_synced
from garmin_mcp.shared.users import current_user_id
from garmin_mcp.workouts import service

TUE, WED, THU = date(2026, 11, 17), date(2026, 11, 18), date(2026, 11, 19)
REPEATS = [
    {"type": "warmup", "time": "10:00"},
    {"type": "repeat", "count": "3", "steps": [
        {"type": "run", "distance_km": "1", "pace": "4:55-5:00"},
        {"type": "recover", "time": "2:00"},
    ]},
    {"type": "cooldown", "lap_button": True},
]
# What the watch records for REPEATS: steps inside the repeat are 1 and 2, the
# repeat itself is 3, so the cooldown is 4 (as on real runs).
REPEAT_LAPS = [
    lap(1, 0, "WARMUP", 1800, 600, 130),
    lap(2, 1, "ACTIVE", 1000, 297, 165), lap(3, 2, "RECOVERY", 300, 120, 140),
    lap(4, 1, "ACTIVE", 1000, 299, 168), lap(5, 2, "RECOVERY", 300, 120, 142),
    lap(6, 1, "ACTIVE", 1000, 306, 172),
    lap(7, 4, "COOLDOWN", 1500, 500, 135),
]
EASY = [{"type": "run", "distance_km": "8"}]


@pytest.fixture
def db(two_users):
    return two_users[0]


def workout(db, day, steps=EASY, garmin_id=None, name="Workout"):
    w = service.create_workout(db, day, "interval" if garmin_id else "easy", steps, name)
    w.garmin_workout_id = garmin_id
    db.commit()
    return w


def run(db, day, garmin_id=None, laps=None, hour=7, aid=None):
    laps = laps or [lap(1, None, "ACTIVE", 8000, 2800, 145)]
    t = datetime.combine(day, datetime.min.time()).replace(hour=hour)
    s = Session(garmin_activity_id=aid or int(t.timestamp()), name=f"Run {day}", activity_type="running",
                start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                distance_m=sum(l["distance"] for l in laps), duration_s=sum(l["duration"] for l in laps),
                laps=laps, metrics=compute_metrics(laps), garmin_workout_id=garmin_id)
    db.add(s)
    db.commit()
    return s


def test_watch_index_counts_the_repeat_after_its_steps():
    plan = by_watch_index(REPEATS)
    assert [plan[i]["type"] for i in (0, 1, 2, 4)] == ["warmup", "run", "recover", "cooldown"]
    assert 3 not in plan


def test_run_from_pushed_workout_on_its_day_links_by_garmin(db):
    w = workout(db, TUE, REPEATS, garmin_id=555)
    r = run(db, TUE, garmin_id=555, laps=REPEAT_LAPS)
    run(db, TUE, hour=18)  # a second, unrelated run that day doesn't block it
    assert auto_link(db) == 1
    assert (r.workout_id, r.link_source) == (w.id, "garmin")


def test_run_from_workout_on_another_day_waits_for_a_decision(db):
    w = workout(db, THU, REPEATS, garmin_id=555)
    r = run(db, WED, garmin_id=555, laps=REPEAT_LAPS)
    assert auto_link(db) == 0 and r.workout_id is None
    [item] = needs_decision(db, today=THU)
    assert item["workout_id"] == w.id
    assert item["possible_runs"][0]["why"] == "started from this workout on the watch, but on another day"


def test_same_workout_twice_in_a_day_is_not_guessed(db):
    workout(db, TUE, REPEATS, garmin_id=555)
    run(db, TUE, garmin_id=555, laps=REPEAT_LAPS, hour=7)
    run(db, TUE, garmin_id=555, laps=REPEAT_LAPS, hour=18)
    assert auto_link(db) == 0
    assert len(needs_decision(db, today=THU)[0]["possible_runs"]) == 2


def test_only_run_on_a_day_with_one_workout_links_by_date(db):
    w = workout(db, WED)
    r = run(db, WED)
    assert auto_link(db) == 1 and (r.workout_id, r.link_source) == (w.id, "date")


@pytest.mark.parametrize("extra_run, garmin_id", [(True, None), (False, 999)])
def test_date_link_needs_one_run_with_no_garmin_workout(db, extra_run, garmin_id):
    workout(db, WED)
    run(db, WED, garmin_id=garmin_id)
    if extra_run:
        run(db, WED, hour=18)
    assert auto_link(db) == 0 and len(needs_decision(db, today=THU)) == 1


def test_manual_decisions_survive_sync(db):
    workout(db, WED)
    r = run(db, WED)
    link_run(db, r.id, None)  # athlete: that wasn't the easy run
    assert auto_link(db) == 0 and r.link_source == "manual" and r.workout_id is None
    assert needs_decision(db, today=THU) == []


def test_manual_link_moves_the_workout_from_the_previous_run(db):
    w = workout(db, WED)
    first = run(db, WED)
    auto_link(db)
    second = run(db, WED, hour=18)
    out = link_run(db, second.id, w.id)
    assert out["previous_run_unlinked"] == first.id
    assert first.workout_id is None and (second.workout_id, second.link_source) == (w.id, "manual")


def test_missed_only_after_a_sync_past_the_end_of_that_day(db):
    w = workout(db, WED)
    assert statuses(db, [w], THU)[w.id]["status"] == "awaiting_sync"
    mark_synced(db, "activities", datetime(2026, 11, 18, 15, 0).astimezone())  # during Wednesday
    assert statuses(db, [w], THU)[w.id]["status"] == "awaiting_sync"
    mark_synced(db, "activities", datetime(2026, 11, 19, 8, 0).astimezone())  # Thursday morning
    assert statuses(db, [w], THU)[w.id]["status"] == "missed"


def test_upcoming_and_done(db):
    w = workout(db, THU)
    assert statuses(db, [w], WED)[w.id]["status"] == "upcoming"
    r = run(db, THU)
    auto_link(db)
    assert statuses(db, [w], THU)[w.id] == {"status": "done", "run_id": r.id, "linked_by": "date"}


def test_compare_step_by_step_with_reps_against_target(db):
    w = workout(db, TUE, REPEATS, garmin_id=555)
    r = run(db, TUE, garmin_id=555, laps=REPEAT_LAPS)
    auto_link(db)
    c = compare(w, r)
    assert c["compared_by"] == "steps"
    assert c["reps"] == {"planned": 3, "done": 3, "with_target": 3, "in_target": 2}
    rows = {s["step"]: s for s in c["steps"]}
    assert rows["rep 1"]["planned"] == "run 1 km @ 4:55-5:00/km"
    assert rows["rep 1"]["vs_target"] == "in range"
    assert rows["rep 3"]["vs_target"] == "6 s/km slow"
    assert rows["recovery after rep 1"]["planned"] == "recover 2:00"
    assert rows["cooldown"]["planned"] == "cooldown until lap"


def test_run_not_from_the_watch_compares_totals(db):
    w = workout(db, WED)
    r = run(db, WED)
    auto_link(db)
    c = compare(w, r)
    assert c["compared_by"] == "totals"
    assert c["totals"] == {"planned_km": 8.0, "planned_time": None, "planned_is_minimum": False,
                           "actual_km": 8.0, "actual_time": "46:40"}


def test_timed_workout_totals_show_planned_time():
    from garmin_mcp.adherence.compare import planned_seconds
    assert planned_seconds([{"type": "warmup", "time": "13:00"}, {"type": "run", "time": "30:00"}]) == (2580, False)
    assert planned_seconds(REPEATS) == (600 + 3 * 120, True)  # distance and lap-button steps too


def test_week_adherence_and_recent_reps(db):
    workout(db, TUE, REPEATS, garmin_id=555)
    missed = workout(db, WED, name="Easy")
    run(db, TUE, garmin_id=555, laps=REPEAT_LAPS)
    auto_link(db)
    mark_synced(db, "activities", datetime(2026, 11, 20, 8, 0).astimezone())
    week = week_adherence(db, date(2026, 11, 16), today=date(2026, 11, 23))
    assert (week["planned"], week["done"]) == (2, 1)
    assert week["missed"] == [f"2026-11-18 Wed: {missed.name}"]
    recent = recent_structured(db)
    assert (recent["reps_in_target"], recent["reps_with_target"]) == (2, 3)


def test_changing_a_workouts_date_drops_its_automatic_link(db):
    w = workout(db, WED)
    r = run(db, WED)
    auto_link(db)
    service.update_workout(db, lambda: None, w.id, TUE, day=THU)
    assert r.workout_id is None and r.link_source is None


def test_cleanup_keeps_the_garmin_id_for_matching(db):
    class Garmin:
        def delete_workout(self, wid):
            pass

    w = workout(db, TUE, REPEATS, garmin_id=555)
    w.garmin_status = "pushed"
    service.clean_up_past(db, Garmin(), WED)
    assert w.garmin_status == "removed" and w.garmin_workout_id == 555
    r = run(db, TUE, garmin_id=555, laps=REPEAT_LAPS)
    assert auto_link(db) == 1 and r.workout_id == w.id


class FakeGarmin:
    def __init__(self, activities):
        self.activities = activities

    def get_activities(self, start, limit, activitytype=None):
        return self.activities[start:start + limit]

    def get_activity_splits(self, aid):
        return {"lapDTOs": REPEAT_LAPS}

    def get_activity_details(self, aid, maxchart, maxpoly):
        return {}


def activity(aid, when, workout_id=None):
    stamp = when.strftime("%Y-%m-%d %H:%M:%S")
    return {"activityId": aid, "activityName": f"Run {aid}", "activityType": {"typeKey": "running"},
            "startTimeLocal": stamp, "startTimeGMT": stamp, "distance": 6600.0, "duration": 2242.0,
            "workoutId": workout_id}


def test_sync_stores_workout_id_and_links(db):
    w = workout(db, TUE, REPEATS, garmin_id=555)
    garmin = FakeGarmin([activity(1, datetime(2026, 11, 17, 7, 0), workout_id=555)])
    result = sync_activities(db, garmin, lambda *_: None, 90, now=datetime(2026, 11, 17, 12, tzinfo=timezone.utc))
    s = db.first(db.select(Session))
    assert result["runs_linked"] == 1 and s.garmin_workout_id == 555 and s.workout_id == w.id


def test_runs_synced_before_workout_ids_are_filled_once(db):
    old = run(db, TUE, aid=7)  # stored without garmin_workout_id
    garmin = FakeGarmin([activity(7, datetime(2026, 11, 17, 7, 0), workout_id=555)])
    sync_activities(db, garmin, lambda *_: None, 90, now=datetime(2026, 11, 18, 12, tzinfo=timezone.utc))
    assert old.garmin_workout_id == 555
    garmin.activities = []  # second sync must not page through history again
    sync_activities(db, garmin, lambda *_: None, 90, now=datetime(2026, 11, 18, 13, tzinfo=timezone.utc))
    assert old.garmin_workout_id == 555


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    srv = build_test_server()
    factory = sessionmaker(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))
    from garmin_mcp.shared.scoped import UserScopedDB
    db = UserScopedDB(factory(), current_user_id(factory))
    workout(db, TUE, REPEATS, garmin_id=555)
    run(db, WED, garmin_id=555, laps=REPEAT_LAPS)
    return srv


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


def test_link_run_tool_then_get_session_shows_the_comparison(server):
    assert call(server, "link_run", {"run_id": "1", "workout_id": "1"})["workout_id"] == 1
    planned = call(server, "get_session", {"run_id": "1"})["session"]["planned"]
    assert planned["linked_by"] == "manual" and planned["compared_by"] == "steps"
    assert planned["reps"]["done"] == 3
