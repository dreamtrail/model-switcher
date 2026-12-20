"""Multi-engine mode, second part (P-20261220-05).

Config reload per engine, one engine-metrics poll per engine, control_busy
per engine, and the two leftovers m1 (body-less DELETE also stops crashed
engines) and m3 (a failed stop counts as in use for auto-start). Process
start, readiness, stop and the upstream proxy are faked; the real-process
reload run lives in tests/test_multi_engine_e2e.py.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestClient

from src.cli import reload_on_sighup
from src.config import load_config
from src.engine_metrics import EngineCounterPoller
from src.swapper import Swapper
from tests.config_reload_helpers import Fakes, write
from tests.quick_switch_helpers import eventually, make_server
from tests.test_multi_engine import (
    HEADERS, _chat, _delete_engine, _engines, _put_engine, _stack,
)

MODELS = {
    "a": "serve-a",
    "b": "serve-b",
    "c": "serve-c",
    "qwen": {"variants": {"text": "serve-t", "vision": "serve-v"}},
}


@asynccontextmanager
async def _reload_stack(monkeypatch, tmp_path, *, multi_engine=True):
    """Swapper over a real config file with fake processes; the fake proxy
    answers with the port it was sent to. ``fakes.started`` records
    (model id, cmd, port) of every start."""
    import src.swapper as module

    path = tmp_path / "config.yaml"
    write(path, MODELS)
    fakes = Fakes(monkeypatch)

    async def proxy(request, upstream, body, **_kwargs):
        return web.json_response({"port": int(upstream.rsplit(":", 1)[1])})

    monkeypatch.setattr(module, "proxy_request", proxy)
    swapper = Swapper(
        load_config(path), idle_timeout=0, multi_engine=multi_engine
    )
    swapper.config_path = path
    server = await make_server(swapper)
    try:
        async with TestClient(server) as client:
            yield SimpleNamespace(
                swapper=swapper, client=client, fakes=fakes, path=path
            )
    finally:
        for gate in (fakes.ready_gate, fakes.stop_gate):
            if gate is not None:
                gate.set()
        await swapper.shutdown()
        await server.close()


async def _reload(client):
    response = await client.post("/api/v1/control/reload", headers=HEADERS)
    return response.status, await response.json()


class TestReload:
    async def test_running_engines_keep_old_settings_after_reload(
        self, monkeypatch, tmp_path
    ):
        import src.swapper_lifecycle as lifecycle

        reserved_seen: list[set[int]] = []
        real_find = lifecycle.find_free_port

        def find_free_port(reserved):
            reserved_seen.append(set(reserved))
            return real_find(reserved)

        monkeypatch.setattr(lifecycle, "find_free_port", find_free_port)
        async with _reload_stack(monkeypatch, tmp_path) as stack:
            for name in ("a", "b"):
                assert (await _put_engine(stack.client, name))[0] == 200
            old_a = stack.swapper.config.models["a"].port
            old_b = stack.swapper.config.models["b"].port
            old_c = stack.swapper.config.models["c"].port
            # a changes, b is removed, c stays the same.
            write(stack.path, {
                **{k: v for k, v in MODELS.items() if k != "b"},
                "a": "serve-a-new",
            })

            status, body = await _reload(stack.client)

            assert status == 200, body
            assert body["reload"] == {
                "added": [], "removed": ["b"], "changed": ["a"],
                "running_changed": True,
                "running_changed_models": ["a", "b"],
            }
            assert _engines(body) == {
                "a": (None, "ready"), "b": (None, "ready"),
            }
            # Ports of both running engines stayed reserved.
            assert reserved_seen and {old_a, old_b} <= reserved_seen[0]
            new_a = stack.swapper.config.models["a"].port
            assert new_a not in (old_a, old_b)
            assert stack.swapper.config.models["c"].port == old_c
            # a still serves on its old process; b is unknown by name.
            assert await _chat(stack.client, "a") == (200, {"port": old_a})
            status, body = await _chat(stack.client, "b")
            assert status == 404
            # The removed engine still stops through its own endpoint.
            assert (await _delete_engine(stack.client, "b"))[0] == 200
            assert "b" in stack.fakes.stopped
            # a's next start uses the new settings.
            assert (await _delete_engine(stack.client, "a"))[0] == 200
            assert (await _put_engine(stack.client, "a"))[0] == 200
            model, cmd, port = stack.fakes.started[-1]
            assert (model, port) == ("a", new_a)
            assert "serve-a-new" in cmd
            assert await _chat(stack.client, "a") == (200, {"port": new_a})

    async def test_single_mode_summary_has_no_model_list(
        self, monkeypatch, tmp_path
    ):
        async with _reload_stack(
            monkeypatch, tmp_path, multi_engine=False
        ) as stack:
            assert (await _chat(stack.client, "a"))[0] == 200
            write(stack.path, {**MODELS, "a": "serve-a-new"})
            status, body = await _reload(stack.client)
            assert status == 200, body
            assert body["reload"] == {
                "added": [], "removed": [], "changed": ["a"],
                "running_changed": True,
            }

    async def test_reload_refused_while_an_engine_loads_or_stops(
        self, monkeypatch, tmp_path
    ):
        async with _reload_stack(monkeypatch, tmp_path) as stack:
            assert (await _put_engine(stack.client, "a"))[0] == 200
            stack.fakes.ready_gate = asyncio.Event()
            load = asyncio.create_task(_put_engine(stack.client, "b"))
            await eventually(
                lambda: stack.swapper._engine_slot("b") is not None
            )
            status, body = await _reload(stack.client)
            assert status == 409
            assert body["error"]["code"] == "control_busy"
            stack.fakes.ready_gate.set()
            assert (await load)[0] == 200

            stack.fakes.stop_gate = asyncio.Event()
            stop = asyncio.create_task(_delete_engine(stack.client, "b"))
            await eventually(
                lambda: stack.swapper._engine_slot("b").stop_only_operation
                is not None
            )
            status, body = await _reload(stack.client)
            assert status == 409
            assert body["error"]["code"] == "control_busy"
            stack.fakes.stop_gate.set()
            assert (await stop)[0] == 200
            assert (await _reload(stack.client))[0] == 200

    async def test_removed_running_variant_keeps_running(
        self, monkeypatch, tmp_path
    ):
        async with _reload_stack(monkeypatch, tmp_path) as stack:
            status, _ = await _put_engine(
                stack.client, "qwen", {"variant": "vision"}
            )
            assert status == 200
            assert (await _put_engine(stack.client, "a"))[0] == 200
            write(stack.path, {
                **MODELS, "qwen": {"variants": {"text": "serve-t"}},
            })

            status, body = await _reload(stack.client)

            assert status == 200, body
            assert body["reload"]["removed"] == ["qwen@vision"]
            assert body["reload"]["running_changed_models"] == [
                "qwen@vision"
            ]
            # The running variant keeps running; the pick falls back.
            assert _engines(body)["qwen"] == ("vision", "ready")
            assert stack.swapper.config.variants["qwen"].active == "text"
            # Starting the model now swaps to the remaining variant.
            assert (await _put_engine(stack.client, "qwen"))[0] == 200
            assert "qwen@vision" in stack.fakes.stopped
            assert stack.fakes.started[-1][0] == "qwen@text"

    async def test_sighup_log_names_the_engines(
        self, monkeypatch, tmp_path, caplog
    ):
        async with _reload_stack(monkeypatch, tmp_path) as stack:
            for name in ("a", "b"):
                assert (await _put_engine(stack.client, name))[0] == 200
            write(stack.path, {
                **MODELS, "a": "serve-a2", "b": "serve-b2",
            })
            with caplog.at_level(logging.INFO, logger="src.cli"):
                reload_on_sighup(stack.swapper)
            assert (
                "SIGHUP: config reloaded (added 0, removed 0, changed 2; "
                "old settings kept until stopped for running a, b)"
            ) in caplog.text


class TestEngineMetrics:
    async def test_one_poll_per_engine_and_it_stops_with_the_engine(
        self, monkeypatch
    ):
        import src.swapper as module

        fetched: list[str] = []

        async def fetch(self, session, url):
            fetched.append(url)
            return 1.0

        monkeypatch.setattr(EngineCounterPoller, "_fetch", fetch)
        async with _stack(monkeypatch) as stack:
            gates = {"a": asyncio.Event(), "b": asyncio.Event()}

            async def proxy(request, upstream, body, *, outcome, **_kw):
                port = int(upstream.rsplit(":", 1)[1])
                name = {1001: "a", 1002: "b"}[port]
                outcome.first_token_observer(
                    asyncio.get_running_loop().time()
                )
                await gates[name].wait()
                return web.json_response({"served_by": name})

            monkeypatch.setattr(module, "proxy_request", proxy)
            for name in ("a", "b"):
                assert (await _put_engine(stack.client, name))[0] == 200
            slots = {
                name: stack.swapper._engine_slot(name) for name in "ab"
            }
            chat_a = asyncio.create_task(_chat(stack.client, "a"))
            await eventually(lambda: slots["a"].metrics_poller is not None)
            poll_a = slots["a"].metrics_poller._task
            chat_b = asyncio.create_task(_chat(stack.client, "b"))
            await eventually(lambda: slots["b"].metrics_poller is not None)
            poll_b = slots["b"].metrics_poller._task

            # Both polls run side by side; b's decode left a's poll alone.
            await eventually(lambda: {
                "http://127.0.0.1:1001/metrics",
                "http://127.0.0.1:1002/metrics",
            } <= set(fetched))
            assert not poll_a.done() and not poll_b.done()
            # The single-mode poller is not used in multi mode.
            assert stack.swapper._engine_poller._task is None

            # Stopping a stops its poll only.
            assert (await _delete_engine(stack.client, "a"))[0] == 200
            await eventually(poll_a.done)
            assert poll_a.cancelled()
            assert not poll_b.done()
            assert slots["b"].metrics_poller._task is poll_b

            for gate in gates.values():
                gate.set()
            await chat_a
            assert (await chat_b)[0] == 200
            assert (await _delete_engine(stack.client, "b"))[0] == 200
            await eventually(poll_b.done)
            assert slots["b"].metrics_poller is None


class TestControlBusyPerEngine:
    async def _check_a_free(self, stack):
        """Start and stop a with the new and the old endpoints."""
        assert (await _put_engine(stack.client, "a"))[0] == 200
        assert (await _delete_engine(stack.client, "a"))[0] == 200
        response = await stack.client.put(
            "/api/v1/control/model", headers=HEADERS, json={"model": "a"}
        )
        assert response.status == 200, await response.json()
        # Body-less DELETE needs one engine; b still counts.
        response = await stack.client.delete(
            "/api/v1/control/model", headers=HEADERS
        )
        assert response.status == 409
        assert (await response.json())["error"]["code"] == (
            "several_engines_running"
        )
        assert (await _delete_engine(stack.client, "a"))[0] == 200

    async def test_a_not_blocked_while_b_loads(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            stack.ready_gates["b"] = asyncio.Event()
            load_b = asyncio.create_task(_put_engine(stack.client, "b"))
            await eventually(
                lambda: stack.swapper._engine_slot("b") is not None
            )
            await self._check_a_free(stack)
            assert not load_b.done()
            stack.ready_gates["b"].set()
            assert (await load_b)[0] == 200

    async def test_a_not_blocked_while_b_stops(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            assert (await _put_engine(stack.client, "b"))[0] == 200
            stack.stop_gates["b"] = asyncio.Event()
            stop_b = asyncio.create_task(_delete_engine(stack.client, "b"))
            await eventually(lambda: ("stop-enter", "b") in stack.events)
            await self._check_a_free(stack)
            assert not stop_b.done()
            stack.stop_gates["b"].set()
            assert (await stop_b)[0] == 200


class TestLeftovers:
    async def test_m1_bodyless_delete_stops_crashed_engines(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            for name in ("a", "b"):
                assert (await _put_engine(stack.client, name))[0] == 200
            for name in ("a", "b"):
                slot = stack.swapper._engine_slot(name)
                slot.process.process.returncode = 1  # crashed
            assert stack.swapper.control_state()["engines"] == []

            response = await stack.client.delete(
                "/api/v1/control/model", headers=HEADERS
            )

            assert response.status == 200, await response.json()
            # Each crashed engine got its stop (hook and cleanup) now.
            assert ("stop", "a") in stack.events
            assert ("stop", "b") in stack.events
            assert stack.swapper._slots == []

    async def test_m3_failed_stop_counts_as_in_use_for_auto_start(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            assert (await _put_engine(stack.client, "a"))[0] == 200

            real_stop = stack.swapper._stop_process
            fail = [True]

            async def failing_stop(handle):
                if fail[0]:
                    raise OSError("stop failed")
                await real_stop(handle)

            monkeypatch.setattr(stack.swapper, "_stop_process", failing_stop)
            status, _ = await _delete_engine(stack.client, "a")
            assert status != 200
            slot = stack.swapper._engine_slot("a")
            assert slot.cleanup_failed
            assert stack.swapper._live_slots() == [slot]

            status, body = await _chat(stack.client, "b")

            assert status == 409
            assert body["error"]["code"] == "engine_not_running"
            assert ("start", "b") not in stack.events
            fail[0] = False  # let shutdown clean up
