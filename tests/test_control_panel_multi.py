"""Control panel in multi-engine mode (P-20261220-06).

The state key and panel route run through the real Swapper and HTTP
handler; the panel JavaScript runs in Node with the small fake DOM from
tests/test_control_panel.py. The real-browser check is evidence in
artifacts/P-20261220-06/.
"""

from __future__ import annotations

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.config import Config, ModelConfig, VariantGroup
from src.control_page import CONTROL_HTML
from src.swapper import Swapper
from tests import test_control_panel as panel_tests

# Imported through the module so pytest does not collect that class twice.
_execute = panel_tests.TestExecutablePanelJavaScript._execute

# Elements the shared fake DOM does not create; set before the first render.
EXTRA = r'''
for (const id of ["active-label", "active-sub", "pending-label", "pending-sub",
                  "automatic-switch-setting", "quick-switch-setting"]) {
  elements.set(id, new Element("div", id));
}
const dump = (node) => ({
  tag: node.tagName, className: node.className, text: node.textContent,
  disabled: node.disabled, value: node.value, children: node.children.map(dump),
});
function rows() {
  const table = byId("models").children[0];
  return table.children[1].children;
}
function rowButton(index) { return rows()[index].children[3].children[0]; }
function rowPicker(index) { return rows()[index].children[0].children[0].children[1]; }
'''

MULTI = {
    "models": ["a", "qwen", "<b>x</b>"],
    "variants": {"qwen": {
        "variants": ["text", "vision"], "default": "text", "active": "text",
    }},
    "active_model": None,
    "pending_model": None,
    "lifecycle": "ready",
    "inflight_requests": 2,
    "settings": {
        "automatic_switch": False,
        "quick_switch": False,
        "idle_timeout_seconds": 0,
    },
    "engines": [
        {"model": "a", "variant": None, "lifecycle": "ready",
         "inflight_requests": 2},
        {"model": "qwen", "variant": "vision", "lifecycle": "loading",
         "inflight_requests": 0},
    ],
    "multi_engine": True,
}
STOPPED = {**MULTI, "lifecycle": "idle", "inflight_requests": 0, "engines": []}


def _ok(data):
    return {"ok": True, "status": 200, "data": data}


class TestStateKeyAndRoute:
    @staticmethod
    def _config() -> Config:
        return Config(models={
            name: ModelConfig(name=name, cmd=f"serve-{name}", port=port)
            for name, port in (("a", 1001), ("b", 1002))
        })

    async def test_multi_engine_key_only_in_multi_mode_and_panel_served(self):
        for multi in (False, True):
            mode = {"multi_engine": True} if multi else {}
            swapper = Swapper(self._config(), timeout=5, idle_timeout=0, **mode)
            app = web.Application()
            app.router.add_route("*", "/{path:.*}", swapper.handle_request)
            try:
                async with TestClient(TestServer(app)) as client:
                    state = await (await client.get("/api/v1/control/state")).json()
                    panel = await client.get("/control")
                    body = await panel.text()
            finally:
                await swapper.shutdown()
            if multi:
                assert state["multi_engine"] is True
            else:
                assert "multi_engine" not in state
            assert panel.status == 200
            assert panel.content_type == "text/html"
            for marker in (
                'id="models"', 'id="unload"', 'id="automatic-switch-setting"',
                'id="quick-switch-setting"', 'id="active-label"',
                "state.multi_engine === true", 'API + "/engines/"',
            ):
                assert marker in body


