"""Settings and protections for running on Railway."""

import pytest
from starlette.requests import Request
from starlette.testclient import TestClient

from conftest import build_test_server
from garmin_mcp.auth.forms import client_ip
from garmin_mcp.server import transport_security
from garmin_mcp.shared.config import load_settings
from garmin_mcp.shared.crypto import new_key

PUBLIC = "https://garmin.example.com"


def request(headers: dict, client=("10.0.0.5", 1234)) -> Request:
    return Request({"type": "http", "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
                    "client": client})


def test_real_ip_header_is_only_trusted_behind_the_proxy():
    spoofed = request({"X-Real-IP": "1.2.3.4"})
    assert client_ip(spoofed) == "10.0.0.5"  # self-hosted: anyone can send that header
    assert client_ip(spoofed, trust_proxy=True) == "1.2.3.4"  # Railway sets it
    assert client_ip(request({}), trust_proxy=True) == "10.0.0.5"


def public_env(monkeypatch, tmp_path, **extra):
    env = {"GARMIN_MCP_HOME": str(tmp_path), "GARMIN_MCP_TRANSPORT": "http", "GARMIN_MCP_HOST": "0.0.0.0",
           "GARMIN_MCP_PUBLIC_URL": PUBLIC, "GARMIN_MCP_TOKEN_KEY": new_key(), **extra}
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_railway_database_url_is_used_with_the_driver_named(monkeypatch, tmp_path):
    public_env(monkeypatch, tmp_path, DATABASE_URL="postgresql://u:p@postgres.railway.internal:5432/railway",
               GARMIN_MCP_TRUST_PROXY="true")
    s = load_settings()
    assert s.database_url == "postgresql+psycopg://u:p@postgres.railway.internal:5432/railway"
    assert s.trust_proxy and s.auth_enabled
    monkeypatch.setenv("GARMIN_MCP_DB_URL", "sqlite:///other.db")
    assert load_settings().database_url == "sqlite:///other.db"


def test_a_public_server_needs_the_token_key(monkeypatch, tmp_path):
    public_env(monkeypatch, tmp_path)
    monkeypatch.delenv("GARMIN_MCP_TOKEN_KEY")
    with pytest.raises(ValueError, match="GARMIN_MCP_TOKEN_KEY"):
        load_settings()


def test_public_server_only_accepts_its_own_hostname(monkeypatch, tmp_path):
    public_env(monkeypatch, tmp_path)
    security = transport_security(load_settings())
    assert security.enable_dns_rebinding_protection
    assert security.allowed_hosts == ["garmin.example.com"]
    assert PUBLIC in security.allowed_origins


def test_health_check_and_login_required(monkeypatch, tmp_path):
    public_env(monkeypatch, tmp_path)
    settings = load_settings()
    app = build_test_server(settings).streamable_http_app(transport_security=transport_security(settings))
    with TestClient(app, base_url=PUBLIC) as client:
        assert client.get("/health").text == "ok"
        r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert r.status_code == 401


def test_local_server_has_no_extra_host_rules(monkeypatch, tmp_path):
    monkeypatch.setenv("GARMIN_MCP_HOME", str(tmp_path))
    monkeypatch.setenv("GARMIN_MCP_TRANSPORT", "http")
    assert transport_security(load_settings()) is None  # the SDK's own localhost rules apply


def test_listening_on_ipv6_also_accepts_ipv4(monkeypatch, tmp_path):
    import socket
    import threading
    import time

    import httpx

    from garmin_mcp.server import http_server

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    public_env(monkeypatch, tmp_path, GARMIN_MCP_HOST="::", PORT=str(port),
               GARMIN_MCP_PUBLIC_URL=f"http://localhost:{port}")
    settings = load_settings()
    web, sockets = http_server(build_test_server(settings), settings)
    thread = threading.Thread(target=web.run, kwargs={"sockets": sockets}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not web.started:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    try:
        assert httpx.get(f"http://127.0.0.1:{port}/health").text == "ok"  # IPv4
        assert httpx.get(f"http://[::1]:{port}/health").text == "ok"  # IPv6
    finally:
        web.should_exit = True
        thread.join(5)
