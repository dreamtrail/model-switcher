"""Same-listener runtime control HTTP API and browser panel."""

from __future__ import annotations

import json
import math
from typing import Protocol

from aiohttp import web

from src.page_css import (
    FAVICON_LINK,
    LIGHT_PALETTE_START_CSS,
    PAGE_BASE_REST_CSS,
    HEADINGS_CSS,
    STATUS_DOTS_CSS,
    CARDS_AND_KPI_GRID_CSS,
    FOUR_COLUMN_KPIS_CSS,
    KPI_TILES_CSS,
    KPI_SUBTEXT_CSS,
    KPI_SUBDOT_CSS,
    SECTIONS_CSS,
    NARROW_LAYOUT_CSS,
)

CONTROL_HEADER = "X-Model-Switcher-Control"
CONTROL_HEADER_VALUE = "1"
MAX_CONTROL_BODY = 4096


class ControlController(Protocol):
    """Operations exposed to the HTTP control adapter.

    ``multi_engine`` (optional, default False) enables the per-engine
    routes, served by ``control_start_engine`` and ``control_stop_engine``.
    """

    def control_state(self) -> dict:
        """Return one coherent process-local state snapshot."""

    def control_apply_settings(
        self,
        *,
        automatic_switch: bool,
        quick_switch: bool,
        idle_timeout_seconds: float,
    ) -> str:
        """Atomically apply settings and return a lifecycle outcome kind."""

    async def control_load_model(
        self, model_name: str, variant: str | None = None
    ) -> str:
        """Load a configured model and return a lifecycle outcome kind.

        ``variant`` (variant entries only) makes that variant active first.
        """

    async def control_unload_model(self) -> str:
        """Unload the tracked model and return a lifecycle outcome kind."""

    def control_reload_config(self) -> tuple[str, dict | str | None]:
        """Re-read the config file; return (outcome kind, detail).

        Detail is the reload summary on success and a short error message
        for ``config_invalid``.
        """

    async def control_start_engine(
        self, model_name: str, variant: str | None = None
    ) -> str:
        """Multi-engine mode: start one engine, leaving others running."""

    async def control_stop_engine(self, model_name: str) -> str:
        """Multi-engine mode: stop one engine."""


_METHODS = {
    "/control": ("GET",),
    "/api/v1/control/state": ("GET",),
    "/api/v1/control/settings": ("PUT",),
    "/api/v1/control/model": ("PUT", "DELETE"),
    "/api/v1/control/reload": ("POST",),
}

# Multi-engine mode only: /api/v1/control/engines/{model}.
ENGINES_PREFIX = "/api/v1/control/engines/"
_ENGINE_METHODS = ("PUT", "DELETE")

_OUTCOME_ERRORS = {
    "switch_in_progress": (
        409,
        "A different model is currently loading",
        "switch_in_progress",
    ),
    "swap_superseded": (
        409,
        "Model load was superseded by a newer request",
        "swap_superseded",
    ),
    "model_start_failed": (
        500,
        "Model process could not be started",
        "model_start_failed",
    ),
    "process_cleanup_failed": (
        503,
        "Previous model process could not be stopped",
        "process_cleanup_failed",
    ),
    "shutting_down": (
        503,
        "Model switcher is shutting down",
        "shutting_down",
    ),
    "queue_full": (
        503,
        "Swap in progress, try again shortly",
        None,
    ),
    "swap_timeout": (504, "Model swap timed out", "swap_timeout"),
    "control_busy": (
        409,
        "A model lifecycle operation is already in progress",
        "control_busy",
    ),
    "automatic_switch_disabled": (
        409,
        "Automatic model switching is disabled",
        "automatic_switch_disabled",
    ),
    "several_engines_running": (
        409,
        "Several engines are running; stop one with "
        "DELETE /api/v1/control/engines/{model}",
        "several_engines_running",
    ),
    "setting_not_supported": (
        400,
        "automatic_switch and quick_switch are not available in "
        "multi-engine mode",
        "setting_not_supported",
    ),
}


def _error_payload(message: str, code: str | None) -> dict:
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "param": None,
            "code": code,
        }
    }


def _error(status: int, message: str, code: str | None) -> web.Response:
    return web.json_response(_error_payload(message, code), status=status)


def _outcome_error(kind: str) -> web.Response:
    status, message, code = _OUTCOME_ERRORS[kind]
    return _error(status, message, code)


def _state_response(controller: ControlController) -> web.Response:
    return web.json_response(
        controller.control_state(),
        headers={"Cache-Control": "no-store"},
    )


