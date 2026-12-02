"""Tool profiles, run export/import tools, tenant header and HTTP host checks."""

import json
import socket
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from topdown import mcp_server as server
from topdown.storage.sqlite_backend import SQLiteBackend

from tests.conftest import INTEL_RUN_A, load_intel_runs

HOSTED = {
    "import_topdown_run",
    "list_profiling_runs",
    "query_bottlenecks",
    "query_by_bottleneck",
    "get_funnel",
    "compare_funnel",
    "compare_runs",
    "compare_by_labels",
    "explain_metric",
}
FULL = HOSTED | {
    "collect_topdown",
    "export_topdown_run",
    "stax_doctor",
    "import_stax_result",
    "collect_stax_profile",
    "query_stax_result",
    "get_stax_hotspots",
    "get_stax_thread_waits",
    "get_stax_target_spans",
    "apple_doctor",
    "import_apple_result",
    "collect_apple_profile",
    "query_apple_result",
    "get_apple_hotspots",
    "collect_apple_gpu_profile",
    "profile_apple_gpu_trace",
    "get_apple_gpu_report",
}


@pytest.fixture
def env(monkeypatch, tmp_path):
    for name in ("TOPDOWN_MCP_PROFILE", "TOPDOWN_MCP_TENANT_HEADER", "TOPDOWN_MCP_ALLOWED_HOSTS",
                 "TOPDOWN_MCP_ALLOWED_ORIGINS", "TOPDOWN_BACKEND", "TOPDOWN_DSN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TOPDOWN_AUTH_MODE", "none")
    monkeypatch.setenv("TOPDOWN_DB_PATH", str(tmp_path / "server.db"))
    return monkeypatch


def _exported(tmp_path, run_id=INTEL_RUN_A):
    from topdown.transfer import export_run

    db = SQLiteBackend(tmp_path / "laptop.db")
    db.initialize()
    load_intel_runs(db)
    try:
        return export_run(db, run_id)
    finally:
        db.close()


def _result(response):
    content = response[0] if isinstance(response, tuple) else response
    return json.loads(content[0].text)


@pytest.mark.asyncio
async def test_hosted_profile_registers_exactly_the_safe_tools(env):
    target = server.build_server("hosted")
    assert {tool.name for tool in await target.list_tools()} == HOSTED
    assert set(server.HOSTED_TOOLS) == HOSTED
    # Excluded tools are not merely hidden: calling one fails.
    with pytest.raises(Exception, match="Unknown tool"):
        await target.call_tool("collect_topdown", {"process_name": "x"})


@pytest.mark.asyncio
async def test_full_profile_is_the_default_and_adds_transfer_tools(env):
    assert server.mcp_profile() == "full"
    target = server.build_server(server.mcp_profile())
    assert {tool.name for tool in await target.list_tools()} == FULL
    assert {tool.name for tool in await server.mcp.list_tools()} == FULL


def test_unknown_profile_fails_at_start_up(env):
    from typer.testing import CliRunner

    from topdown.cli import app

    env.setenv("TOPDOWN_MCP_PROFILE", "public")
    with pytest.raises(ValueError, match="TOPDOWN_MCP_PROFILE must be one of full, hosted"):
        server.run_server(transport="http", port=1)
    result = CliRunner().invoke(app, ["mcp-serve", "--transport", "http"])
    assert result.exit_code == 2 and "TOPDOWN_MCP_PROFILE" in result.output


@pytest.mark.parametrize("name, value", [
    ("TOPDOWN_MCP_TENANT_HEADER", "X_Tenant"),
    ("TOPDOWN_MCP_TENANT_HEADER", "X-Tenant: a"),
    ("TOPDOWN_MCP_ALLOWED_HOSTS", "good.example.org,bad host"),
    ("TOPDOWN_MCP_ALLOWED_ORIGINS", "topdown.example.org"),
])
def test_invalid_server_settings_fail_at_start_up(env, name, value):
    env.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        server.check_server_settings()


