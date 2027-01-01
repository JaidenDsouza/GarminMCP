import asyncio
import json
import socket
import threading
import time
from datetime import datetime, timezone

import pytest
import uvicorn
from mcp import Client
from sqlalchemy.orm import sessionmaker

from conftest import build_test_server
from garmin_mcp.shared.config import load_settings
from garmin_mcp.shared.db import Session, make_engine
from garmin_mcp.shared.users import current_user_id


def test_transport_defaults_to_stdio(monkeypatch):
    monkeypatch.delenv("GARMIN_MCP_TRANSPORT", raising=False)
    assert load_settings().transport == "stdio"


def test_http_reads_port(monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "http")
    monkeypatch.setenv("PORT", "9123")
    s = load_settings()
    assert (s.transport, s.host, s.port) == ("http", "127.0.0.1", 9123)


def test_unknown_transport_is_rejected(monkeypatch):
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "sse")
    with pytest.raises(ValueError, match="GARMIN_MCP_TRANSPORT"):
        load_settings()


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5"])
def test_http_refuses_non_loopback_host_without_auth(monkeypatch, host):
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "http")
    monkeypatch.setenv("GARMIN_MCP_HOST", host)
    with pytest.raises(ValueError, match="loopback"):
        load_settings()


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def http_url(tmp_path, monkeypatch):
    """A real HTTP server in a background thread, with one stored run."""
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    server = build_test_server()
    factory = sessionmaker(make_engine(f"sqlite:///{tmp_path / 'garmin_mcp.db'}"))
    uid = current_user_id(factory)
    t = datetime(2026, 11, 13, 18, 0)
    with factory() as orm:
        orm.add(Session(user_id=uid, garmin_activity_id=101, name="3x1.5k", activity_type="running",
                        start_time_local=t, start_time_gmt=t.replace(tzinfo=timezone.utc),
                        distance_m=5000, duration_s=1500, laps=[], metrics={}))
        orm.commit()

    port = _free_port()
    config = uvicorn.Config(server.streamable_http_app(host="127.0.0.1"), host="127.0.0.1",
                            port=port, log_level="warning")
    web = uvicorn.Server(config)
    thread = threading.Thread(target=web.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not web.started:
        assert time.monotonic() < deadline, "HTTP server did not start"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    web.should_exit = True
    thread.join(timeout=5)


def test_tools_work_over_http(http_url):
    async def session():
        async with Client(http_url) as client:
            tools = await client.list_tools()
            run = await client.call_tool("get_session", {"run_id": "1"})
            return {t.name for t in tools.tools}, run

    names, run = asyncio.run(session())
    assert len(names) == 15 and "push_workout" in names
    assert not run.is_error
    data = run.structured_content or json.loads(run.content[0].text)
    assert data["session"]["name"] == "3x1.5k"


def test_local_server_logs_tool_arguments_for_debugging(tmp_path, monkeypatch, caplog):
    import asyncio

    from mcp import Client

    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    server = build_test_server()

    async def go():
        async with Client(server) as client:
            await client.call_tool("save_note", {"type": "goal", "text": "sub-90 half"})

    with caplog.at_level("INFO", logger="garmin_mcp.calls"):
        asyncio.run(go())
    assert "tools/call save_note" in caplog.text and "sub-90 half" in caplog.text
