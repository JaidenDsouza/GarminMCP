import asyncio
import json
from datetime import datetime, timezone

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.orm import sessionmaker

from conftest import build_test_server
from garmin_mcp.shared.db import Session, make_engine
from garmin_mcp.shared.users import current_user_id


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    srv = build_test_server()
    factory = sessionmaker(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))
    uid = current_user_id(factory)
    runs = [(101, "2026-10-17 16:39", "Intervals"), (102, "2026-10-17 17:36", "Shakeout"),
            (103, "2026-11-13 18:00", "3x1.5k")]
    with factory() as orm:
        for gid, when, name in runs:
            t = datetime.strptime(when, "%Y-%m-%d %H:%M")
            orm.add(Session(user_id=uid, garmin_activity_id=gid, name=name, activity_type="running",
                            start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                            distance_m=5000, duration_s=1500, laps=[], metrics={}))
        orm.commit()
    return srv


def call(server, name, args):
    result = asyncio.run(server.call_tool(name, args))
    return result.structured_content or json.loads(result.content[0].text)


def schemas(server):
    return {t.name: t.input_schema for t in asyncio.run(server.list_tools())}


def _types(schema):
    if isinstance(schema, dict):
        if isinstance(schema.get("type"), str):  # skip properties *named* "type"
            yield schema["type"]
        for v in schema.values():
            yield from _types(v)
    elif isinstance(schema, list):
        for v in schema:
            yield from _types(v)


def _property_names(schema):
    if isinstance(schema, dict):
        for name, value in (schema.get("properties") or {}).items():
            yield name
            yield from _property_names(value)
        for value in schema.values():
            if isinstance(value, (dict, list)):
                yield from _property_names(value)
    elif isinstance(schema, list):
        for v in schema:
            yield from _property_names(v)


def test_no_tool_has_a_session_id_argument(server):
    # Claude Desktop silently drops arguments named session_id.
    for name, schema in schemas(server).items():
        assert "session_id" not in set(_property_names(schema)), name


def test_no_tool_exposes_numeric_parameters(server):
    # Consistency rule: all arguments are strings validated by the server.
    for name, schema in schemas(server).items():
        types = set(_types(schema))  # includes $defs, e.g. nested workout steps
        assert not types & {"integer", "number"}, f"{name} has numeric params: {types}"


def test_run_id_is_text_with_digit_pattern(server):
    prop = schemas(server)["log_session_feedback"]["properties"]["run_id"]
    assert prop["type"] == "string" and prop["pattern"] == "^[0-9]+$"


def test_get_session_by_text_id(server):
    assert call(server, "get_session", {"run_id": "3"})["session"]["name"] == "3x1.5k"


def test_get_session_by_date_with_one_run(server):
    assert call(server, "get_session", {"date": "2026-11-13"})["session"]["name"] == "3x1.5k"


def test_get_session_by_date_with_two_runs_lists_them(server):
    result = call(server, "get_session", {"date": "2026-10-17"})
    assert [r["name"] for r in result["multiple_runs"]] == ["Intervals", "Shakeout"]
    assert "session" not in result


@pytest.mark.parametrize("args, message", [
    ({"date": "2026-11-01"}, "No runs on 2026-11-01"),
    ({}, "exactly one of run_id or date"),
    ({"run_id": "1", "date": "2026-11-13"}, "exactly one of run_id or date"),
    ({"run_id": "abc"}, "run_id"),
    ({"run_id": "999"}, "No run with id 999"),
    ({"date": "2026-02-30"}, "Invalid date"),
])
def test_get_session_errors_are_readable(server, args, message):
    with pytest.raises(ToolError, match=message):
        asyncio.run(server.call_tool("get_session", args))


def test_feedback_accepts_text_effort(server):
    result = call(server, "log_session_feedback", {"run_id": "3", "effort": "7", "evaluation": "Strong"})
    assert result["session"]["effort"] == 7


@pytest.mark.parametrize("effort", ["0", "11", "seven"])
def test_feedback_rejects_bad_effort(server, effort):
    with pytest.raises(ToolError, match="effort"):
        asyncio.run(server.call_tool("log_session_feedback", {"run_id": "3", "effort": effort}))
