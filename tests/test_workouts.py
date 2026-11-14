import asyncio
import json
from datetime import date, timedelta

import pytest
from garminconnect.exceptions import GarminConnectConnectionError, GarminConnectNotFoundError
from mcp.server.mcpserver.exceptions import ToolError

from garmin_mcp.server import build_server
from garmin_mcp.shared.db import Plan, Workout
from garmin_mcp.workouts import service
from garmin_mcp.workouts.format import describe, total_distance, validate_steps
from garmin_mcp.workouts.to_garmin import to_garmin

TODAY = date(2026, 11, 14)  # a Saturday
TUESDAY = date(2026, 11, 17)

INTERVALS = [  # the spike's structure: warmup, 4 x (800 m + 2:00 jog), cooldown
    {"type": "warmup", "distance_km": "2"},
    {"type": "repeat", "count": "4", "steps": [
        {"type": "run", "distance_km": "0.8", "pace": "3:50-3:55"},
        {"type": "recover", "time": "2:00"},
    ]},
    {"type": "cooldown", "lap_button": True},
]


# ---------- format ----------

def test_valid_steps_are_cleaned():
    steps = validate_steps(INTERVALS)
    assert steps[1]["steps"][0] == {"type": "run", "distance_km": "0.8", "pace": "3:50-3:55"}
    assert steps[2] == {"type": "cooldown", "lap_button": True}


def test_steps_also_accepted_as_json_string():
    assert validate_steps(json.dumps(INTERVALS)) == validate_steps(INTERVALS)


@pytest.mark.parametrize("steps, message", [
    ([{"type": "run", "distance_km": "1", "pace": "5:05-4:55"}], r"step 1 \(run\): pace .* backwards"),
    ([{"type": "run"}], r"step 1 \(run\): needs exactly one of distance_km, time or lap_button"),
    ([{"type": "run", "distance_km": "1", "time": "5:00"}], "found: distance_km, time"),
    ([{"type": "run", "time": "5:00", "pace": "5:00-5:10", "hr_zone": "2"}], "at most one target"),
    ([{"type": "run", "time": "5:00", "hr_zone": "6"}], "hr_zone '6'"),
    ([{"type": "run", "time": "5:00", "hr_range": "160-150"}], "first number must be lower"),
    ([{"type": "repeat", "count": "1", "steps": [{"type": "run", "time": "1:00"}]}], "count must be"),
    ([{"type": "repeat", "count": "3", "steps": [{"type": "run"}]}], r"step 1 \(repeat\) > step 1 \(run\)"),
    ([{"type": "repeat", "count": "3", "time": "1:00", "steps": [{"type": "run", "time": "1:00"}]}], "a repeat has no time"),
    ([{"type": "warmup", "time": "abc"}], "time 'abc'"),
    ([], "non-empty"),
])
def test_invalid_steps_name_the_step(steps, message):
    with pytest.raises(ValueError, match=message):
        validate_steps(steps)


def test_all_problems_reported_at_once():
    with pytest.raises(ValueError) as e:
        validate_steps([{"type": "run"}, {"type": "rest", "time": "0:00"}])
    assert "step 1 (run)" in str(e.value) and "step 2 (rest)" in str(e.value)


def test_nested_repeat_is_rejected():
    with pytest.raises(ValueError):
        validate_steps([{"type": "repeat", "count": "2", "steps": [{"type": "repeat", "count": "2"}]}])


def test_total_distance_and_description():
    steps = validate_steps(INTERVALS)
    assert total_distance(steps) == (2000 + 4 * 800, True)  # partial: time + lap steps
    assert describe(steps) == (
        "warmup 2 km; 4x (run 0.8 km @ 3:50-3:55/km; recover 2:00); cooldown until lap"
    )


# ---------- translation to Garmin ----------

