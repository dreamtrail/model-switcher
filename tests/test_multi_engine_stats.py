"""Multi-engine mode, milestone 4 code part (P-20261220-07).

Stats for several engines (additive ``running_models``, live rates per
running engine, the dashboard tile), the ``[model]`` prefix on upstream
log lines in multi mode only, and the M3 control-panel leftovers. Single
mode keeps its JSON, page and log output.
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from src.control import CONTROL_HTML
from src.process_manager import (
    ProcessHandle,
    _log_upstream_line,
    start_process,
    stop_process,
)
from src.stats import StatsCollector
from src.swapper import Swapper
from tests import stats_page_helpers as page
from tests.quick_switch_helpers import FakeProcess
from tests.test_control_panel_multi import EXTRA, MULTI, STOPPED, _execute, _ok
from tests.test_multi_engine import _chat, _config, _put_engine, _stack


class _FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    fake = _FakeClock()
    monkeypatch.setattr("src.stats.time.monotonic", fake)
    return fake


def _live(snap: dict, model: str | None = None) -> dict:
    scope = snap["requests"] if model is None else (
        snap["models"][model]["requests"]
    )
    return scope["rates"]["generation_tps"]["live"]


def _decode_with_counter(collector, clock, rates: dict[str, int]) -> None:
    """Each model decodes with engine counter samples 1 s apart."""
    for name in rates:
        collector.record_decode_start(name, f"{name}-1", clock.now)
    for step in range(3):
        for name, rate in rates.items():
            collector.record_engine_tokens(name, step * rate)
        clock.now += 1.0
    clock.now -= 1.0


class TestStatsCollector:
    def test_two_running_engines_sum_their_engine_rates(self, clock):
        collector = StatsCollector()
        _decode_with_counter(collector, clock, {"b": 40, "a": 100})
        snap = collector.snapshot(running_models=["b", "a"])
        assert snap["running_models"] == ["a", "b"]
        assert snap["current_model"] is None
        assert _live(snap, "a")["tps"] == pytest.approx(100.0)
        assert _live(snap, "b")["tps"] == pytest.approx(40.0)
        assert _live(snap)["source"] == "engine"
        assert _live(snap)["tps"] == pytest.approx(140.0)

    def test_estimate_when_one_engine_has_no_counter(self, clock):
        collector = StatsCollector()
        _decode_with_counter(collector, clock, {"a": 100})
        collector.record_decode_start("b", "b-1", clock.now - 2.0)
        collector.record_gen_chunks("b", 10)
        snap = collector.snapshot(running_models=["a", "b"])
        assert _live(snap, "a")["source"] == "engine"
        assert _live(snap, "b")["source"] == "estimate"
        assert _live(snap)["source"] == "estimate"

    def test_idle_engine_without_fresh_counter_does_not_block(self, clock):
        collector = StatsCollector()
        _decode_with_counter(collector, clock, {"a": 100})
        collector.record_decode_end(
            "a", "a-1", ended_at=clock.now, ok=True, completion_tokens=200,
        )
        clock.now += 10.0
        _decode_with_counter(collector, clock, {"b": 30})
        snap = collector.snapshot(running_models=["a", "b"])
        assert _live(snap, "a")["source"] == "estimate"
        assert _live(snap)["source"] == "engine"
        assert _live(snap)["tps"] == pytest.approx(30.0)

    def test_running_engine_without_stats_adds_nothing(self, clock):
        collector = StatsCollector()
        _decode_with_counter(collector, clock, {"a": 100})
        snap = collector.snapshot(running_models=["a", "never-used"])
        assert snap["running_models"] == ["a", "never-used"]
        assert _live(snap)["tps"] == pytest.approx(100.0)

    def test_single_mode_snapshot_has_no_running_models(self, clock):
        collector = StatsCollector()
        _decode_with_counter(collector, clock, {"a": 100})
        snap = collector.snapshot(current_model="a")
        assert "running_models" not in snap
        assert _live(snap)["source"] == "engine"


class TestStatsJsonRoute:
    async def test_multi_mode_lists_running_engines_with_rates(
        self, monkeypatch
    ):
        async with _stack(monkeypatch) as stack:
            for name in ("a", "qwen"):
                assert (await _put_engine(stack.client, name))[0] == 200
            for name in ("a", "qwen"):
                assert (await _chat(stack.client, name))[0] == 200
            response = await stack.client.get("/stats/json")
            data = await response.json()
        assert data["running_models"] == ["a", "qwen@text"]
        assert data["current_model"] is None
        assert set(data["models"]) == {"a", "qwen@text"}
        for name in ("a", "qwen@text"):
            assert "live" in (
                data["models"][name]["requests"]["rates"]["generation_tps"]
            )

    async def test_multi_mode_one_engine_is_current_model(self, monkeypatch):
        async with _stack(monkeypatch) as stack:
            assert (await _put_engine(stack.client, "a"))[0] == 200
            data = await (await stack.client.get("/stats/json")).json()
        assert data["running_models"] == ["a"]
        assert data["current_model"] == "a"

    async def test_single_mode_has_no_running_models(self, monkeypatch):
        import src.swapper as module
        from tests.quick_switch_helpers import make_server
        from aiohttp.test_utils import TestClient

        async def start(model, cmd, port):
            return ProcessHandle(model, port, FakeProcess(1))

        async def ready(*_args, **_kwargs):
            return None

        monkeypatch.setattr(module, "start_process", start)
        monkeypatch.setattr(module, "wait_for_ready", ready)
        swapper = Swapper(_config(), idle_timeout=0)
        server = await make_server(swapper)
        try:
            async with TestClient(server) as client:
                data = await (await client.get("/stats/json")).json()
        finally:
            await swapper.shutdown()
            await server.close()
        assert "running_models" not in data
        assert data["current_model"] is None


class TestUpstreamLogPrefix:
    @pytest.mark.parametrize(
        ("line", "level"),
        [
            ("[strata] WARNING: slow step", logging.WARNING),
            ("[strata] ready on port 8000", logging.INFO),
            ("[2026-12-20 10:00:00.000] [ERROR] ninfer-serve: boom",
             logging.ERROR),
            ("ERROR something failed", logging.ERROR),
        ],
    )
    def test_prefix_keeps_level_of_the_original_line(
        self, caplog, line, level
    ):
        caplog.set_level(logging.INFO, logger="src.process_manager")
        _log_upstream_line(line, "qwen@vision")
        record = caplog.records[-1]
        assert record.levelno == level
        assert record.getMessage() == f"[qwen@vision] {line}"
        assert getattr(record, "plain_upstream", False) is (
            level == logging.INFO
        )

    def test_no_prefix_leaves_line_unchanged(self, caplog):
        caplog.set_level(logging.INFO, logger="src.process_manager")
        _log_upstream_line("[strata] WARNING: slow step")
        record = caplog.records[-1]
        assert record.getMessage() == "[strata] WARNING: slow step"
        assert record.levelno == logging.WARNING

    @pytest.mark.parametrize(
        ("prefix", "expected"),
        [(None, "hello"), ("a", "[a] hello")],
    )
    async def test_real_process_output(self, caplog, prefix, expected):
        caplog.set_level(logging.INFO)
        kwargs = {} if prefix is None else {"log_prefix": prefix}
        handle = await start_process(
            "a", "python -c \"print('hello')\"", 0, **kwargs
        )
        for _ in range(50):
            if any(r.getMessage() == expected for r in caplog.records):
                break
            await asyncio.sleep(0.05)
        await stop_process(handle)
        upstream = [
            r.getMessage() for r in caplog.records
            if getattr(r, "plain_upstream", False)
        ]
        assert upstream == [expected]

    @pytest.mark.parametrize("multi", [False, True])
    async def test_swapper_passes_prefix_only_in_multi_mode(
        self, monkeypatch, multi
    ):
        import src.swapper as module

        calls = []

        async def start(model, cmd, port, **kwargs):
            calls.append((model, kwargs))
            return ProcessHandle(model, port, FakeProcess(1))

        monkeypatch.setattr(module, "start_process", start)
        swapper = Swapper(_config(), idle_timeout=0, multi_engine=multi)
        try:
            await swapper._start_process("qwen@text", "serve", 1003)
        finally:
            await swapper.shutdown()
        assert calls == [(
            "qwen@text", {"log_prefix": "qwen@text"} if multi else {},
        )]


class TestPanelLeftovers:
    def test_picker_shows_running_variant_removed_by_reload(self):
        state = {**MULTI, "engines": [
            {"model": "qwen", "variant": "old", "lifecycle": "ready",
             "inflight_requests": 0},
        ]}
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  const picker = rowPicker(1);
  console.log(JSON.stringify({
    options: picker.children.map((o) => o.textContent),
    value: picker.value, disabled: picker.disabled,
  }));
})();
''', [_ok(state)])
        assert output == {
            "options": ["text", "vision", "old"],
            "value": "old", "disabled": True,
        }

    def test_stop_on_removed_engine_sends_delete(self):
        removed = {**MULTI, "models": ["a"], "variants": {}, "engines": [
            {"model": "qwen", "variant": "vision", "lifecycle": "ready",
             "inflight_requests": 0},
        ]}
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  await rowButton(1).click();
  console.log(JSON.stringify(fetchCalls.map((c) => [c.url, c.options.method || "GET"])));
})();
''', [_ok(removed), _ok(STOPPED), _ok(STOPPED)])
        assert ["/api/v1/control/engines/qwen", "DELETE"] in output
        assert output[1] == ["/api/v1/control/engines/qwen", "DELETE"]

    @pytest.mark.parametrize(
        ("multi", "expected"),
        [(True, "No engine running"), (False, "No model loaded")],
    )
    def test_idle_lifecycle_sub_line(self, multi, expected):
        state = dict(STOPPED)
        if not multi:
            state.pop("multi_engine")
        output = _execute(EXTRA + r'''
elements.set("lifecycle-sub", new Element("div", "lifecycle-sub"));
(async () => {
  await flush();
  console.log(JSON.stringify(byId("lifecycle-sub").textContent));
})();
''', [_ok(state)])
        assert output == expected

    def test_engine_table_headers_do_not_wrap(self):
        rule = CONTROL_HTML.split("  .engines th {", 1)[1].split("}", 1)[0]
        assert "white-space: nowrap;" in rule


MULTI_STATS = {
    **page.FRESH,
    "current_model": None,
    "running_models": ["b", "a"],
    "models": {
        name: {"requests": {"total": total, "rates": {"generation_tps": {
            "live": {"tps": tps, "source": "engine"},
        }}}}
        for name, total, tps in (
            ("idle", 9, 0.0), ("a", 1, 50.0), ("b", 2, 20.0),
        )
    },
}

TILE = r'''
const label = new Element("div");
label.textContent = "Loaded model";
byId("kpi-model").previousElementSibling = label;
render(DATA);
console.log(JSON.stringify({
  label: label.textContent,
  value: byId("kpi-model").textContent,
  valueClass: byId("kpi-model").className,
  dotHidden: byId("kpi-model-dot").hidden,
  sub: byId("kpi-model-sub").textContent,
  rows: byId("models").children.map((row) => [
    row.children[0].children[1].textContent,
    row.children[0].children[0].className,
    row.children[4].textContent,
  ]),
}));
'''


class TestStatsPage:
    def test_multi_mode_tile_and_rows_show_every_running_engine(self):
        import json

        output = page._execute(TILE.replace("DATA", json.dumps(MULTI_STATS)))
        assert output["label"] == "Running engines"
        assert output["value"] == "b\na"
        assert output["valueClass"] == "value name long list"
        assert output["dotHidden"] is False
        assert output["sub"] == "Serving · 2 engines"
        assert output["rows"] == [
            ["b", "slot dot good", "20.0"],
            ["a", "slot dot good", "50.0"],
            ["idle", "slot", "–"],
        ]

    def test_three_running_engines_get_one_line_each(self):
        import json

        long_id = "qwen3.8-flash-next-with-a-very-long-variant-name-that-overflows@splash-iq4-extended"
        data = {**MULTI_STATS, "running_models": [
            "qwen3.8-flash-next@splash-iq4", "qwen4-35b-a3b@splash-qwen4-35b", long_id,
        ]}
        output = page._execute(TILE.replace("DATA", json.dumps(data)))
        assert output["value"] == "\n".join([
            "qwen3.8-flash-next@splash-iq4", "qwen4-35b-a3b@splash-qwen4-35b", long_id,
        ])
        assert output["valueClass"] == "value name long list"
        assert output["sub"] == "Serving · 3 engines"

    def test_one_running_engine_keeps_single_line_class(self):
        import json

        data = {**MULTI_STATS, "running_models": ["a"]}
        output = page._execute(TILE.replace("DATA", json.dumps(data)))
        assert (output["value"], output["valueClass"]) == ("a", "value name")
        assert output["sub"] == "Serving"

    def test_one_long_running_engine_keeps_long_class(self):
        import json

        name = "a" * 13
        data = {**MULTI_STATS, "running_models": [name]}
        output = page._execute(TILE.replace("DATA", json.dumps(data)))
        assert (output["value"], output["valueClass"]) == (name, "value name long")
        assert output["sub"] == "Serving"

    def test_multi_mode_without_engines_is_idle(self):
        import json

        data = {**MULTI_STATS, "running_models": []}
        output = page._execute(TILE.replace("DATA", json.dumps(data)))
        assert output["label"] == "Running engines"
        assert (output["value"], output["valueClass"]) == (
            "None", "value name idle",
        )
        assert (output["dotHidden"], output["sub"]) == (True, "Idle")
        assert [row[1] for row in output["rows"]] == ["slot"] * 3

    def test_list_rule_shows_every_line_without_clamp(self):
        from src.stats import STATS_HTML

        style = STATS_HTML.split("<style>", 1)[1].split("</style>", 1)[0]
        rule = style.split(".tile .value.name.list {", 1)[1].split("}", 1)[0]
        assert "white-space: pre;" in rule
        assert "display: block;" in rule
        assert "line-clamp: none;" in rule
        assert "-webkit-line-clamp: none;" in rule
        # The base name rule still clamps to 2 lines for single names.
        assert "-webkit-line-clamp: 2" in style

    def test_single_mode_tile_keeps_its_label(self):
        import json

        data = {**MULTI_STATS, "current_model": "a"}
        data.pop("running_models")
        output = page._execute(TILE.replace("DATA", json.dumps(data)))
        assert output["label"] == "Loaded model"
        assert (output["value"], output["sub"]) == ("a", "Serving")
        assert [row[:2] for row in output["rows"]] == [
            ["a", "slot dot good"], ["idle", "slot"], ["b", "slot"],
        ]
