"""Same-listener runtime control HTTP API and browser panel.

The panel HTML lives in src/control_page.py. CONTROL_HTML is re-exported here.
"""

from __future__ import annotations

import json
import math
from typing import Protocol

from aiohttp import web

from src.control_page import CONTROL_HTML  # re-export; served by dispatch_control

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