def test_hosted_instructions_do_not_advertise_collection(env):
    hosted = server.build_server("hosted").instructions
    assert "collect" not in hosted.replace("collected", "")
    assert "import_topdown_run" in hosted
    assert "collect_topdown" not in hosted


def test_transport_security_extends_loopback_defaults(env):
    assert server.transport_security_settings("127.0.0.1") is None
    env.setenv("TOPDOWN_MCP_ALLOWED_HOSTS", " topdown.example.org , topdown.example.org:443 ")
    env.setenv("TOPDOWN_MCP_ALLOWED_ORIGINS", "https://topdown.example.org")
    settings = server.transport_security_settings("127.0.0.1")
    assert settings.enable_dns_rebinding_protection
    assert settings.allowed_hosts[-2:] == ["topdown.example.org", "topdown.example.org:443"]
    assert "127.0.0.1:*" in settings.allowed_hosts
    assert settings.allowed_origins[-1] == "https://topdown.example.org"
    assert server.build_server("hosted", host="127.0.0.1").settings.transport_security == settings


@pytest.mark.asyncio
async def test_export_and_import_tools(env, tmp_path):
    document = _exported(tmp_path)
    first = _result(await server.mcp.call_tool("import_topdown_run", {"run": document}))
    assert first["duplicate"] is False and first["samples"] == 6
    again = _result(await server.mcp.call_tool("import_topdown_run", {"run": document}))
    assert again["duplicate"] is True and again["run_id"] == first["run_id"]

    exported = _result(await server.mcp.call_tool("export_topdown_run", {"run_id": first["run_id"]}))
    assert exported["samples"] == document["samples"]
    assert exported["run"]["labels"]["source_run_id"] == INTEL_RUN_A

    missing = _result(await server.mcp.call_tool("export_topdown_run", {"run_id": "missing"}))
    assert missing == {"error": "Run 'missing' not found"}
    invalid = _result(await server.mcp.call_tool("import_topdown_run", {"run": {"format": "x"}}))
    assert invalid["error"].startswith("Invalid topdown-run document")


@pytest.mark.asyncio
async def test_storage_failure_is_a_clean_error(env, tmp_path):
    env.setenv("TOPDOWN_BACKEND", "postgresql")
    env.delenv("TOPDOWN_DSN", raising=False)
    result = _result(await server.mcp.call_tool("import_topdown_run", {"run": _exported(tmp_path)}))
    assert result == {"error": "Import failed: the server's storage is unavailable."}


def _ctx(headers):
    from starlette.requests import Request

    raw = [(k.lower().encode(), v.encode()) for k, v in headers]
    request = Request({"type": "http", "method": "POST", "path": "/mcp", "headers": raw})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


def test_tenant_labels_from_header(env):
    assert server._tenant_labels(None) == {}
    env.setenv("TOPDOWN_MCP_TENANT_HEADER", "X-Topdown-Tenant")
    assert server._tenant_labels(_ctx([("x-topdown-tenant", "team-a")])) == {"tenant": "team-a"}
    # Header names are case-insensitive.
    assert server._tenant_labels(_ctx([("X-TOPDOWN-TENANT", "team-b")])) == {"tenant": "team-b"}
    for headers in ([], [("X-Topdown-Tenant", "")], [("X-Topdown-Tenant", "Team-A")],
                    [("X-Topdown-Tenant", "a" * 33)], [("X-Topdown-Tenant", "9lives")],
                    [("X-Topdown-Tenant", "team-a"), ("X-Topdown-Tenant", "team-b")]):
        with pytest.raises(ValueError, match="Import refused"):
            server._tenant_labels(_ctx(headers))
    with pytest.raises(ValueError, match="Import refused"):
        server._tenant_labels(None)
    with pytest.raises(ValueError, match="Import refused"):
        server._tenant_labels(SimpleNamespace(request_context=SimpleNamespace(request=None)))