async def _read_limited(request: web.Request, limit: int) -> bytes | None:
    """Read at most limit bytes, returning None if the request is larger."""
    if request.content_length is not None and request.content_length > limit:
        return None
    body = bytearray()
    while len(body) <= limit:
        chunk = await request.content.read(limit + 1 - len(body))
        if not chunk:
            return bytes(body)
        body.extend(chunk)
    return None


def _reject_json_constant(value: str) -> None:
    raise ValueError(value)


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _unsupported_media_type() -> web.Response:
    return _error(
        415,
        "Content-Type must be application/json",
        "unsupported_media_type",
    )


def _too_large() -> web.Response:
    return _error(
        413,
        "Control request body is too large",
        "control_request_too_large",
    )


async def _read_json(request: web.Request) -> tuple[object | None, web.Response | None]:
    if request.content_type != "application/json":
        return None, _unsupported_media_type()
    body = await _read_limited(request, MAX_CONTROL_BODY)
    if body is None:
        return None, _too_large()
    return _parse_json(body)


def _parse_json(body: bytes) -> tuple[object | None, web.Response | None]:
    try:
        return json.loads(
            body,
            parse_constant=_reject_json_constant,
            object_pairs_hook=_unique_json_object,
        ), None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None, _error(
            400,
            "Invalid control request",
            "invalid_control_request",
        )


def _valid_idle_timeout(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value) and value >= 0
    except (OverflowError, TypeError):
        return False


def _mutation_forbidden(request: web.Request) -> web.Response | None:
    if request.headers.get(CONTROL_HEADER) == CONTROL_HEADER_VALUE:
        return None
    return _error(
        403,
        "Control mutation header is required",
        "control_request_forbidden",
    )


async def _put_settings(
    request: web.Request, controller: ControlController
) -> web.Response:
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    data, error = await _read_json(request)
    if error is not None:
        return error
    expected = {
        "automatic_switch",
        "quick_switch",
        "idle_timeout_seconds",
    }
    if not isinstance(data, dict) or set(data) != expected:
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    automatic_switch = data["automatic_switch"]
    quick_switch = data["quick_switch"]
    idle_timeout = data["idle_timeout_seconds"]
    valid_timeout = _valid_idle_timeout(idle_timeout)
    if (
        not isinstance(automatic_switch, bool)
        or not isinstance(quick_switch, bool)
        or not valid_timeout
    ):
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    outcome = controller.control_apply_settings(
        automatic_switch=automatic_switch,
        quick_switch=quick_switch,
        idle_timeout_seconds=float(idle_timeout),
    )
    if outcome != "success":
        return _outcome_error(outcome)
    return _state_response(controller)


async def _put_model(
    request: web.Request, controller: ControlController
) -> web.Response:
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    data, error = await _read_json(request)
    if error is not None:
        return error
    if (
        not isinstance(data, dict)
        or set(data) not in ({"model"}, {"model", "variant"})
        or not isinstance(data["model"], str)
        or not data["model"]
        or (
            "variant" in data
            and (not isinstance(data["variant"], str) or not data["variant"])
        )
    ):
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    model_name = data["model"]
    if "variant" in data:
        variant = data["variant"]
        outcome = await controller.control_load_model(model_name, variant)
    else:
        variant = None
        outcome = await controller.control_load_model(model_name)
    return _load_response(controller, outcome, model_name, variant)


def _load_response(
    controller: ControlController,
    outcome: str,
    model_name: str,
    variant: str | None,
) -> web.Response:
    """Response for a model or engine load outcome."""
    if outcome == "unknown_model":
        return _error(404, f"Unknown model: {model_name}", "unknown_model")
    if outcome == "unknown_variant":
        return _error(
            404,
            f"Unknown variant for model {model_name}: {variant}",
            "unknown_variant",
        )
    if outcome == "model_has_no_variants":
        return _error(
            400,
            f"Model {model_name} has no variants",
            "model_has_no_variants",
        )
    if outcome != "success":
        return _outcome_error(outcome)
    return _state_response(controller)


async def _put_engine(
    request: web.Request, controller: ControlController, model_name: str
) -> web.Response:
    """Start one engine; the optional JSON body is ``{"variant": v}``."""
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    body = await _read_limited(request, MAX_CONTROL_BODY)
    if body is None:
        return _too_large()
    variant = None
    if body:
        if request.content_type != "application/json":
            return _unsupported_media_type()
        data, error = _parse_json(body)
        if error is not None:
            return error
        if (
            not isinstance(data, dict)
            or set(data) not in (set(), {"variant"})
            or (
                "variant" in data
                and (
                    not isinstance(data["variant"], str)
                    or not data["variant"]
                )
            )
        ):
            return _error(
                400, "Invalid control request", "invalid_control_request"
            )
        variant = data.get("variant")
    outcome = await controller.control_start_engine(model_name, variant)
    return _load_response(controller, outcome, model_name, variant)


