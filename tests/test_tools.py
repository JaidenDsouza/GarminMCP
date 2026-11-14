import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from garmin_mcp.server import build_server


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    return build_server()


def schemas(server):
    tools = asyncio.run(server.list_tools())
    return {t.name: t.input_schema for t in tools}


def test_session_id_is_required_and_explains_where_ids_come_from(server):
    for name in ("get_session", "log_session_feedback"):
        schema = schemas(server)[name]
        assert "session_id" in schema["required"]
        assert "list_sessions" in schema["properties"]["session_id"]["description"]


def test_missing_session_id_is_reported_to_the_model(server):
    with pytest.raises(ToolError, match="session_id"):
        asyncio.run(server.call_tool("get_session", {}))


def test_unknown_session_returns_readable_error(server):
    with pytest.raises(ToolError, match="No session with id 999"):
        asyncio.run(server.call_tool("get_session", {"session_id": 999}))