class TestMultiPanelJavaScript:
    def test_rows_tiles_and_hidden_switch_settings(self):
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  console.log(JSON.stringify({
    tiles: ["active-label", "active-model", "active-sub", "pending-label",
            "pending-model", "pending-sub", "inflight"].map((id) => byId(id).textContent),
    valueClass: byId("active-model").className,
    hidden: ["unload", "automatic-switch-setting", "quick-switch-setting"].map((id) => byId(id).hidden),
    reloadHidden: byId("reload").hidden === true,
    listClass: byId("models").className,
    head: byId("models").children[0].children[0].children[0].children.map((n) => n.textContent),
    rows: rows().map(dump),
  }));
})();
''', [_ok(MULTI)])
        assert output["tiles"] == [
            "Running engines", "1", "ready now", "Loading", "1",
            "starting now", "2",
        ]
        assert output["valueClass"] == "value"
        assert output["hidden"] == [True, True, True]
        assert output["reloadHidden"] is False
        assert output["listClass"] == "engines"
        assert output["head"] == ["Model", "State", "In flight", "Action"]
        a, qwen, hostile = output["rows"]

        def cells(row):
            name, state, inflight, action = row["children"]
            return name, state["children"][0], inflight["text"], action["children"][0]

        name, pill, inflight, button = cells(a)
        assert name["text"] == "a"
        assert pill["className"] == "pill dot-only"
        assert [c["className"] for c in pill["children"]] == ["dot good", "word"]
        assert pill["text"] == "Ready"
        assert inflight == "2"
        assert (button["text"], button["disabled"]) == ("Stop", False)

        name, pill, inflight, button = cells(qwen)
        picker = name["children"][0]["children"][1]
        assert picker["tag"] == "select"
        assert [o["text"] for o in picker["children"]] == ["text", "vision"]
        # The running (here: loading) variant is shown and fixed.
        assert (picker["value"], picker["disabled"]) == ("vision", True)
        assert pill["text"] == "Loading"
        assert pill["className"] == "pill active dot-only"
        assert [c["className"] for c in pill["children"]] == ["dot serious", "word"]
        assert (button["text"], button["disabled"]) == ("Starting…", True)

        name, pill, inflight, button = cells(hostile)
        assert name["text"] == "<b>x</b>"
        assert pill["text"] == "Stopped"
        assert inflight == "–"
        assert (button["text"], button["disabled"]) == ("Start", False)

    def test_badge_words_stay_and_only_everyday_ones_hide_on_phones(self):
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  console.log(JSON.stringify(Object.fromEntries(
    ["stopped", "ready", "loading", "unloading", "shutting_down",
     "cleanup_failed", "other"].map((lifecycle) => {
      const pill = engineBadge(lifecycle);
      return [lifecycle, [pill.children[1].textContent,
                          pill.className.split(" ").includes("dot-only")]];
    }))));
})();
''', [_ok(MULTI)])
        assert output == {
            "stopped": ["Stopped", True],
            "ready": ["Ready", True],
            "loading": ["Loading", True],
            "unloading": ["Stopping", True],
            "shutting_down": ["Shutting down", False],
            "cleanup_failed": ["Cleanup failed", False],
            "other": ["Unknown state", False],
        }

    def test_phone_rules_hide_the_word_visually_only(self):
        # The layout itself is measured in a real browser (P-20261228-02).
        start = CONTROL_HTML.index(".engines .pill.dot-only .word {")
        rule = CONTROL_HTML[start:CONTROL_HTML.index("}", start)]
        assert "clip-path: inset(50%)" in rule
        assert "display" not in rule and "visibility" not in rule
        # Only inside the phone media block, after the rules it overrides.
        media = CONTROL_HTML.rindex("@media", 0, start)
        assert CONTROL_HTML.startswith("@media (max-width: 34rem)", media)
        assert media > CONTROL_HTML.index(".engines .pill { white-space: nowrap; }")
        assert media > CONTROL_HTML.index("  select {")
        # The same block lets a long variant name shrink with its column.
        block = CONTROL_HTML[media:CONTROL_HTML.index("\n  }\n", media)]
        assert ".engines select { width: 100%; max-width: max-content; min-width: 0; }" in block

    def test_start_stop_requests_and_picked_variant(self):
        responses = [_ok(MULTI)] + [_ok(STOPPED)] * 7
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  await rowButton(0).click();          // a is ready: Stop
  await rowButton(2).click();          // <b>x</b> is stopped: Start
  const picker = rowPicker(1);         // qwen stopped now: pick a variant
  picker.value = "vision";
  picker.listeners.get("change")();
  await refresh();                     // a poll keeps the pick
  const kept = rowPicker(1).value;
  await rowButton(1).click();
  console.log(JSON.stringify({
    calls: fetchCalls.map((c) => [c.url, c.options.method || "GET", c.options.body || null,
                                  (c.options.headers || {})["Content-Type"] || null]),
    kept, message: byId("message").textContent,
    remaining: responseQueue.length,
  }));
})();
''', responses)
        assert output["calls"] == [
            ["/api/v1/control/state", "GET", None, None],
            ["/api/v1/control/engines/a", "DELETE", None, None],
            ["/api/v1/control/state", "GET", None, None],
            ["/api/v1/control/engines/%3Cb%3Ex%3C%2Fb%3E", "PUT", None, None],
            ["/api/v1/control/state", "GET", None, None],
            ["/api/v1/control/state", "GET", None, None],
            ["/api/v1/control/engines/qwen", "PUT", '{"variant":"vision"}',
             "application/json"],
            ["/api/v1/control/state", "GET", None, None],
        ]
        assert output["kept"] == "vision"
        assert output["message"] == "qwen (vision) is ready"

    def test_only_the_busy_row_is_locked_while_its_start_runs(self):
        responses = [_ok(STOPPED), _ok(STOPPED), _ok(STOPPED)]
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  const started = rowButton(0).click();
  const during = {
    a: [rowButton(0).textContent, rowButton(0).disabled, rows()[0].children[1].textContent],
    x: [rowButton(2).textContent, rowButton(2).disabled],
    reload: byId("reload").disabled,
    message: byId("message").textContent,
  };
  await started;
  console.log(JSON.stringify({
    during, after: [rowButton(0).textContent, rowButton(0).disabled],
  }));
})();
''', responses)
        assert output == {
            "during": {
                # The badge shows the start before the next poll does.
                "a": ["Starting…", True, "Loading"],
                "x": ["Start", False],
                "reload": False,
                "message": "Starting a…",
            },
            "after": ["Start", False],
        }

    def test_engine_error_names_the_model_as_text(self):
        responses = [
            _ok(STOPPED),
            {"ok": False, "status": 500,
             "data": {"error": {"message": "Model process could not be started"}}},
            _ok(STOPPED),
        ]
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  await rowButton(0).click();
  console.log(JSON.stringify({
    message: byId("message").textContent, className: byId("message").className,
    button: [rowButton(0).textContent, rowButton(0).disabled],
  }));
})();
''', responses)
        assert output == {
            "message": "a: Model process could not be started",
            "className": "error",
            "button": ["Start", False],
        }

    def test_reload_note_names_the_running_engines(self):
        reloaded = {**MULTI, "reload": {
            "added": [], "removed": ["b"], "changed": ["a"],
            "running_changed": True, "running_changed_models": ["a", "b"],
        }}
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  await reloadConfig();
  console.log(JSON.stringify(byId("message").textContent));
})();
''', [_ok(MULTI), _ok(reloaded), _ok(MULTI)])
        assert output == (
            "Config reloaded.\nAdded: none\nRemoved: b\nChanged: a\n"
            "Running on their old settings until their next start: a\n"
            "Removed from the config but still running until you stop "
            "them: b"
        )

    def test_engine_removed_from_config_keeps_a_stop_row(self):
        removed = {**MULTI, "models": ["a"], "variants": {}, "engines": [
            {"model": "qwen", "variant": "vision", "lifecycle": "ready",
             "inflight_requests": 1},
        ]}
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  console.log(JSON.stringify(rows().map((row) => [
    row.children[0].textContent, row.children[1].textContent,
    rowButtonOf(row).textContent,
  ])));
})();
function rowButtonOf(row) { return row.children[3].children[0]; }
''', [_ok(removed)])
        assert output == [
            ["a", "Stopped", "Start"], ["qwen@vision", "Ready", "Stop"],
        ]

    def test_unchanged_state_does_not_rebuild_rows(self):
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  const before = byId("models").children[0];
  render(JSON.parse(JSON.stringify(latestState)));
  const same = byId("models").children[0] === before;
  render({...latestState, engines: []});
  const rebuilt = byId("models").children[0] !== before;
  console.log(JSON.stringify({same, rebuilt}));
})();
''', [_ok(MULTI)])
        assert output == {"same": True, "rebuilt": True}

    def test_single_mode_state_keeps_single_panel(self):
        single = {k: v for k, v in MULTI.items() if k != "multi_engine"}
        single = {**single, "active_model": "a", "engines": []}
        output = _execute(EXTRA + r'''
(async () => {
  await flush();
  console.log(JSON.stringify({
    label: byId("active-label").textContent,
    hidden: byId("unload").hidden === true,
    listClass: byId("models").className,
    texts: byId("models").children.map((n) => n.textContent),
  }));
})();
''', [_ok(single)])
        # applyMode never runs in single mode: fixed markup stays as served.
        assert output == {
            "label": "", "hidden": False, "listClass": "",
            "texts": ["aLoaded", "qwentextActivevision", "<b>x</b>"],
        }
