"""Multi-engine mode (--multi-engine, P-20261220-04).

Rules from artifacts/P-20261220-04/plan.md through the real Swapper,
control API and request routing; process start, readiness, stop and the
upstream proxy are faked so tests can hold each step. The real-process run
lives in tests/test_multi_engine_e2e.py.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient
import pytest

from src.cli import parse_args
from src.config import Config, ModelConfig, VariantGroup
from src.control import CONTROL_HEADER
from src.process_manager import ProcessHandle
from src.swapper import Swapper
from src.variant_state import VariantStateStore
from tests.quick_switch_helpers import FakeProcess, eventually, make_server

HEADERS = {CONTROL_HEADER: "1"}
PORTS = {"a": 1001, "b": 1002, "qwen@text": 1003, "qwen@vision": 1004}
REPO = Path(__file__).resolve().parent.parent


def _config() -> Config:
    config = Config(models={
        model_id: ModelConfig(
            name=model_id, cmd=f"serve-{model_id}", port=port
        )
        for model_id, port in PORTS.items()
    })
    config.variants["qwen"] = VariantGroup(
        variants=["text", "vision"], default="text", active="text"
    )
    return config


@asynccontextmanager
async def _stack(monkeypatch, *, idle_timeout: float = 0, **kwargs):
    """Multi-engine Swapper + HTTP client over fake processes.

    ``ready_gates`` / ``stop_gates`` / ``proxy_gates`` (model id ->
    asyncio.Event) hold that step until set; ``fail`` lists ids whose start
    raises. ``events`` records ("start"|"stop"|"stop-enter", id).
    """
    import src.swapper as module

    events: list[tuple[str, str]] = []
    ready_gates: dict[str, asyncio.Event] = {}
    stop_gates: dict[str, asyncio.Event] = {}
    proxy_gates: dict[str, asyncio.Event] = {}
    fail: set[str] = set()
    by_port = {port: model_id for model_id, port in PORTS.items()}

    async def start(model, cmd, port, **_kwargs):
        events.append(("start", model))
        if model in fail:
            raise OSError("exec failed")
        return ProcessHandle(model, port, FakeProcess(len(events)))

    async def ready(port, **_kwargs):
        gate = ready_gates.get(by_port[port])
        if gate is not None:
            await gate.wait()

    async def stop(handle):
        events.append(("stop-enter", handle.model_name))
        gate = stop_gates.get(handle.model_name)
        if gate is not None:
            await gate.wait()
        handle.process.returncode = 0
        events.append(("stop", handle.model_name))

    async def proxy(request, upstream, body, **_kwargs):
        model_id = by_port[int(upstream.rsplit(":", 1)[1])]
        gate = proxy_gates.get(model_id)
        if gate is not None:
            await gate.wait()
        return web.json_response({"served_by": model_id})

    monkeypatch.setattr(module, "start_process", start)
    monkeypatch.setattr(module, "wait_for_ready", ready)
    monkeypatch.setattr(module, "stop_process", stop)
    monkeypatch.setattr(module, "proxy_request", proxy)
    swapper = Swapper(
        _config(), idle_timeout=idle_timeout, multi_engine=True, **kwargs
    )
    server = await make_server(swapper)
    try:
        async with TestClient(server) as client:
            yield SimpleNamespace(
                swapper=swapper, client=client, events=events,
                ready_gates=ready_gates, stop_gates=stop_gates,
                proxy_gates=proxy_gates, fail=fail,
            )
    finally:
        for gate in (*ready_gates.values(), *stop_gates.values(),
                     *proxy_gates.values()):
            gate.set()
        await swapper.shutdown()
        await server.close()


async def _put_engine(client, model, body=None):
    kwargs = {"json": body} if body is not None else {}
    response = await client.put(
        f"/api/v1/control/engines/{model}", headers=HEADERS, **kwargs
    )
    return response.status, await response.json()


async def _delete_engine(client, model):
    response = await client.delete(
        f"/api/v1/control/engines/{model}", headers=HEADERS
    )
    return response.status, await response.json()


async def _chat(client, model=None):
    body = {"messages": []} if model is None else {"model": model}
    response = await client.post("/v1/chat/completions", json=body)
    return response.status, await response.json()


def _engines(state) -> dict:
    return {
        entry["model"]: (entry["variant"], entry["lifecycle"])
        for entry in state["engines"]
    }


class TestCliAndConstruction:
    @pytest.mark.parametrize("flag", ["--automatic-switch", "--quick-switch"])
    def test_multi_engine_with_switch_flag_is_usage_error(self, flag, capsys):
        with pytest.raises(SystemExit) as raised:
            parse_args(["--config", "c.yaml", "--multi-engine", flag])
        assert raised.value.code == 2
        assert "--multi-engine cannot be combined" in capsys.readouterr().err

    def test_multi_engine_flag_parses_and_defaults_off(self):
        assert parse_args(["--config", "c.yaml"]).multi_engine is False
        assert parse_args(
            ["--config", "c.yaml", "--multi-engine"]
        ).multi_engine is True

    def test_real_cli_exits_2_and_help_lists_flag(self, tmp_path):
        result = subprocess.run(
            [sys.executable, "-B", "-m", "src", "--config",
             str(tmp_path / "missing.yaml"), "--multi-engine",
             "--automatic-switch"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 2
        assert "--multi-engine cannot be combined" in result.stderr
        help_text = subprocess.run(
            [sys.executable, "-B", "-m", "src", "--help"],
            cwd=REPO, capture_output=True, text=True, timeout=30,
        ).stdout
        assert "--multi-engine" in help_text

    def test_swapper_rejects_switching_in_multi_engine_mode(self):
        with pytest.raises(ValueError):
            Swapper(_config(), multi_engine=True, quick_switch=True)
        with pytest.raises(ValueError):
            Swapper(_config(), multi_engine=True, automatic_switch=True)


class TestEnginesEndpoint:
    async def test_start_two_engines_without_stopping_and_route_each(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            status, state = await _put_engine(stack.client, "a")
            assert status == 200, state
            assert state["active_model"] == "a"
            status, state = await _put_engine(stack.client, "b")
            assert status == 200, state
            assert _engines(state) == {
                "a": (None, "ready"), "b": (None, "ready"),
            }
            # Several engines: scalars name no single model.
            assert state["active_model"] is None
            assert state["pending_model"] is None
            assert state["lifecycle"] == "ready"
            assert [e for e in stack.events if e[0] == "stop"] == []

            assert await _chat(stack.client, "a") == (200, {"served_by": "a"})
            assert await _chat(stack.client, "b") == (200, {"served_by": "b"})
            # Starting a running engine again is a no-op.
            assert (await _put_engine(stack.client, "a"))[0] == 200
            assert stack.events == [("start", "a"), ("start", "b")]

    async def test_stop_one_engine_keeps_other_and_stopped_gets_409(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "b")
            status, state = await _delete_engine(stack.client, "a")
            assert status == 200, state
            assert _engines(state) == {"b": (None, "ready")}
            assert state["active_model"] == "b"
            assert await _chat(stack.client, "b") == (200, {"served_by": "b"})
            status, body = await _chat(stack.client, "a")
            assert status == 409
            assert body["error"]["code"] == "engine_not_running"
            assert "/control" in body["error"]["message"]
            assert "/api/v1/control/engines/a" in body["error"]["message"]
            # Stopping a known model that is not running is a no-op.
            assert (await _delete_engine(stack.client, "a"))[0] == 200

    async def test_unknown_model_and_variant_errors_match_model_endpoint(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            status, body = await _put_engine(stack.client, "nope")
            assert (status, body["error"]["code"]) == (404, "unknown_model")
            status, body = await _put_engine(
                stack.client, "qwen", {"variant": "audio"}
            )
            assert (status, body["error"]["code"]) == (404, "unknown_variant")
            status, body = await _put_engine(
                stack.client, "a", {"variant": "text"}
            )
            assert (status, body["error"]["code"]) == (
                400, "model_has_no_variants"
            )
            status, body = await _delete_engine(stack.client, "nope")
            assert (status, body["error"]["code"]) == (404, "unknown_model")
            # Internal ids are not public names.
            status, body = await _put_engine(stack.client, "qwen@text")
            assert (status, body["error"]["code"]) == (404, "unknown_model")
            status, body = await _put_engine(
                stack.client, "a", {"variant": "x", "extra": 1}
            )
            assert (status, body["error"]["code"]) == (
                400, "invalid_control_request"
            )
            response = await stack.client.put(
                "/api/v1/control/engines/a", data=b"{}",
                headers={**HEADERS, "Content-Type": "text/plain"},
            )
            assert response.status == 415
            forbidden = await stack.client.put("/api/v1/control/engines/a")
            assert forbidden.status == 403
            assert stack.events == []

    async def test_variant_start_stops_only_that_models_variant(
        self, monkeypatch, tmp_path
    ):
        async with _stack(monkeypatch) as stack:
            store = VariantStateStore(tmp_path / "variants.json")
            stack.swapper.variant_state = store
            await _put_engine(stack.client, "a")
            status, state = await _put_engine(stack.client, "qwen")
            assert status == 200, state
            assert _engines(state)["qwen"] == ("text", "ready")
            status, state = await _put_engine(
                stack.client, "qwen", {"variant": "vision"}
            )
            assert status == 200, state
            assert _engines(state) == {
                "a": (None, "ready"), "qwen": ("vision", "ready"),
            }
            assert state["variants"]["qwen"]["active"] == "vision"
            assert [e for e in stack.events if e[0] == "stop"] == [
                ("stop", "qwen@text"),
            ]
            assert await _chat(stack.client, "qwen") == (
                200, {"served_by": "qwen@vision"},
            )
            # Picking a variant still saves it (src/variant_state.py).
            saved = json.loads((tmp_path / "variants.json").read_text())
            assert "vision" in json.dumps(saved)

    async def test_engines_route_is_404_in_single_mode(self, monkeypatch):
        import src.swapper as module

        starts = []

        async def start(model, cmd, port):
            starts.append(model)
            return ProcessHandle(model, port, FakeProcess(1))

        monkeypatch.setattr(module, "start_process", start)
        swapper = Swapper(_config(), idle_timeout=0)
        server = await make_server(swapper)
        try:
            async with TestClient(server) as client:
                for method in ("put", "delete"):
                    response = await getattr(client, method)(
                        "/api/v1/control/engines/a", headers=HEADERS
                    )
                    body = await response.json()
                    assert response.status == 404
                    assert body["error"]["code"] == "control_route_not_found"
                state = await (
                    await client.get("/api/v1/control/state")
                ).json()
                assert state["engines"] == []
        finally:
            await swapper.shutdown()
            await server.close()
        assert starts == []


class TestRequestRouting:
    async def test_request_auto_starts_only_when_no_engine_runs(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            assert await _chat(stack.client, "a") == (200, {"served_by": "a"})
            status, body = await _chat(stack.client, "b")
            assert status == 409
            assert body["error"]["code"] == "engine_not_running"
            assert stack.events == [("start", "a")]

    async def test_auto_start_blocked_while_another_engine_loads(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            stack.ready_gates["a"] = asyncio.Event()
            loading = asyncio.create_task(_put_engine(stack.client, "a"))
            await eventually(lambda: stack.events == [("start", "a")])
            status, body = await _chat(stack.client, "b")
            assert (status, body["error"]["code"]) == (
                409, "engine_not_running"
            )
            stack.ready_gates["a"].set()
            assert (await loading)[0] == 200

    async def test_requests_join_a_loading_engine(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            stack.ready_gates["a"] = asyncio.Event()
            control = asyncio.create_task(_put_engine(stack.client, "a"))
            await eventually(lambda: stack.events == [("start", "a")])
            requests = [
                asyncio.create_task(_chat(stack.client, "a")) for _ in range(3)
            ]
            await eventually(
                lambda: stack.swapper._busy_requests == 3, timeout=2
            )
            state = stack.swapper.control_state()
            assert state["lifecycle"] == "loading"
            assert state["pending_model"] == "a"
            assert _engines(state) == {"a": (None, "loading")}
            stack.ready_gates["a"].set()
            assert (await control)[0] == 200
            for task in requests:
                assert await task == (200, {"served_by": "a"})
            assert stack.events == [("start", "a")]

    async def test_model_less_requests(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            status, body = await _chat(stack.client)
            assert status == 400
            assert body["error"]["message"] == (
                "No model specified and no model is currently running"
            )
            await _put_engine(stack.client, "a")
            assert await _chat(stack.client) == (200, {"served_by": "a"})
            await _put_engine(stack.client, "b")
            status, body = await _chat(stack.client)
            assert (status, body["error"]["code"]) == (400, "model_required")

    async def test_running_engine_serves_while_another_starts_and_stops(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            stack.ready_gates["b"] = asyncio.Event()
            starting = asyncio.create_task(_put_engine(stack.client, "b"))
            await eventually(lambda: ("start", "b") in stack.events)
            assert await asyncio.wait_for(
                _chat(stack.client, "a"), 1
            ) == (200, {"served_by": "a"})
            stack.ready_gates["b"].set()
            assert (await starting)[0] == 200

            stack.stop_gates["b"] = asyncio.Event()
            stopping = asyncio.create_task(_delete_engine(stack.client, "b"))
            await eventually(lambda: ("stop-enter", "b") in stack.events)
            assert _engines(stack.swapper.control_state())["b"] == (
                None, "unloading",
            )
            assert await asyncio.wait_for(
                _chat(stack.client, "a"), 1
            ) == (200, {"served_by": "a"})
            # The stopping engine itself is busy, as in single mode.
            status, body = await _chat(stack.client, "b")
            assert (status, body["error"]["code"]) == (409, "control_busy")
            stack.stop_gates["b"].set()
            assert (await stopping)[0] == 200

    async def test_failed_start_leaves_other_engine_running(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            stack.fail.add("b")
            status, body = await _put_engine(stack.client, "b")
            assert (status, body["error"]["code"]) == (
                500, "model_start_failed"
            )
            state = stack.swapper.control_state()
            assert _engines(state) == {"a": (None, "ready")}
            assert state["active_model"] == "a"
            assert await _chat(stack.client, "a") == (200, {"served_by": "a"})


class TestOldEndpointsAndSettings:
    async def test_put_model_starts_without_stopping_others(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            for model in ("a", "b"):
                response = await stack.client.put(
                    "/api/v1/control/model", json={"model": model},
                    headers=HEADERS,
                )
                assert response.status == 200
            state = await response.json()
            assert _engines(state) == {
                "a": (None, "ready"), "b": (None, "ready"),
            }
            assert [e for e in stack.events if e[0] == "stop"] == []

    async def test_delete_model_stops_only_engine_or_409_with_several(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            empty = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )
            assert empty.status == 200
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "b")
            several = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )
            body = await several.json()
            assert several.status == 409
            assert body["error"]["code"] == "several_engines_running"
            await _delete_engine(stack.client, "b")
            only = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )
            assert only.status == 200
            assert (await only.json())["engines"] == []
            assert ("stop", "a") in stack.events

    @pytest.mark.parametrize("key", ["automatic_switch", "quick_switch"])
    async def test_switch_settings_rejected_idle_timeout_accepted(
        self, monkeypatch, key
    ):
        async with _stack(monkeypatch) as stack:
            settings = {
                "automatic_switch": False,
                "quick_switch": False,
                "idle_timeout_seconds": 5,
            }
            response = await stack.client.put(
                "/api/v1/control/settings",
                json={**settings, key: True}, headers=HEADERS,
            )
            body = await response.json()
            assert response.status == 400
            assert body["error"]["code"] == "setting_not_supported"
            assert stack.swapper.idle_timeout == 0

            response = await stack.client.put(
                "/api/v1/control/settings", json=settings, headers=HEADERS,
            )
            assert response.status == 200
            assert (await response.json())["settings"] == {
                **settings, "idle_timeout_seconds": 5.0,
            }
            assert stack.swapper.idle_timeout == 5.0

    async def test_control_panel_page_still_served(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "b")
            panel = await stack.client.get("/control")
            assert panel.status == 200
            stats = await stack.client.get("/stats/json")
            assert stats.status == 200


class TestIdleAndShutdown:
    async def test_idle_unload_is_per_engine(self, monkeypatch):
        async with _stack(monkeypatch, idle_timeout=0.2) as stack:
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "b")
            stack.proxy_gates["a"] = asyncio.Event()
            held = asyncio.create_task(_chat(stack.client, "a"))
            await eventually(
                lambda: stack.swapper._engine_slot("a").active_requests == 1
            )
            await eventually(
                lambda: stack.swapper._engine_slot("b") is None, timeout=2
            )
            assert ("stop", "b") in stack.events
            state = stack.swapper.control_state()
            assert _engines(state) == {"a": (None, "ready")}
            assert state["inflight_requests"] == 1
            stack.proxy_gates["a"].set()
            assert await held == (200, {"served_by": "a"})
            # a's own timer starts once its last request ends.
            await eventually(
                lambda: stack.swapper._engine_slot("a") is None, timeout=2
            )
            assert ("stop", "a") in stack.events
            assert stack.swapper.control_state()["engines"] == []

    async def test_own_idle_unload_is_a_stop_operation(self, monkeypatch):
        """P-20261228-04: with the shared timeout off, a slow idle unload of
        a model with its own value still shows and refuses requests."""
        async with _stack(monkeypatch, idle_timeout=0) as stack:
            stack.swapper.config.models["a"].idle_timeout = 0.05
            stack.stop_gates["a"] = asyncio.Event()
            assert (await _put_engine(stack.client, "a"))[0] == 200
            await eventually(
                lambda: ("stop-enter", "a") in stack.events, timeout=2
            )

            state = stack.swapper.control_state()
            assert _engines(state) == {"a": (None, "unloading")}
            status, body = await asyncio.wait_for(_chat(stack.client, "a"), 2)
            assert (status, body["error"]["code"]) == (409, "control_busy")

            stack.stop_gates["a"].set()
            await eventually(
                lambda: stack.swapper._engine_slot("a") is None, timeout=2
            )

    async def test_shared_setting_leaves_own_idle_timeouts_alone(
        self, monkeypatch
    ):
        """P-20261228-04: only engines without their own value follow the
        shared setting; the others keep their running countdown."""
        async with _stack(monkeypatch, idle_timeout=900) as stack:
            swapper = stack.swapper
            swapper.config.models["a"].idle_timeout = 600
            swapper.config.models["qwen@text"].idle_timeout = 0
            for name in ("a", "b", "qwen"):
                assert (await _put_engine(stack.client, name))[0] == 200
            own, shared, never = (
                swapper._engine_slot(name) for name in ("a", "b", "qwen")
            )
            own_timer, shared_timer = own.idle_task, shared.idle_task
            assert own_timer is not None and shared_timer is not None
            assert never.idle_task is None

            for seconds in (1200, 0):
                response = await stack.client.put(
                    "/api/v1/control/settings", headers=HEADERS,
                    json={
                        "automatic_switch": False, "quick_switch": False,
                        "idle_timeout_seconds": seconds,
                    },
                )
                assert response.status == 200
                assert own.idle_task is own_timer and not own_timer.done()
                assert never.idle_task is None
                assert shared.idle_task is not shared_timer
                assert (shared.idle_task is None) is (seconds == 0)

    async def test_shutdown_stops_all_engines_in_parallel(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "qwen")
            stack.stop_gates["a"] = asyncio.Event()
            stack.stop_gates["qwen@text"] = asyncio.Event()
            shutdown = asyncio.create_task(stack.swapper.shutdown())
            # Both stops are entered while neither has finished.
            await eventually(
                lambda: {("stop-enter", "a"), ("stop-enter", "qwen@text")}
                <= set(stack.events),
                timeout=2,
            )
            assert not any(e[0] == "stop" for e in stack.events)
            stack.stop_gates["a"].set()
            stack.stop_gates["qwen@text"].set()
            await asyncio.wait_for(shutdown, 2)
            assert {e for e in stack.events if e[0] == "stop"} == {
                ("stop", "a"), ("stop", "qwen@text"),
            }
            assert stack.swapper.control_state()["engines"] == []

    async def test_shutdown_during_load_cleans_up_the_start(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            stack.ready_gates["b"] = asyncio.Event()
            loading = asyncio.create_task(_put_engine(stack.client, "b"))
            await eventually(lambda: ("start", "b") in stack.events)
            await asyncio.wait_for(stack.swapper.shutdown(), 2)
            status, body = await loading
            assert (status, body["error"]["code"]) == (503, "shutting_down")
            assert {e for e in stack.events if e[0] == "stop"} == {
                ("stop", "a"), ("stop", "b"),
            }


class TestCrashAndBusyEngines:
    async def test_crashed_engine_is_not_counted(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            await _put_engine(stack.client, "a")
            await _put_engine(stack.client, "b")
            # a's process dies on its own (crash).
            stack.swapper._engine_slot("a").process.process.returncode = 1
            state = stack.swapper.control_state()
            assert _engines(state) == {"b": (None, "ready")}
            assert state["active_model"] == "b"
            assert stack.swapper.active_model == "b"
            assert stack.swapper.active_port == PORTS["b"]
            assert await _chat(stack.client) == (200, {"served_by": "b"})

            # Body-less DELETE stops the one live engine.
            response = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )
            assert response.status == 200, await response.json()
            assert ("stop", "b") in stack.events
            assert (await response.json())["engines"] == []

            # Nothing else runs: a request for the crashed model restarts it.
            assert await _chat(stack.client, "a") == (200, {"served_by": "a"})
            assert stack.events.count(("start", "a")) == 2
            state = stack.swapper.control_state()
            assert _engines(state) == {"a": (None, "ready")}
            assert state["active_model"] == "a"

    async def test_other_variant_while_loading_is_409(
        self, monkeypatch, tmp_path
    ):
        async with _stack(monkeypatch) as stack:
            path = tmp_path / "variants.json"
            stack.swapper.variant_state = VariantStateStore(path)
            stack.ready_gates["qwen@text"] = asyncio.Event()
            loading = asyncio.create_task(_put_engine(stack.client, "qwen"))
            await eventually(lambda: ("start", "qwen@text") in stack.events)
            status, body = await _put_engine(
                stack.client, "qwen", {"variant": "vision"}
            )
            assert (status, body["error"]["code"]) == (
                409, "switch_in_progress"
            )
            state = stack.swapper.control_state()
            assert state["variants"]["qwen"]["active"] == "text"
            assert not path.exists() or "vision" not in path.read_text()
            stack.ready_gates["qwen@text"].set()
            assert (await loading)[0] == 200
            assert _engines(stack.swapper.control_state()) == {
                "qwen": ("text", "ready"),
            }
            assert ("start", "qwen@vision") not in stack.events

    async def test_stop_while_loading_is_control_busy(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            stack.ready_gates["a"] = asyncio.Event()
            loading = asyncio.create_task(_put_engine(stack.client, "a"))
            await eventually(lambda: ("start", "a") in stack.events)
            status, body = await _delete_engine(stack.client, "a")
            assert (status, body["error"]["code"]) == (409, "control_busy")
            response = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )
            body = await response.json()
            assert (response.status, body["error"]["code"]) == (
                409, "control_busy"
            )
            stack.ready_gates["a"].set()
            assert (await loading)[0] == 200
            assert _engines(stack.swapper.control_state()) == {
                "a": (None, "ready"),
            }
            assert not any(e[0] == "stop" for e in stack.events)

    async def test_client_disconnect_during_load_keeps_loading(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            stack.ready_gates["a"] = asyncio.Event()
            request = asyncio.create_task(_chat(stack.client, "a"))
            await eventually(lambda: stack.swapper._busy_requests == 1)
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
            await eventually(
                lambda: stack.swapper._busy_requests == 0, timeout=2
            )
            assert _engines(stack.swapper.control_state()) == {
                "a": (None, "loading"),
            }
            stack.ready_gates["a"].set()
            await eventually(
                lambda: _engines(stack.swapper.control_state())
                == {"a": (None, "ready")},
                timeout=2,
            )
            assert stack.events == [("start", "a")]
            assert await _chat(stack.client, "a") == (200, {"served_by": "a"})
