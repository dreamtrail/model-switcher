"""Real-process run of multi-engine mode (P-20261220-04).

Two models run small real HTTP servers at the same time, each with its own
shutdown hook. The run goes through the real config loader, port
rewriting, process start/stop, health checks, Swapper, proxy and control
API; nothing is faked.
"""

from __future__ import annotations

from pathlib import Path
import shlex
import sys

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import yaml

from src.config import load_config
from src.control import CONTROL_HEADER
from src.swapper import Swapper
from tests.test_variants_e2e import SERVER, _hook

HEADERS = {CONTROL_HEADER: "1"}


def _write_config(tmp_path: Path) -> tuple[Path, Path]:
    events = tmp_path / "events"
    server = tmp_path / "server.py"
    server.write_text(SERVER)
    script = tmp_path / "run-model.sh"
    script.write_text(
        "#!/bin/sh\n"
        f"exec {shlex.quote(sys.executable)} {shlex.quote(str(server))} "
        f"--port 8000 --events {shlex.quote(str(events))} \"$@\"\n"
    )
    script.chmod(0o755)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump({
        name: {
            "cmd": f"{script} --name {name}",
            "shutdown_cmd": _hook(events, name),
        }
        for name in ("alpha", "beta")
    }, sort_keys=False))
    return config, events


async def test_two_engines_run_side_by_side(tmp_path, monkeypatch):
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    config_path, events = _write_config(tmp_path)
    swapper = Swapper(
        load_config(config_path), timeout=30, idle_timeout=0,
        multi_engine=True,
    )
    ports = {
        model_id: mc.port for model_id, mc in swapper.config.models.items()
    }
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", swapper.handle_request)
    server = TestServer(app)
    await server.start_server()

    async def chat(client, model):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": []},
        )
        return response.status, await response.json()

    try:
        async with TestClient(server) as client:
            for name in ("alpha", "beta"):
                response = await client.put(
                    f"/api/v1/control/engines/{name}", headers=HEADERS
                )
                state = await response.json()
                assert response.status == 200, state
            assert [
                (e["model"], e["lifecycle"]) for e in state["engines"]
            ] == [("alpha", "ready"), ("beta", "ready")]

            for name in ("alpha", "beta"):
                assert await chat(client, name) == (200, {
                    "served_by": name, "model": name, "port": ports[name],
                })

            response = await client.delete(
                "/api/v1/control/engines/alpha", headers=HEADERS
            )
            state = await response.json()
            assert response.status == 200, state
            assert [e["model"] for e in state["engines"]] == ["beta"]

            assert await chat(client, "beta") == (200, {
                "served_by": "beta", "model": "beta", "port": ports["beta"],
            })
            status, body = await chat(client, "alpha")
            assert status == 409
            assert body["error"]["code"] == "engine_not_running"

            # Start alpha again so shutdown has two engines to stop.
            response = await client.put(
                "/api/v1/control/engines/alpha", headers=HEADERS
            )
            assert response.status == 200
    finally:
        await server.close()
        await swapper.shutdown()

    lines = events.read_text().splitlines()
    assert lines[:5] == [
        "launch alpha", "launch beta", "hook alpha", "stop alpha",
        "launch alpha",
    ]
    # Shutdown stopped both; each hook ran once, before its local stop.
    tail = lines[5:]
    assert sorted(tail) == sorted([
        "hook alpha", "stop alpha", "hook beta", "stop beta",
    ])
    for name in ("alpha", "beta"):
        assert tail.index(f"hook {name}") < tail.index(f"stop {name}")


async def test_reload_keeps_running_engines_on_old_settings(
    tmp_path, monkeypatch
):
    """P-20261220-05: reload with two real engines, one changed and one
    removed; both keep serving until stopped, the next start is new."""
    monkeypatch.delenv("PYTHONUNBUFFERED", raising=False)
    config_path, events = _write_config(tmp_path)
    swapper = Swapper(
        load_config(config_path), timeout=30, idle_timeout=0,
        multi_engine=True,
    )
    swapper.config_path = config_path
    old_ports = {
        model_id: mc.port for model_id, mc in swapper.config.models.items()
    }
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", swapper.handle_request)
    server = TestServer(app)
    await server.start_server()

    async def chat(client, model):
        response = await client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": []},
        )
        return response.status, await response.json()

    try:
        async with TestClient(server) as client:
            for name in ("alpha", "beta"):
                response = await client.put(
                    f"/api/v1/control/engines/{name}", headers=HEADERS
                )
                assert response.status == 200, await response.json()
            data = yaml.safe_load(config_path.read_text())
            data["alpha"]["cmd"] = data["alpha"]["cmd"].replace(
                "--name alpha", "--name alpha-new"
            )
            del data["beta"]
            config_path.write_text(yaml.safe_dump(data, sort_keys=False))

            response = await client.post(
                "/api/v1/control/reload", headers=HEADERS
            )
            body = await response.json()
            assert response.status == 200, body
            assert body["reload"]["running_changed_models"] == [
                "alpha", "beta",
            ]
            assert [e["model"] for e in body["engines"]] == ["alpha", "beta"]
            new_port = swapper.config.models["alpha"].port
            assert new_port not in old_ports.values()

            assert await chat(client, "alpha") == (200, {
                "served_by": "alpha", "model": "alpha",
                "port": old_ports["alpha"],
            })
            assert (await chat(client, "beta"))[0] == 404

            for name in ("beta", "alpha"):
                response = await client.delete(
                    f"/api/v1/control/engines/{name}", headers=HEADERS
                )
                assert response.status == 200, await response.json()
            response = await client.put(
                "/api/v1/control/engines/alpha", headers=HEADERS
            )
            assert response.status == 200, await response.json()
            assert await chat(client, "alpha") == (200, {
                "served_by": "alpha-new", "model": "alpha",
                "port": new_port,
            })
    finally:
        await server.close()
        await swapper.shutdown()

    lines = events.read_text().splitlines()
    assert lines == [
        "launch alpha", "launch beta", "hook beta", "stop beta",
        "hook alpha", "stop alpha", "launch alpha-new", "hook alpha",
        "stop alpha-new",
    ]