async def _delete_engine(
    request: web.Request, controller: ControlController, model_name: str
) -> web.Response:
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    body = await _read_limited(request, 0)
    if body is None or body:
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    outcome = await controller.control_stop_engine(model_name)
    if outcome == "unknown_model":
        return _error(404, f"Unknown model: {model_name}", "unknown_model")
    if outcome != "success":
        return _outcome_error(outcome)
    return _state_response(controller)


async def _dispatch_engine(
    request: web.Request, controller: ControlController
) -> web.Response:
    """Route /api/v1/control/engines/{model} (multi-engine mode only)."""
    model_name = request.path[len(ENGINES_PREFIX):]
    if (
        not getattr(controller, "multi_engine", False)
        or not model_name
        or "/" in model_name
    ):
        return _error(
            404, "Control route not found", "control_route_not_found"
        )
    if request.method not in _ENGINE_METHODS:
        response = _error(405, "Method not allowed", "method_not_allowed")
        response.headers["Allow"] = ", ".join(_ENGINE_METHODS)
        return response
    if request.method == "PUT":
        return await _put_engine(request, controller, model_name)
    return await _delete_engine(request, controller, model_name)


async def _delete_model(
    request: web.Request, controller: ControlController
) -> web.Response:
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    body = await _read_limited(request, 0)
    if body is None or body:
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    outcome = await controller.control_unload_model()
    if outcome != "success":
        return _outcome_error(outcome)
    return _state_response(controller)


async def _post_reload(
    request: web.Request, controller: ControlController
) -> web.Response:
    forbidden = _mutation_forbidden(request)
    if forbidden is not None:
        return forbidden
    body = await _read_limited(request, 0)
    if body is None or body:
        return _error(
            400, "Invalid control request", "invalid_control_request"
        )
    outcome, detail = controller.control_reload_config()
    if outcome == "config_invalid":
        return _error(
            400, f"Config not reloaded: {detail}", "config_invalid"
        )
    if outcome != "success":
        return _outcome_error(outcome)
    return web.json_response(
        {**controller.control_state(), "reload": detail},
        headers={"Cache-Control": "no-store"},
    )


async def dispatch_control(
    request: web.Request, controller: ControlController
) -> web.Response | None:
    """Handle a reserved control route, or return None when not reserved."""
    path = request.path
    recognized = _METHODS.get(path)
    if recognized is None:
        if path.startswith(ENGINES_PREFIX):
            return await _dispatch_engine(request, controller)
        if path == "/api/v1/control" or path.startswith(
            "/api/v1/control/"
        ):
            return _error(
                404, "Control route not found", "control_route_not_found"
            )
        return None

    if request.method not in recognized:
        response = _error(405, "Method not allowed", "method_not_allowed")
        response.headers["Allow"] = ", ".join(recognized)
        return response

    if path == "/control":
        return web.Response(
            text=CONTROL_HTML,
            content_type="text/html",
            charset="utf-8",
            headers={"Cache-Control": "no-store"},
        )
    if path == "/api/v1/control/state":
        return _state_response(controller)
    if path == "/api/v1/control/settings":
        return await _put_settings(request, controller)
    if path == "/api/v1/control/reload":
        return await _post_reload(request, controller)
    if request.method == "PUT":
        return await _put_model(request, controller)
    return await _delete_model(request, controller)


