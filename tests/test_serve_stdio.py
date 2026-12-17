"""`beherouter serve`, as a real process, calling a tool on an `mcp-stdio` surface.

The in-process tests build the gateway app and serve it in ONE event loop, so they
cannot see a fault in how `serve` itself wires the two together. Up to 0.2.8 it
built the app in one `asyncio.run` and served it from uvicorn's loop: the stdio
child attached at boot belonged to a loop that was closed before the first request,
so the first call either hung (the dead loop's cancelled connect task re-raised its
CancelledError into the request) or, with other anyio releases, silently respawned
the child. This test drives the real command over HTTP and fails on both: on a hang
by its timeout, on a respawn by the spawn count.
"""

import asyncio
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
from fastmcp import Client

SERVER = Path(__file__).parent / "fixtures" / "generic_mcp.py"
BEHEROUTER = Path(sys.executable).parent / "beherouter"
TOKEN = "serve-stdio-test-token"
# Generous for slow CI: a passing run takes a few seconds; only a broken one waits.
START_S = 60.0
CALL_S = 30.0


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_healthy(proc: subprocess.Popen, port: int) -> dict:
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        assert proc.poll() is None, f"serve exited early with {proc.returncode}"
        try:
            body = httpx.get(f"http://127.0.0.1:{port}/healthz", timeout=1).json()
            if body.get("surfaces"):
                return body
        except httpx.HTTPError:
            pass
        time.sleep(0.1)
    raise AssertionError("serve did not answer /healthz in time")


async def _call(port: int) -> dict:
    url = f"http://127.0.0.1:{port}/notes/mcp"
    async with Client(url, auth=TOKEN) as client:
        result = await asyncio.wait_for(
            client.call_tool("search_notes", {"query": "loops"}), CALL_S
        )
    return result.structured_content


def test_serve_calls_a_tool_on_a_kept_alive_stdio_surface(tmp_path):
    spawns = tmp_path / "spawns.log"
    registry = tmp_path / "registry.toml"
    cmd = shlex.join([sys.executable, str(SERVER), "stdio", str(spawns)])
    registry.write_text(
        "[notes]\n"
        'plugin = "mcp-stdio"\n'
        'pinned = ["search_notes", "whoami"]\n'
        'probe = "whoami"\n'
        "  [notes.config]\n"
        f"  cmd = {json.dumps(cmd)}\n"  # a JSON string is a valid TOML basic string
    )
    port = _free_port()
    env = {
        **os.environ,
        "BEHEROUTER_GATEWAY_TOKEN": TOKEN,
        "BEHEROUTER_REGISTRY": str(registry),
    }
    proc = subprocess.Popen(
        [str(BEHEROUTER), "serve", "--host", "127.0.0.1", "--port", str(port)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_healthy(proc, port)["status"] == "ok"
        try:
            body = asyncio.run(_call(port))
        except TimeoutError:
            raise AssertionError(
                f"tools/call through `serve` hung for {CALL_S}s on an mcp-stdio surface"
            ) from None
        assert body == {"result": {"hits": ["note about loops"]}}
        # One child for the gateway's life: the one attached at boot serves the
        # call. Two means the boot-time child died with the loop that made it.
        assert len(spawns.read_text().split()) == 1
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:  # pragma: no cover - only on a wedged gateway
            proc.kill()
            proc.wait()
