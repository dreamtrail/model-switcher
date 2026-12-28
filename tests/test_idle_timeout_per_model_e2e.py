"""Real-process run of the per-model ``idle_timeout`` key (P-20261228-04).

Small real HTTP servers are started through the real config loader, process
start/stop, health checks, Swapper, proxy and control API; nothing is faked.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import yaml

from src.config import load_config
from src.control import CONTROL_HEADER
from src.swapper import Swapper
from tests.test_variants_e2e import SERVER

HEADERS = {CONTROL_HEADER: "1"}
WAIT = 15  # upper bound for conditions that normally hold in 1-2 s

# The shared fake server, plus: a chat with "hold" waits for that file.
HOLD_SERVER = SERVER.replace(
    '        self._send({"served_by"',
    '        while data.get("hold") and not os.path.exists(data["hold"]):\n'
    '            time.sleep(0.02)\n'
    '        self._send({"served_by"',
).replace("import argparse,", "import time, argparse,")


@asynccontextmanager
async def _stack(tmp_path: Path, entries: dict, **swapper_kwargs):
    """Swapper and client for ``entries`` (name -> extra launch keys; a
    ``variant`` key puts the launch under that variant name)."""
    events = tmp_path / "events"
    server_file = tmp_path / "server.py"
    server_file.write_text(HOLD_SERVER)
    data = {}
    for name, extra in entries.items():
        extra = dict(extra)
        variant = extra.pop("variant", None)
        launch = {
            "cmd": shlex.join([
                sys.executable, str(server_file), "--name", name,
                "--events", str(events), "--port",
            ]) + " ${PORT}",
            **extra,
        }
        data[name] = launch if variant is None else {
            "variants": {variant: launch}
        }
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(data, sort_keys=False))
    swapper = Swapper(load_config(config), timeout=30, **swapper_kwargs)
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", swapper.handle_request)
    server = TestServer(app)
    await server.start_server()

    async def chat(model, **extra):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [], **extra},
        )
        return response.status, await response.json()

    async def start_engine(model):
        response = await client.put(
            f"/api/v1/control/engines/{model}", headers=HEADERS
        )
        assert response.status == 200, await response.json()

    async def running():
        response = await client.get("/api/v1/control/state")
        state = await response.json()
        assert response.status == 200, state
        return [e["model"] for e in state["engines"]]

    async def wait_running(expected):
        async with asyncio.timeout(WAIT):
            while await running() != expected:
                await asyncio.sleep(0.02)

    try:
        async with TestClient(server) as client:
            yield SimpleNamespace(
                swapper=swapper, chat=chat, start_engine=start_engine,
                running=running, wait_running=wait_running,
                events=lambda: events.read_text().splitlines(),
            )
    finally:
        await server.close()
        await swapper.shutdown()


async def test_only_the_model_with_its_own_timeout_unloads(tmp_path):
    """Shared 0: the occasional engine stops by itself, the main one stays."""
    entries = {"main": {}, "occasional": {"idle_timeout": 1}}
    async with _stack(
        tmp_path, entries, idle_timeout=0, multi_engine=True
    ) as stack:
        await stack.start_engine("main")
        await stack.start_engine("occasional")
        for name in entries:
            assert (await stack.chat(name))[0] == 200

        await stack.wait_running(["main"])

        assert stack.events()[-1] == "stop occasional"
        assert stack.swapper._engine_slot("main").idle_task is None
        status, body = await stack.chat("main")
        assert (status, body["served_by"]) == (200, "main")
        # Another engine runs, so a request does not start it again.
        status, body = await stack.chat("occasional")
        assert (status, body["error"]["code"]) == (409, "engine_not_running")


async def test_zero_keeps_a_model_loaded_despite_a_shared_timeout(tmp_path):
    entries = {"main": {"idle_timeout": 0}, "other": {}}
    async with _stack(
        tmp_path, entries, idle_timeout=0.5, multi_engine=True
    ) as stack:
        # main starts first, so it has been idle longer than other.
        await stack.start_engine("main")
        await stack.start_engine("other")

        await stack.wait_running(["main"])

        assert stack.events()[-1] == "stop other"
        assert stack.swapper._engine_slot("main").idle_task is None
        status, body = await stack.chat("main")
        assert (status, body["served_by"]) == (200, "main")
        assert "stop main" not in stack.events()


async def test_single_mode_uses_the_running_models_value(tmp_path):
    entries = {
        "short": {"variant": "v", "idle_timeout": 1},
        "never": {"idle_timeout": 0},
    }
    async with _stack(tmp_path, entries, idle_timeout=0) as stack:
        assert (await stack.chat("short"))[0] == 200
        await stack.wait_running([])
        assert stack.events() == ["launch short", "stop short"]

        # With a shared timeout, a model value of 0 still wins.
        assert stack.swapper.control_apply_settings(
            automatic_switch=False, quick_switch=False,
            idle_timeout_seconds=0.2,
        ) == "success"
        assert (await stack.chat("never"))[0] == 200
        assert stack.swapper._idle_task is None
        assert await stack.running() == ["never"]


async def test_in_flight_request_blocks_the_models_own_timeout(tmp_path):
    entries = {"busy": {"idle_timeout": 1}, "quiet": {"idle_timeout": 1}}
    release = tmp_path / "release"
    async with _stack(
        tmp_path, entries, idle_timeout=0, multi_engine=True
    ) as stack:
        # The held request itself loads busy, so busy is never idle first.
        held = asyncio.create_task(stack.chat("busy", hold=str(release)))
        try:
            async with asyncio.timeout(WAIT):
                while not (
                    (slot := stack.swapper._engine_slot("busy"))
                    and slot.healthy and slot.active_requests
                ):
                    await asyncio.sleep(0.01)
            # quiet's countdown starts after busy's request did, so once
            # quiet is gone, busy has been held past the same timeout.
            await stack.start_engine("quiet")
            await stack.wait_running(["busy"])
            assert not held.done()
        finally:
            release.touch()
        status, body = await held
        assert (status, body["served_by"]) == (200, "busy")
        # Its own countdown starts when the request ends.
        await stack.wait_running([])
        assert stack.events()[-2:] == ["stop quiet", "stop busy"]
