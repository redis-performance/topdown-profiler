"""Smoke test of the built wheel, as a user installs it.

Run with the interpreter of a clean environment that holds only the wheel and
what pip resolved for it (no Poetry, no dev group):

    python -m venv /tmp/wheel-env
    /tmp/wheel-env/bin/pip install "dist/topdown_profiler-X.Y.Z-py3-none-any.whl[postgresql]"
    /tmp/wheel-env/bin/python tests/smoke/installed_wheel.py

It checks the published dependency metadata and starts `topdown mcp-serve`
over stdio against the backend named by TOPDOWN_BACKEND / TOPDOWN_DSN.
The project's own tests run from the Poetry environment, which hides a wheel
whose metadata lets pip resolve a dependency set the code cannot import.
"""

from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import tempfile
from importlib.metadata import requires, version
from pathlib import Path

TIMEOUT_SECONDS = 60


def fail(message: str) -> None:
    print(f"FAIL: {message}", file=sys.stderr)
    sys.exit(1)


def check_metadata() -> None:
    declared = requires("topdown-profiler") or []
    mcp = [r for r in declared if r.replace(" ", "").startswith("mcp[cli]")]
    if not mcp or "<2" not in mcp[0].replace(" ", ""):
        fail(f"mcp is not capped below 2 in the wheel metadata: {mcp or declared}")
    for extra, package in (("postgresql", "psycopg"), ("oauth", "pyjwt"), ("oauth", "cryptography")):
        if not any(r.lower().startswith(package) and f'extra == "{extra}"' in r for r in declared):
            fail(f"extra '{extra}' does not install {package}: {declared}")
    print(f"metadata ok: topdown-profiler {version('topdown-profiler')}, {mcp[0]}")


class Server:
    def __init__(self, env: dict[str, str]) -> None:
        topdown = Path(sys.executable).parent / "topdown"
        if not topdown.exists():
            fail(f"console script not installed next to the interpreter: {topdown}")
        self.proc = subprocess.Popen(
            [str(topdown), "mcp-serve"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )

    def send(self, message: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def reply(self, request_id: int) -> dict:
        assert self.proc.stdout is not None
        for _ in range(TIMEOUT_SECONDS):
            if select.select([self.proc.stdout], [], [], 1)[0]:
                line = self.proc.stdout.readline()
                if not line:
                    break
                message = json.loads(line)
                if message.get("id") == request_id:
                    return message
            elif self.proc.poll() is not None:
                break
        stderr = self.proc.stderr.read()[-2000:] if self.proc.poll() is not None and self.proc.stderr else ""
        self.close()
        fail(f"no reply to request {request_id} from `topdown mcp-serve`\n{stderr}")
        raise AssertionError  # unreachable

    def close(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()


def check_server() -> None:
    backend = os.environ.get("TOPDOWN_BACKEND", "sqlite")
    env = dict(os.environ)
    with tempfile.TemporaryDirectory() as tmp:
        if backend == "sqlite":
            env["TOPDOWN_DB_PATH"] = str(Path(tmp) / "smoke.db")
        server = Server(env)
        try:
            server.send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "wheel-smoke", "version": "0"},
                    },
                }
            )
            server.reply(1)
            server.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            server.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            tools = [tool["name"] for tool in server.reply(2)["result"]["tools"]]
            if "list_profiling_runs" not in tools:
                fail(f"list_profiling_runs is not exposed: {tools}")
            server.send(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "list_profiling_runs", "arguments": {}},
                }
            )
            result = server.reply(3)["result"]
            if result.get("isError"):
                fail(f"list_profiling_runs failed on {backend}: {result.get('content')}")
        finally:
            server.close()
    print(f"mcp-serve ok on {backend}: {len(tools)} tools, list_profiling_runs answered")


if __name__ == "__main__":
    check_metadata()
    check_server()