def test_translation_matches_garmin_structure():
    w = to_garmin("4x800", validate_steps(INTERVALS))
    assert w["sportType"]["sportTypeKey"] == "running"
    steps = w["workoutSegments"][0]["workoutSteps"]

    warmup, group, cooldown = steps
    assert warmup["stepOrder"] == 1 and warmup["stepType"]["stepTypeKey"] == "warmup"
    assert warmup["endCondition"]["conditionTypeKey"] == "distance"
    assert warmup["endConditionValue"] == 2000
    assert warmup["targetType"]["workoutTargetTypeKey"] == "no.target"

    assert group["type"] == "RepeatGroupDTO"
    assert group["stepOrder"] == 2 and group["numberOfIterations"] == 4
    assert group["childStepId"] == 1
    assert group["endCondition"]["conditionTypeKey"] == "iterations"

    run, jog = group["workoutSteps"]
    assert (run["stepOrder"], jog["stepOrder"]) == (3, 4)  # numbering continues inside
    assert run["childStepId"] == jog["childStepId"] == 1
    assert run["stepType"]["stepTypeKey"] == "interval"  # our "run"
    assert jog["stepType"]["stepTypeKey"] == "recovery"  # our "recover"
    assert jog["endCondition"]["conditionTypeKey"] == "time" and jog["endConditionValue"] == 120

    # pace in m/s, slower pace (3:55 = 235 s/km) as the lower value
    assert run["targetType"]["workoutTargetTypeKey"] == "pace.zone"
    assert run["targetValueOne"] == pytest.approx(1000 / 235, abs=1e-5)
    assert run["targetValueTwo"] == pytest.approx(1000 / 230, abs=1e-5)

    assert cooldown["stepOrder"] == 5
    assert cooldown["endCondition"]["conditionTypeKey"] == "lap.button"
    assert "endConditionValue" not in cooldown

    # 2 km @ 6:00 default + 4 x (0.8 km @ 3:52.5 + 120 s) + lap button 0
    assert w["estimatedDurationInSecs"] == round(720 + 4 * (0.8 * 232.5 + 120))


def test_second_repeat_gets_next_child_step_id():
    steps = validate_steps([
        {"type": "repeat", "count": "2", "steps": [{"type": "run", "time": "1:00"}]},
        {"type": "repeat", "count": "3", "steps": [{"type": "run", "time": "0:30"}]},
    ])
    groups = to_garmin("x", steps)["workoutSegments"][0]["workoutSteps"]
    assert [g["childStepId"] for g in groups] == [1, 2]
    assert [g["stepOrder"] for g in groups] == [1, 3]
    assert groups[1]["workoutSteps"][0]["childStepId"] == 2


def test_heart_rate_targets():
    steps = validate_steps([
        {"type": "run", "time": "20:00", "hr_zone": "2"},
        {"type": "run", "time": "10:00", "hr_range": "150-160"},
    ])
    zone, rng = to_garmin("x", steps)["workoutSegments"][0]["workoutSteps"]
    assert zone["targetType"]["workoutTargetTypeKey"] == "heart.rate.zone"
    assert zone["zoneNumber"] == 2 and "targetValueOne" not in zone
    assert (rng["targetValueOne"], rng["targetValueTwo"]) == (150, 160)
    assert "zoneNumber" not in rng


# ---------- service with a fake Garmin ----------

class FakeGarmin:
    def __init__(self):
        self.workouts: dict[int, dict] = {}
        self.schedules: dict[int, tuple[int, str]] = {}
        self.next_id = 1000
        self.fail_on: set[str] = set()
        self.calls: list[str] = []

    def _maybe_fail(self, op):
        self.calls.append(op)
        if op in self.fail_on:
            raise GarminConnectConnectionError(f"{op} broke")

    def upload_workout(self, payload):
        self._maybe_fail("upload")
        self.next_id += 1
        self.workouts[self.next_id] = payload
        return {"workoutId": self.next_id}

    def update_workout(self, wid, payload):
        self._maybe_fail("update")
        if wid not in self.workouts:
            raise GarminConnectNotFoundError("404")
        self.workouts[wid] = payload

    def delete_workout(self, wid):
        self._maybe_fail("delete")
        if self.workouts.pop(wid, None) is None:
            raise GarminConnectNotFoundError("404")

    def schedule_workout(self, wid, day):
        self._maybe_fail("schedule")
        self.next_id += 1
        self.schedules[self.next_id] = (wid, day)
        return {"workoutScheduleId": self.next_id}

    def unschedule_workout(self, sid):
        self._maybe_fail("unschedule")
        self.schedules.pop(sid)