@pytest.mark.asyncio
async def test_tenant_mode_refuses_imports_without_http_request(env, tmp_path):
    env.setenv("TOPDOWN_MCP_TENANT_HEADER", "X-Topdown-Tenant")
    result = _result(await server.mcp.call_tool("import_topdown_run", {"run": _exported(tmp_path)}))
    assert result["error"].startswith("Import refused")
    db = SQLiteBackend(tmp_path / "server.db")
    db.initialize()
    assert db.list_runs() == []
    db.close()


@contextmanager
def _http_server(target):
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(target.streamable_http_app(), log_level="warning", lifespan="on")
    instance = uvicorn.Server(config)
    thread = threading.Thread(target=instance.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not instance.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.02)
    try:
        yield port
    finally:
        instance.should_exit = True
        thread.join(10)
        sock.close()


INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
              "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                         "clientInfo": {"name": "test", "version": "0"}}}
MCP_HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}


def _post(port, host_header, extra=None):
    import httpx

    headers = {**MCP_HEADERS, "Host": host_header, **(extra or {})}
    return httpx.post(f"http://127.0.0.1:{port}/mcp", headers=headers, json=INITIALIZE, timeout=10)


def test_http_host_checks(env):
    with _http_server(server.build_server("hosted", host="127.0.0.1")) as port:
        assert _post(port, f"127.0.0.1:{port}").status_code == 200
        assert _post(port, "topdown.example.org").status_code == 421
        assert _post(port, f"127.0.0.1:{port}", {"Origin": "https://topdown.example.org"}).status_code == 403

    env.setenv("TOPDOWN_MCP_ALLOWED_HOSTS", "topdown.example.org")
    env.setenv("TOPDOWN_MCP_ALLOWED_ORIGINS", "https://topdown.example.org")
    with _http_server(server.build_server("hosted", host="127.0.0.1")) as port:
        assert _post(port, "topdown.example.org").status_code == 200
        assert _post(port, "topdown.example.org", {"Origin": "https://topdown.example.org"}).status_code == 200
        assert _post(port, f"127.0.0.1:{port}").status_code == 200
        assert _post(port, "evil.example.net").status_code == 421


@pytest.mark.asyncio
async def test_hosted_http_end_to_end_with_tenant_header(env, tmp_path):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client

    env.setenv("TOPDOWN_MCP_TENANT_HEADER", "X-Topdown-Tenant")
    document = _exported(tmp_path)

    async def call(port, tenant, name, arguments):
        headers = {"X-Topdown-Tenant": tenant} if tenant is not None else None
        async with streamablehttp_client(f"http://127.0.0.1:{port}/mcp", headers=headers) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                if name is None:
                    return {tool.name for tool in (await session.list_tools()).tools}
                return (await session.call_tool(name, arguments)).content[0].text

    with _http_server(server.build_server("hosted", host="127.0.0.1")) as port:
        assert await call(port, "team-a", None, None) == HOSTED
        a = json.loads(await call(port, "team-a", "import_topdown_run", {"run": document}))
        assert a["duplicate"] is False and a["labels"]["tenant"] == "team-a"
        a2 = json.loads(await call(port, "team-a", "import_topdown_run", {"run": document}))
        assert a2["duplicate"] is True and a2["run_id"] == a["run_id"]
        b = json.loads(await call(port, "team-b", "import_topdown_run", {"run": document}))
        assert b["duplicate"] is False and b["run_id"] != a["run_id"] and b["labels"]["tenant"] == "team-b"
        refused = json.loads(await call(port, None, "import_topdown_run", {"run": document}))
        assert refused["error"].startswith("Import refused")
        invalid = json.loads(await call(port, "Team A", "import_topdown_run", {"run": document}))
        assert invalid["error"].startswith("Import refused")

        listed = await call(port, "team-b", "list_profiling_runs", {"last_hours": 1})
        assert a["run_id"] in listed and b["run_id"] in listed  # reads are not tenant-restricted
        bottlenecks = await call(port, "team-a", "query_bottlenecks", {"labels": {"tenant": "team-a"}})
        assert a["run_id"] in bottlenecks and "Core_Bound" in bottlenecks