CONTROL_HTML = (
    """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Model Switcher — Control</title>
"""
    + FAVICON_LINK
    + """<style>
  /* Palette, type, and card styles copied from the /stats page (STATS_HTML
     in src/stats.py); a shared stylesheet is deferred to P-20260925-05. */
"""
    + LIGHT_PALETTE_START_CSS
    + """    --on-accent: #ffffff;
"""
    + PAGE_BASE_REST_CSS
    + """  .top { margin-bottom: 1.25rem; }
"""
    + HEADINGS_CSS
    + """  .subtitle a, noscript a { color: inherit; text-underline-offset: 2px; }
  .subtitle a:hover { color: var(--accent); }
"""
    + STATUS_DOTS_CSS
    + CARDS_AND_KPI_GRID_CSS
    + FOUR_COLUMN_KPIS_CSS
    + KPI_TILES_CSS
    + """  .tile .value.name {
    font-size: 1.15rem; line-height: 1.6; letter-spacing: 0;
    white-space: normal; overflow-wrap: anywhere;
  }
"""
    + KPI_SUBTEXT_CSS
    + KPI_SUBDOT_CSS
    + SECTIONS_CSS
    + """  .body { padding: 0.1rem 1.25rem 1.1rem; }
  .models { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-bottom: 0.9rem; }
  button {
    display: inline-flex; align-items: center; gap: 0.45rem;
    padding: 0.4rem 0.85rem; border-radius: 8px;
    border: 1px solid var(--ring); background: var(--surface); color: var(--ink);
    font: inherit; font-size: 0.875rem; cursor: pointer;
  }
  button:hover:not(:disabled) { background: var(--wash); border-color: var(--baseline); }
  button:focus-visible, input:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  button:disabled { opacity: 0.55; cursor: default; }
  button.primary { background: var(--accent); border-color: var(--accent); color: var(--on-accent); }
  button.primary:hover:not(:disabled) { background: var(--accent); filter: brightness(1.08); }
  button.model.loaded { border-color: var(--good); font-weight: 600; }
  .pill {
    display: inline-flex; align-items: center; gap: 0.3rem;
    padding: 0.05rem 0.5rem 0.05rem 0.4rem; border-radius: 999px;
    background: var(--good-tint); color: var(--ink-2);
    font-size: 0.7rem; font-weight: 500;
  }
  .pill .dot { width: 0.4rem; height: 0.4rem; }
  .pill.active { background: var(--wash); }
  .variant-group {
    display: inline-flex; flex-wrap: wrap; align-items: center; gap: 0.35rem;
    padding: 0.2rem 0.3rem 0.2rem 0.6rem; border-radius: 10px;
    border: 1px dashed var(--ring);
  }
  .variant-group .group-name { color: var(--ink-2); font-size: 0.8rem; }
  /* Multi-engine mode: one table row per model (same table look as /stats). */
  .engines { margin-bottom: 0.9rem; overflow-x: auto; }
  .engines table {
    width: 100%; border-collapse: separate; border-spacing: 0;
    font-variant-numeric: tabular-nums; font-size: 0.875rem;
  }
  .engines th, .engines td { padding: 0.5rem 0.75rem; text-align: left; vertical-align: middle; }
  .engines th:first-child, .engines td:first-child { padding-left: 0; }
  .engines th:last-child, .engines td:last-child { padding-right: 0; text-align: right; }
  .engines th {
    color: var(--ink-2); font-size: 0.75rem; font-weight: 500;
    padding-top: 0.2rem; border-bottom: 1px solid var(--hairline);
    white-space: nowrap;
  }
  .engines tbody td { border-bottom: 1px solid var(--hairline); }
  .engines tbody tr:last-child td { border-bottom: none; }
  .engines .num { text-align: right; }
  /* Fixed side columns so rows do not shift as states change. */
  .engines th:nth-child(2) { width: 9.5rem; }
  .engines th:nth-child(3) { width: 5.5rem; }
  .engines th:nth-child(4) { width: 7.5rem; }
  @media (max-width: 34rem) {
    .engines th:nth-child(n) { width: auto; }
    .engines th, .engines td { padding-left: 0.4rem; padding-right: 0.4rem; }
  }
  .engine-name { display: flex; flex-wrap: wrap; align-items: center; gap: 0.35rem 0.6rem; overflow-wrap: anywhere; }
  .engines .pill { white-space: nowrap; }
  .engines button { white-space: nowrap; }
  select {
    padding: 0.3rem 0.45rem; border-radius: 8px;
    border: 1px solid var(--ring); background: var(--plane); color: var(--ink);
    font: inherit; font-size: 0.8rem;
  }
  select:disabled { opacity: 0.55; }
  select:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  .setting {
    display: flex; align-items: center; gap: 0.6rem; margin: 0 0 0.75rem;
    color: var(--ink-2); font-size: 0.9rem;
  }
  input[type="checkbox"] { width: 1rem; height: 1rem; margin: 0; accent-color: var(--accent); }
  input[type="number"] {
    width: 9rem; padding: 0.35rem 0.55rem; border-radius: 8px;
    border: 1px solid var(--ring); background: var(--plane); color: var(--ink);
    font: inherit; font-size: 0.875rem; font-variant-numeric: tabular-nums;
  }
  #message { min-height: 1.5rem; margin: 0; color: var(--ink-2); font-size: 0.875rem; white-space: pre-wrap; }
  #message.error {
    display: inline-block; padding: 0.25rem 0.7rem; border-radius: 8px;
    background: var(--critical-tint); color: var(--ink);
  }
  #message.error::before {
    content: ""; display: inline-block; width: 0.5rem; height: 0.5rem;
    margin-right: 0.45rem; border-radius: 50%; background: var(--critical);
    vertical-align: 0.05em;
  }
"""
    + NARROW_LAYOUT_CSS
    + """</style>
</head>
<body>
<main>
<header class="top">
  <h1>Model Switcher</h1>
  <p class="subtitle">Control panel · <a href="/stats">Statistics</a></p>
</header>
<section class="kpis" aria-label="Status">
  <div class="card tile">
    <div class="label">Lifecycle</div>
    <div id="lifecycle" class="value">–</div>
    <div class="sub"><span id="lifecycle-dot" class="dot"></span><span id="lifecycle-sub">–</span></div>
  </div>
  <div class="card tile">
    <div id="active-label" class="label">Active model</div>
    <div id="active-model" class="value name">–</div>
    <div id="active-sub" class="sub">serving requests</div>
  </div>
  <div class="card tile">
    <div id="pending-label" class="label">Pending model</div>
    <div id="pending-model" class="value name">–</div>
    <div id="pending-sub" class="sub">loading next</div>
  </div>
  <div class="card tile">
    <div class="label">In-flight requests</div>
    <div id="inflight" class="value">–</div>
    <div class="sub">running now</div>
  </div>
</section>
<section class="card section">
  <h2>Models</h2>
  <div class="body">
    <div id="models" class="models"></div>
    <button id="unload" type="button">Unload active model</button>
    <button id="reload" type="button">Reload config</button>
  </div>
</section>
<section class="card section">
  <h2>Runtime settings</h2>
  <div class="body">
    <label id="automatic-switch-setting" class="setting"><input id="automatic-switch" type="checkbox"> Let requests switch away from the running model</label>
    <label id="quick-switch-setting" class="setting"><input id="quick-switch" type="checkbox"> Let a newer target supersede a pending load</label>
    <label class="setting">Idle timeout (seconds) <input id="idle-timeout" type="number" min="0" step="any"></label>
    <button id="save-settings" class="primary" type="button">Apply settings</button>
  </div>
</section>
<p id="message" role="status"></p>
<noscript><p>JavaScript is required. State JSON is available at <a href="/api/v1/control/state">/api/v1/control/state</a>.</p></noscript>
</main>
<script>
"use strict";
const API = "/api/v1/control";
const DASH = "–";
let latestState = null;
let mutating = false;
// Multi-engine mode (state.multi_engine === true): one row per model with
// its own Start/Stop; a row is locked only while its engine is busy.
let multiMode = false;
const engineBusy = new Map();   // model -> "start" | "stop" request in flight
const variantPicks = {};        // model -> variant picked in its row
let engineSignature = null;     // rows are rebuilt only when this changes
let pickers = [];

function byId(id) { return document.getElementById(id); }
function text(id, value) {
  const node = byId(id);
  if (node) node.textContent = value == null ? DASH : String(value);
}
function setMessage(value, failed) {
  const node = byId("message");
  if (!node) return;
  node.textContent = value || "";
  node.className = failed ? "error" : "";
}
function setDisabled(disabled) {
  const controls = document.querySelectorAll("button, input");
  for (const control of controls) control.disabled = disabled || control.engineLocked === true;
  for (const picker of pickers) picker.disabled = disabled || picker.engineLocked === true;
}
function setLabel(node, value) {
  if (typeof node.setAttribute === "function") node.setAttribute("aria-label", value);
}
// Lifecycle value -> [status dot tone, plain-language sub-line].
const LIFECYCLE = {
  ready: ["good", "Serving"],
  loading: ["serious", "Loading a model"],
  unloading: ["serious", "Unloading"],
  idle: ["", "No model loaded"],
  shutting_down: ["serious", "Shutting down"],
  cleanup_failed: ["critical", "Cleanup failed"],
};
function renderLifecycle(value) {
  // Multi mode runs engines, not one loaded model.
  const known = multiMode && value === "idle" ? ["", "No engine running"]
    : LIFECYCLE[value] || ["", value == null ? DASH : "Unknown state"];
  const dot = byId("lifecycle-dot");
  if (dot) dot.className = known[0] ? "dot " + known[0] : "dot";
  text("lifecycle-sub", known[1]);
}
function statusPill(word, loaded) {
  const pill = document.createElement("span");
  pill.className = loaded ? "pill" : "pill active";
  const dot = document.createElement("span");
  dot.className = loaded ? "dot good" : "dot";
  pill.appendChild(dot);
  const label = document.createElement("span");
  label.textContent = word;
  pill.appendChild(label);
  return pill;
}
function modelButton(name, loaded, active) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = loaded ? "model loaded" : "model";
  const label = document.createElement("span");
  label.textContent = name;
  button.appendChild(label);
  // "Loaded": this process serves requests now. "Active": the variant that
  // requests for the model name go to (shown when it is not loaded).
  if (loaded) button.appendChild(statusPill("Loaded", true));
  else if (active) button.appendChild(statusPill("Active", false));
  return button;
}
function variantGroup(name, group, state) {
  const box = document.createElement("div");
  box.className = "variant-group";
  const title = document.createElement("span");
  title.className = "group-name";
  title.textContent = name;
  box.appendChild(title);
  for (const variant of Array.isArray(group.variants) ? group.variants : []) {
    const id = name + "@" + String(variant);
    const button = modelButton(
      String(variant), id === state.active_model, variant === group.active
    );
    button.disabled = mutating;
    button.addEventListener("click", function () {
      loadVariant(name, String(variant));
    });
    box.appendChild(button);
  }
  return box;
}
function render(state) {
  if (!state || typeof state !== "object") return;
  latestState = state;
  const multi = state.multi_engine === true;
  if (multi !== multiMode) applyMode(multi);
  text("lifecycle", state.lifecycle);
  renderLifecycle(state.lifecycle);
  if (multi) {
    const engines = engineEntries(state);
    text("active-model", engines.filter((e) => e.lifecycle === "ready").length);
    text("pending-model", engines.filter((e) => e.lifecycle === "loading").length);
  } else {
    text("active-model", state.active_model);
    text("pending-model", state.pending_model);
  }
  text("inflight", state.inflight_requests);
  const settings = state.settings || {};
  byId("automatic-switch").checked = settings.automatic_switch === true;
  byId("quick-switch").checked = settings.quick_switch === true;
  byId("idle-timeout").value = String(settings.idle_timeout_seconds ?? 0);
  if (multi) {
    renderEngines(state);
    setDisabled(mutating);
    return;
  }
  const list = byId("models");
  list.textContent = "";
  const groups = state.variants && typeof state.variants === "object" ? state.variants : {};
  for (const name of Array.isArray(state.models) ? state.models : []) {
    const group = Object.prototype.hasOwnProperty.call(groups, name) ? groups[name] : null;
    if (group && typeof group === "object") {
      list.appendChild(variantGroup(String(name), group, state));
      continue;
    }
    const button = modelButton(String(name), name === state.active_model, false);
    button.disabled = mutating;
    button.addEventListener("click", function () { loadModel(String(name)); });
    list.appendChild(button);
  }
  setDisabled(mutating);
}
// Tile words per mode; multi mode counts engines instead of naming one.
const TILE_WORDS = {
  false: {"active-label": "Active model", "active-sub": "serving requests",
          "pending-label": "Pending model", "pending-sub": "loading next"},
  true: {"active-label": "Running engines", "active-sub": "ready now",
         "pending-label": "Loading", "pending-sub": "starting now"},
};
function applyMode(multi) {
  multiMode = multi;
  engineSignature = null;
  pickers = [];
  const words = TILE_WORDS[multi];
  for (const id of Object.keys(words)) text(id, words[id]);
  for (const id of ["active-model", "pending-model"]) {
    const node = byId(id);
    if (node) node.className = multi ? "value" : "value name";
  }
  // Per-row Stop replaces Unload; switch settings do not apply.
  for (const id of ["unload", "automatic-switch-setting", "quick-switch-setting"]) {
    const node = byId(id);
    if (node) node.hidden = multi;
  }
  const list = byId("models");
  if (list) {
    list.className = multi ? "engines" : "models";
    list.textContent = "";
  }
}
function engineEntries(state) {
  return Array.isArray(state.engines)
    ? state.engines.filter((entry) => entry && typeof entry === "object")
    : [];
}
// Engine lifecycle -> [status dot tone, badge word]; no entry is "Stopped".
const ENGINE_STATE = {
  stopped: ["", "Stopped"],
  ready: ["good", "Ready"],
  loading: ["serious", "Loading"],
  unloading: ["serious", "Stopping"],
  shutting_down: ["serious", "Shutting down"],
  cleanup_failed: ["critical", "Cleanup failed"],
};
const ENGINE_LOCKED = new Set(["loading", "unloading", "shutting_down"]);
function engineBadge(lifecycle) {
  const known = ENGINE_STATE[lifecycle] || ["", "Unknown state"];
  const pill = document.createElement("span");
  pill.className = lifecycle === "ready" ? "pill" : "pill active";
  const dot = document.createElement("span");
  dot.className = known[0] ? "dot " + known[0] : "dot";
  pill.appendChild(dot);
  const label = document.createElement("span");
  label.textContent = known[1];
  pill.appendChild(label);
  return pill;
}
function cell(tag, className) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  return node;
}
function variantPicker(name, group, entry, locked, keyed) {
  const variants = (Array.isArray(group.variants) ? group.variants : []).map(String);
  const running = entry && entry.variant != null ? String(entry.variant) : null;
  // A reload may have removed the running variant; still show it.
  if (running != null && !variants.includes(running)) variants.push(running);
  const saved = variantPicks[name];
  const picked = running != null ? running
    : variants.includes(saved) ? saved
    : group.active != null ? String(group.active) : variants[0];
  const picker = document.createElement("select");
  setLabel(picker, "Variant of " + name);
  for (const variant of variants) {
    const option = document.createElement("option");
    option.value = variant;
    option.textContent = variant;
    picker.appendChild(option);
  }
  picker.value = picked;
  // The running variant is fixed until the engine stops.
  picker.engineLocked = locked || entry != null;
  picker.controlKey = "pick:" + name;
  keyed.push(picker);
  picker.addEventListener("change", function () { variantPicks[name] = picker.value; });
  pickers.push(picker);
  return picker;
}
function engineRow(name, group, entry, keyed) {
  const row = document.createElement("tr");
  const lifecycle = entry ? String(entry.lifecycle) : "stopped";
  const pending = engineBusy.get(name);
  const locked = pending !== undefined || ENGINE_LOCKED.has(lifecycle);
  const nameCell = cell("td");
  const nameBox = cell("div", "engine-name");
  const label = document.createElement("span");
  // An engine whose model left the config keeps a row (to stop it); its
  // variant, if any, is named since there is no picker.
  label.textContent = !group && entry && entry.variant != null
    ? name + "@" + String(entry.variant) : name;
  nameBox.appendChild(label);
  const picker = group ? variantPicker(name, group, entry, locked, keyed) : null;
  if (picker) nameBox.appendChild(picker);
  nameCell.appendChild(nameBox);
  row.appendChild(nameCell);
  const stateCell = cell("td");
  // A request just sent shows its effect before the next poll does.
  const shown = pending === "start" && !entry ? "loading"
    : pending === "stop" && lifecycle === "ready" ? "unloading" : lifecycle;
  stateCell.appendChild(engineBadge(shown));
  row.appendChild(stateCell);
  const inflight = cell("td", "num");
  inflight.textContent = entry ? String(entry.inflight_requests ?? 0) : DASH;
  row.appendChild(inflight);
  const actionCell = cell("td");
  const button = document.createElement("button");
  button.type = "button";
  const stop = entry != null && lifecycle !== "loading";
  const words = pending === "start" || lifecycle === "loading" ? "Starting…"
    : pending === "stop" || lifecycle === "unloading" ? "Stopping…"
    : stop ? "Stop" : "Start";
  button.textContent = words;
  setLabel(button, words.replace("…", "") + " " + name);
  button.engineLocked = locked;
  button.controlKey = "action:" + name;
  keyed.push(button);
  button.addEventListener("click", function () {
    return stop ? stopEngine(name) : startEngine(name, picker ? picker.value : null);
  });
  actionCell.appendChild(button);
  row.appendChild(actionCell);
  return row;
}
function renderEngines(state) {
  const list = byId("models");
  if (!list) return;
  const groups = state.variants && typeof state.variants === "object" ? state.variants : {};
  const models = Array.isArray(state.models) ? state.models.map(String) : [];
  const entries = {};
  for (const entry of engineEntries(state)) {
    const name = String(entry.model);
    entries[name] = entry;
    // Still running after a reload removed it from the config.
    if (!models.includes(name)) models.push(name);
  }
  const signature = JSON.stringify([models, groups, entries, Array.from(engineBusy)]);
  if (signature === engineSignature) return;
  engineSignature = signature;
  // Keep keyboard focus on the same control across a rebuild.
  const focused = document.activeElement;
  const focusKey = focused ? focused.controlKey : undefined;
  list.textContent = "";
  pickers = [];
  const keyed = [];
  const table = document.createElement("table");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  for (const [title, className] of [["Model", ""], ["State", ""], ["In flight", "num"], ["Action", ""]]) {
    const th = cell("th", className);
    th.textContent = title;
    headRow.appendChild(th);
  }
  head.appendChild(headRow);
  table.appendChild(head);
  const body = document.createElement("tbody");
  for (const name of models) {
    const group = Object.prototype.hasOwnProperty.call(groups, name) ? groups[name] : null;
    body.appendChild(engineRow(
      name, group && typeof group === "object" ? group : null,
      Object.prototype.hasOwnProperty.call(entries, name) ? entries[name] : null, keyed
    ));
  }
  table.appendChild(body);
  list.appendChild(table);
  if (focusKey !== undefined) {
    const match = keyed.find((node) => node.controlKey === focusKey);
    if (match && typeof match.focus === "function") match.focus();
  }
}
async function decode(response) {
  let data = null;
  try { data = await response.json(); } catch (error) { /* handled below */ }
  if (!response.ok) {
    const detail = data && data.error && data.error.message;
    throw new Error(detail || ("HTTP " + response.status));
  }
  return data;
}
async function refresh() {
  try {
    const response = await fetch(API + "/state", {cache: "no-store"});
    render(await decode(response));
  } catch (error) {
    setMessage(error instanceof Error ? error.message : String(error), true);
  }
}
async function mutate(path, method, body, describe) {
  if (mutating) return;
  mutating = true;
  setDisabled(true);
  setMessage("Working…", false);
  const options = {
    method: method,
    headers: {"X-Model-Switcher-Control": "1"},
  };
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(API + path, options);
    const data = await decode(response);
    render(data);
    setMessage(describe ? describe(data) : "Updated", false);
  } catch (error) {
    setMessage(error instanceof Error ? error.message : String(error), true);
  } finally {
    mutating = false;
    setDisabled(false);
    await refresh();
  }
}
function loadModel(name) { return mutate("/model", "PUT", {model: name}); }
function loadVariant(name, variant) {
  return mutate("/model", "PUT", {model: name, variant: variant});
}
function unloadModel() { return mutate("/model", "DELETE"); }
// One engine's Start or Stop; other rows stay usable while it runs.
async function engineAction(name, method, body, done) {
  if (mutating || engineBusy.has(name)) return;
  engineBusy.set(name, method === "PUT" ? "start" : "stop");
  setMessage((method === "PUT" ? "Starting " : "Stopping ") + name + "…", false);
  if (latestState) render(latestState);
  const options = {method: method, headers: {"X-Model-Switcher-Control": "1"}};
  if (body !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(body);
  }
  try {
    const response = await fetch(API + "/engines/" + encodeURIComponent(name), options);
    const data = await decode(response);
    engineBusy.delete(name);
    render(data);
    setMessage(done, false);
  } catch (error) {
    engineBusy.delete(name);
    setMessage(name + ": " + (error instanceof Error ? error.message : String(error)), true);
  } finally {
    engineBusy.delete(name);
    await refresh();
  }
}
function startEngine(name, variant) {
  if (variant == null) return engineAction(name, "PUT", undefined, name + " is ready");
  return engineAction(name, "PUT", {variant: variant}, name + " (" + variant + ") is ready");
}
function stopEngine(name) { return engineAction(name, "DELETE", undefined, name + " stopped"); }
function listOrNone(values) {
  return Array.isArray(values) && values.length ? values.map(String).join(", ") : "none";
}
// Plain-text summary of a reload response (shown in #message).
function reloadSummary(data) {
  const summary = data && data.reload && typeof data.reload === "object" ? data.reload : {};
  const lines = [
    "Config reloaded.",
    "Added: " + listOrNone(summary.added),
    "Removed: " + listOrNone(summary.removed),
    "Changed: " + listOrNone(summary.changed),
  ];
  const runningChanged = Array.isArray(summary.running_changed_models)
    ? summary.running_changed_models.map(String) : [];
  if (runningChanged.length) {
    // Multi-engine mode: name each running engine the reload affected.
    const removed = Array.isArray(summary.removed) ? summary.removed.map(String) : [];
    const kept = runningChanged.filter((name) => !removed.includes(name));
    const gone = runningChanged.filter((name) => removed.includes(name));
    if (kept.length) lines.push("Running on their old settings until their next start: " + kept.join(", "));
    if (gone.length) lines.push("Removed from the config but still running until you stop them: " + gone.join(", "));
  } else if (summary.running_changed === true) {
    const removed = Array.isArray(summary.removed) ? summary.removed : [];
    if (data.active_model != null && removed.includes(data.active_model)) {
      lines.push("The running model was removed from the config; it keeps serving until you switch or unload it.");
    } else {
      lines.push("The running model keeps its old settings until its next start.");
    }
  }
  return lines.join("\\n");
}
function reloadConfig() { return mutate("/reload", "POST", undefined, reloadSummary); }
function saveSettings() {
  if (!latestState) return;
  const timeout = Number(byId("idle-timeout").value);
  return mutate("/settings", "PUT", {
    automatic_switch: byId("automatic-switch").checked,
    quick_switch: byId("quick-switch").checked,
    idle_timeout_seconds: timeout,
  });
}
byId("unload").addEventListener("click", unloadModel);
byId("reload").addEventListener("click", reloadConfig);
byId("save-settings").addEventListener("click", saveSettings);
refresh();
setInterval(refresh, 3000);
</script>
</body>
</html>
"""
)