@pytest.fixture
def db(two_users):
    return two_users[0]


@pytest.fixture
def garmin():
    return FakeGarmin()


def make(db, day=TUESDAY, steps=INTERVALS, kind="interval"):
    return service.create_workout(db, day, kind, steps, None)


def test_week_runs_monday_to_sunday():
    monday = date(2026, 11, 16)
    assert service.week_start(TUESDAY) == monday
    assert service.week_start(date(2026, 11, 22)) == monday  # Sunday
    assert service.week_start(date(2026, 11, 23)) == date(2026, 11, 23)  # next Monday


def test_create_auto_creates_plan_and_does_not_touch_garmin(db, garmin):
    w = make(db)
    assert w.garmin_status == "pending" and w.garmin_workout_id is None
    assert w.name == "Interval run Tue 17 Nov"
    view = service.plan_view(db, TUESDAY, TODAY)
    assert view["week"] == "2026-11-16 Mon to 2026-11-22 Sun"
    assert view["plan"]["summary"] is None
    assert [x["workout_id"] for x in view["workouts"]] == [w.id]
    assert garmin.calls == []


def test_save_plan_reuses_the_weeks_plan(db):
    make(db)
    service.save_plan(db, date(2026, 11, 22), "Build week")
    plans = db.all(db.select(Plan))
    assert len(plans) == 1 and plans[0].summary == "Build week"


def test_plan_totals_include_easy_runs(db):
    make(db)
    make(db, date(2026, 11, 19), [{"type": "run", "distance_km": "8"}], "easy")
    view = service.plan_view(db, TUESDAY, TODAY)
    assert view["planned_distance_km"] == 13.2
    assert view["distance_note"]  # interval workout has time/lap steps


def test_plans_are_per_user(two_users):
    a, b = two_users
    make(a)
    assert service.plan_view(b, TUESDAY, TODAY)["plan"] is None
    with pytest.raises(ValueError, match="No workout"):
        service.get_workout(b, 1)


def test_edit_before_push_stays_in_database(db, garmin):
    w = make(db)
    w, result = service.update_workout(db, lambda: garmin, w.id, TODAY, name="Track session")
    assert result is None and garmin.calls == [] and w.name == "Track session"


def test_push_uploads_and_schedules(db, garmin):
    w = make(db)
    out = service.push_workout(db, lambda: garmin, w.id, TODAY)
    assert out["workout"]["garmin_status"] == "pushed"
    assert garmin.workouts[w.garmin_workout_id]["workoutName"] == w.name
    assert garmin.schedules[w.garmin_schedule_id] == (w.garmin_workout_id, "2026-11-17")


