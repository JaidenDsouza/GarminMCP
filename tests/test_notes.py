import asyncio
import json
from datetime import date, datetime, timedelta, timezone

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import inspect, text

from garmin_mcp.notes import service
from garmin_mcp.server import build_server
from garmin_mcp.shared.db import Session, init_db, make_engine
from garmin_mcp.workouts.service import create_workout

TODAY = date(2026, 11, 14)  # Saturday; week starts Mon 9 Nov


@pytest.fixture
def db(two_users):
    return two_users[0]


def run(db, day: date, km: float):
    t = datetime.combine(day, datetime.min.time()).replace(hour=7)
    db.add(Session(garmin_activity_id=hash((day, km)) % 10**9, name=f"{km} km", activity_type="running",
                   start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                   distance_m=km * 1000, duration_s=km * 330, laps=[], metrics={}))
    db.commit()


def test_latest_note_of_each_type_is_current(db):
    service.save_note(db, "injury", "Sore left knee")
    service.save_note(db, "goal", "Sub-1:45 half in March")
    service.save_note(db, "injury", "Left knee improving; right Achilles tight")
    current = service.current_notes(db)
    assert current["injury"]["text"] == "Left knee improving; right Achilles tight"
    assert current["goal"]["text"] == "Sub-1:45 half in March"
    assert current["constraint"] is None


def test_history_keeps_every_note_newest_first(db):
    for t in ["Sub-50 10k", "Sub-48 10k", "Sub-1:45 half"]:
        service.save_note(db, "goal", t)
    service.save_note(db, "preference", "Mornings")
    assert [n["text"] for n in service.list_notes(db, "goal")] == ["Sub-1:45 half", "Sub-48 10k", "Sub-50 10k"]
    assert len(service.list_notes(db)) == 4


@pytest.mark.parametrize("kind, text, message", [
    ("mood", "happy", "type must be one of"),
    ("goal", "   ", "must not be empty"),
    ("goal", "x" * 2001, "keep it under"),
])
def test_bad_notes_rejected(db, kind, text, message):
    with pytest.raises(ValueError, match=message):
        service.save_note(db, kind, text)


def test_notes_are_per_user(two_users):
    a, b = two_users
    service.save_note(a, "goal", "Alice's goal")
    assert service.current_notes(b)["goal"] is None
    assert service.list_notes(b) == []


def test_recent_performance_by_week(db):
    run(db, date(2026, 10, 19), 10)  # window starts Mon 19 Oct (4 weeks incl. this one)
    run(db, date(2026, 10, 20), 8)
    run(db, date(2026, 11, 2), 12)
    run(db, date(2026, 11, 10), 5)
    run(db, date(2026, 11, 12), 16)
    perf = service.recent_performance(db, TODAY)
    weeks = {w["week_of"][:10]: w for w in perf["weeks"]}
    assert list(weeks) == ["2026-10-19", "2026-10-26", "2026-11-02", "2026-11-09"]
    assert weeks["2026-10-19"]["distance_km"] == 18.0
    assert weeks["2026-10-26"]["runs"] == 0
    assert weeks["2026-11-09"] == {"week_of": "2026-11-09 Mon", "runs": 2, "distance_km": 21.0,
                                   "longest_km": 16.0, "is_current_week": True}
    assert [r["distance_km"] for r in perf["last_runs"]] == [16.0, 5.0, 12.0]


def test_runs_before_window_are_ignored(db):
    run(db, date(2026, 10, 18), 30)  # Sunday before the 4-week window
    assert sum(w["distance_km"] for w in service.recent_performance(db, TODAY)["weeks"]) == 0


def test_summary_combines_notes_plan_and_performance(db):
    service.save_note(db, "constraint", "No running Wednesdays")
    create_workout(db, date(2026, 11, 15), "long", [{"type": "run", "distance_km": "18"}], None)
    run(db, date(2026, 11, 12), 10)
    s = service.athlete_summary(db, TODAY)
    assert s["notes"]["constraint"]["text"] == "No running Wednesdays"
    assert s["this_week"]["week"].startswith("2026-11-09")
    assert s["this_week"]["workouts"][0]["summary"] == "run 18 km"
    assert s["recent_performance"]["weeks"][-1]["distance_km"] == 10.0


# ---------- migration ----------

OLD_NOTES = """CREATE TABLE athlete_notes (id INTEGER PRIMARY KEY, user_id INTEGER, category VARCHAR(30)
    NOT NULL, summary TEXT NOT NULL, details JSON, status VARCHAR(20), valid_from DATE,
    valid_to DATE, created_at DATETIME, updated_at DATETIME)"""


def test_empty_old_notes_table_is_replaced(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    with engine.begin() as c:
        c.execute(text(OLD_NOTES))
    init_db(engine)
    assert {c["name"] for c in inspect(engine).get_columns("athlete_notes")} == {
        "id", "user_id", "type", "text", "created_at"}


def test_old_notes_table_with_data_is_never_dropped(tmp_path):
    engine = make_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    with engine.begin() as c:
        c.execute(text(OLD_NOTES))
        c.execute(text("INSERT INTO athlete_notes (category, summary) VALUES ('goal', 'keep me')"))
    with pytest.raises(RuntimeError, match="migrate them by hand"):
        init_db(engine)


# ---------- tools over MCP ----------

@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    return build_server()


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


def test_save_and_summarize_via_tools(server):
    call(server, "save_note", {"type": "goal", "text": "Sub-1:45 half"})
    s = call(server, "get_athlete_summary", {})
    assert s["notes"]["goal"]["text"] == "Sub-1:45 half"
    assert s["stale"] is True and "recent_performance" in s


def test_unknown_note_type_rejected_by_schema(server):
    with pytest.raises(ToolError):
        asyncio.run(server.call_tool("save_note", {"type": "mood", "text": "great"}))


def test_written_date_is_local_not_utc(monkeypatch):
    import time as _time
    monkeypatch.setenv("TZ", "America/Chicago")
    _time.tzset()
    try:
        # 03:30 UTC on the 15th is still the evening of the 14th in Chicago
        assert service.local_date(datetime(2026, 11, 15, 3, 30)) == date(2026, 11, 14)
    finally:
        monkeypatch.undo()
        _time.tzset()