def test_edit_after_push_updates_garmin_in_place(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    gid = w.garmin_workout_id
    steps = json.loads(json.dumps(INTERVALS))
    steps[1]["count"] = "7"
    w, result = service.update_workout(db, lambda: garmin, w.id, TODAY, steps=steps)
    assert result == {"ok": True, "garmin_workout_id": gid}
    assert list(garmin.workouts) == [gid]  # same workout, no duplicate
    group = garmin.workouts[gid]["workoutSegments"][0]["workoutSteps"][1]
    assert group["numberOfIterations"] == 7


def test_date_change_after_push_reschedules(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    service.update_workout(db, lambda: garmin, w.id, TODAY, day=date(2026, 11, 18))
    assert list(garmin.schedules.values()) == [(w.garmin_workout_id, "2026-11-18")]


def test_moving_to_another_week_moves_plan(db, garmin):
    w = make(db)
    old_plan = w.plan_id
    w, _ = service.update_workout(db, lambda: garmin, w.id, TODAY, day=date(2026, 11, 25))
    assert w.plan_id != old_plan
    assert service.plan_view(db, date(2026, 11, 25), TODAY)["workouts"][0]["workout_id"] == w.id


def test_failed_push_is_recorded_and_retry_does_not_duplicate(db, garmin):
    w = make(db)
    garmin.fail_on = {"schedule"}
    with pytest.raises(ValueError, match="Retrying push_workout is safe"):
        service.push_workout(db, lambda: garmin, w.id, TODAY)
    assert w.garmin_status == "failed" and "schedule broke" in w.garmin_error
    assert len(garmin.workouts) == 1  # uploaded before scheduling failed

    garmin.fail_on = set()
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    assert len(garmin.workouts) == 1 and w.garmin_status == "pushed" and w.garmin_error is None


def test_update_garmin_failure_keeps_database_edit(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    garmin.fail_on = {"update"}
    w, result = service.update_workout(db, lambda: garmin, w.id, TODAY, name="New name")
    assert result["ok"] is False and w.name == "New name" and w.garmin_status == "failed"


def test_workout_deleted_in_garmin_app_is_reuploaded(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    garmin.workouts.clear()
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    assert w.garmin_workout_id in garmin.workouts


def test_cannot_push_past_workout(db, garmin):
    w = make(db, date(2026, 11, 13))
    with pytest.raises(ValueError, match="in the past"):
        service.push_workout(db, lambda: garmin, w.id, TODAY)


def test_push_cleans_up_past_workouts(db, garmin):
    old = make(db, date(2026, 11, 13))
    service.push_workout(db, lambda: garmin, old.id, date(2026, 11, 12))
    new = make(db)
    out = service.push_workout(db, lambda: garmin, new.id, TODAY)
    assert out["cleanup"] == {"removed_workout_ids": [old.id], "errors": []}
    assert old.garmin_status == "removed" and old.garmin_workout_id is None
    assert list(garmin.workouts) == [new.garmin_workout_id]
    assert db.get(Workout, old.id) is not None  # kept as plan history


def test_delete_removes_from_garmin_and_database(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    out = service.delete_workout(db, lambda: garmin, w.id)
    assert out["removed_from_garmin"] and garmin.workouts == {}
    assert db.get(Workout, out["deleted"]["workout_id"]) is None


def test_delete_keeps_row_when_garmin_fails(db, garmin):
    w = make(db)
    service.push_workout(db, lambda: garmin, w.id, TODAY)
    garmin.fail_on = {"delete"}
    with pytest.raises(ValueError, match="Nothing was deleted"):
        service.delete_workout(db, lambda: garmin, w.id)
    assert db.get(Workout, w.id) is not None


def test_delete_pending_workout_never_logs_in(db):
    w = make(db)

    def no_login():
        raise AssertionError("should not log in")

    assert service.delete_workout(db, no_login, w.id)["removed_from_garmin"] is False


# ---------- tools over MCP ----------

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    return build_server()


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


def future(days):
    return (date.today() + timedelta(days=days)).isoformat()


def test_create_and_get_plan_via_tools(server):
    created = call(server, "create_workout", {"date": future(3), "type": "interval", "steps": INTERVALS})
    assert created["created"]["garmin_status"] == "pending"
    plan = call(server, "get_plan", {"week_of": future(3)})
    assert plan["workouts"][0]["summary"].startswith("warmup 2 km; 4x")


def test_create_workout_accepts_steps_as_string(server):
    created = call(server, "create_workout",
                   {"date": future(3), "type": "easy", "steps": json.dumps([{"type": "run", "distance_km": "8"}])})
    assert created["created"]["distance_km"] == 8.0


def test_tool_validation_error_is_readable(server):
    bad = [{"type": "run", "distance_km": "1", "pace": "5:05-4:55"}]
    with pytest.raises(ToolError, match="backwards"):
        asyncio.run(server.call_tool("create_workout", {"date": future(3), "type": "tempo", "steps": bad}))


def test_update_with_nothing_to_change(server):
    call(server, "create_workout", {"date": future(3), "type": "easy", "steps": [{"type": "run", "time": "40:00"}]})
    with pytest.raises(ToolError, match="Nothing to change"):
        asyncio.run(server.call_tool("update_workout", {"workout_id": "1"}))
