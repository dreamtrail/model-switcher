"""Basalt compatibility contracts for plan P-20261219-01.

The deterministic fixtures follow jesdga95/basalt at release v0.9.0
(tag e013a79, 2026-12-18); copies of the files read are saved in
``artifacts/P-20261219-01/web-researcher-2NN-*.txt``:
- launch ``bin/basalt serve MODEL.basalt [--python PY] [server args...]``;
  the C++ launcher makes the model path absolute, enters its install
  folder, adds ``--engine-bin`` and ``execvp``s the Python server (same
  PID), passing the other flags through: ``src/program/cli/serve.cpp``
- ``--alias NAME`` is the name the API reports; ``--host`` defaults to
  127.0.0.1 and ``--port`` to 8080: ``serve/server.py``,
  ``docs/configuration/index.md``
- with one model, a request ``model`` it does not know is still served
  and the reply names the served model: ``serve/handler.py``
- the server listens before the model is checked; ``/health`` answers 503
  ``{"status": "starting", ...}`` with ``Retry-After`` while it registers,
  then 200 with ``"loaded": false`` and ``"loading": true`` while the
  weights load (default ``--health-loading 200``), then ``"loaded": true``
  (``loaded()`` is ``engine.alive()``): ``serve/handler.py``,
  ``serve/service_core.py``, ``serve/engine/process.py``
- ``protocol_version = "HTTP/1.0"``: SSE ends by closing the connection;
  SSE is ``data:`` frames, ``: keep-alive`` comments, ``data: [DONE]``:
  ``serve/handler.py``, ``serve/handler_chat.py``
- the finish chunk carries llama.cpp-style ``timings`` (``prompt_n`` is the
  prompt minus ``cache_n``; ``predicted_ms`` is the engine's decode time)
  and ``usage``; with ``stream_options.include_usage`` its ``usage`` is
  ``null`` and a ``choices: []`` chunk with ``usage`` follows. Non-stream
  bodies carry both: ``serve/api/openai.py``, ``request_timings`` in
  ``serve/service_core.py``
- without an API key, a ``/v1`` POST from another site's page (``Origin``)
  gets 403 and a ``[server] error: refused a request from web page ...``
  line on stdout: ``serve/handler.py``, ``serve/security.py``
- log lines ``[server] {label:<8} {text}`` (``tagged()``, stdout) and the
  literal ``[server] error: ...`` / ``[server] warning: ...``:
  ``serve/util/console.py``, ``serve/server.py``
- SIGTERM becomes ``KeyboardInterrupt`` (later TERMs ignored); the server
  prints ``[server] stopping (Ctrl+C again to force)``, closes the engine
  (QUIT, up to 20 s, then terminate and kill, 20 s each), prints
  ``[server] stopped``, and a 10 s timer ends the process:
  ``serve/server.py``, ``serve/engine/process.py``

Tests use a loopback fake launched through the ``config.example.yaml``
recipe as a real subprocess (a fake ``basalt`` on ``PATH``) and never
install Basalt, download models, or need a GPU.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import shlex
import sys
import time

import aiohttp
from aiohttp.test_utils import TestClient, TestServer
import yaml

from src.config import load_config
import src.process_manager as pm
from src.swapper import Swapper


BASALT_VERSION = "v0.9.0"
BASALT_TAG = "e013a79"

USAGE = {
    "prompt_tokens": 300,
    "completion_tokens": 10,
    "total_tokens": 310,
    "prompt_tokens_details": {"cached_tokens": 256},
    "completion_tokens_details": {"reasoning_tokens": 2},
}
# request_timings: prompt_n is the prompt minus cache_n (300 - 256).
TIMINGS = {
    "cache_n": 256,
    "prompt_n": 44,
    "prompt_ms": 88.0,
    "prompt_per_token_ms": 2.0,
    "prompt_per_second": 500.0,
    "predicted_n": 10,
    "predicted_ms": 40.0,
    "predicted_per_token_ms": 4.0,
    "predicted_per_second": 250.0,
}


# A Basalt-shaped stdlib server installed as a fake ``basalt`` on PATH. It
# plays the launcher and the Python server it execs (one process).
# STATE_DIR is substituted when the script is written.
FAKE_BASALT = r'''
import argparse, json, os, signal, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_DIR = __STATE_DIR__
LABEL_WIDTH = 8
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")


def tagged(label, text):
    # serve/util/console.py
    return f"[server] {label:<{LABEL_WIDTH}} {text}"


def note(name, payload):
    with open(os.path.join(STATE_DIR, name), "a") as out:
        out.write(json.dumps(payload) + "\n")


if sys.argv[1:2] != ["serve"]:
    print("[basalt] error: usage: basalt serve --config FILE | MODEL.basalt",
          file=sys.stderr)
    sys.exit(2)
parser = argparse.ArgumentParser(prog="basalt serve")
parser.add_argument("model_file", nargs="?")
parser.add_argument("--model")
parser.add_argument("--alias")
parser.add_argument("--host", default="127.0.0.1")
parser.add_argument("--port", type=int, default=8080)
parser.add_argument("--health-loading", default="200")
args = parser.parse_args(sys.argv[2:])
model_path = os.path.abspath(args.model_file or args.model)
served = args.alias or os.path.basename(model_path)
frames = json.load(open(os.path.join(STATE_DIR, "frames.json")))
with open(os.path.join(STATE_DIR, "launch.json"), "w") as out:
    json.dump({"argv": sys.argv[1:], "pid": os.getpid(),
               "model": model_path}, out)

state = {"phase": "starting"}  # starting -> loading -> loaded


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # SSE ends by closing the connection

    def log_message(self, fmt, *args):
        pass

    def _json(self, code, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def parse_request(self):
        # Host check without an API key: IP literals and loopback names.
        if not super().parse_request():
            return False
        host = self.headers.get("Host") or ""
        name = host.rsplit(":", 1)[0].strip("[]")
        if not name or name in LOOPBACK_NAMES or name.replace(".", "").isdigit():
            return True
        print(f"[server] error: refused Host {host!r} from "
              f"{self.client_address[0]} (--api-key KEY, or --allowed-host)",
              flush=True)
        self._json(403, {"error": {"type": "forbidden",
                                   "message": f"Host {host!r} is not allowed"}})
        return False

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            phase = state["phase"]
            note("health.jsonl", {"phase": phase})
            if phase == "starting":
                return self._json(503, {"status": "starting",
                                        "service": "basalt",
                                        "api_key": False, "startup": {}},
                                  {"Retry-After": "1"})
            loaded = phase == "loaded"
            self._json(200, {"status": "ok", "max_context": 8192,
                             "model": served, "images": False,
                             "api_key": False, "loaded": loaded,
                             "loading": not loaded, "service": "basalt",
                             "percent": 100 if loaded else 40,
                             "swap": None})
        elif path in ("/v1/models", "/models"):
            models = [{"id": served, "object": "model",
                       "owned_by": "basalt"}]
            self._json(200, {"object": "list", "data": models,
                             "models": models})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        note("requests.jsonl", {"path": self.path, "body": req,
                                "host": self.headers.get("Host"),
                                "phase": state["phase"]})
        origin = self.headers.get("Origin")
        if origin and not origin.lower().partition("://")[2].split(":")[0] \
                in LOOPBACK_NAMES:
            print(f"[server] error: refused a request from web page "
                  f"{origin!r} (--api-key KEY, --allowed-host, --cors-origin)",
                  flush=True)
            return self._json(403, {"error": {"type": "forbidden",
                                              "message": "web pages of "
                                              f"{origin} may not use this "
                                              "server without an API key"}})
        if self.path.startswith("/v1/embeddings"):
            return self._json(501, {"error": {"message": "not implemented"}})
        if self.path != "/v1/chat/completions":
            return self._json(404, {"error": {"message": "not found"}})
        while state["phase"] != "loaded":  # requests wait for the load
            time.sleep(0.01)
        if not req.get("stream"):
            return self._json(200, frames["json"])
        include_usage = bool((req.get("stream_options") or {}).get(
            "include_usage"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        key = "sse_usage_chunk" if include_usage else "sse_usage_on_finish"
        for frame in frames[key]:
            self.wfile.write(frame.encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.01)


def on_sigterm(signum, frame):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # one stop
    raise KeyboardInterrupt


signal.signal(signal.SIGTERM, on_sigterm)
print(tagged("legend", "pp=prompt read  tg=generation  c=cached"),
      flush=True)
httpd = ThreadingHTTPServer((args.host, args.port), Handler)
httpd.daemon_threads = True
threading.Thread(target=httpd.serve_forever, daemon=True).start()
print(tagged("ready", f"http://{args.host}:{args.port}/v1  openai+anthropic"
             f"  stats http://{args.host}:{args.port}/"), flush=True)


def register_and_load():
    time.sleep(float(frames["register_delay"]))  # model checks
    state["phase"] = "loading"
    time.sleep(float(frames["load_delay"]))  # engine reads the weights
    state["phase"] = "loaded"
    print(tagged("warning", "low RAM: 3.1 of 64 GB left after experts"),
          flush=True)
    print(tagged("weights", "loaded, ctx=8192 images=off"), flush=True)


threading.Thread(target=register_and_load, daemon=True).start()
try:
    while True:
        time.sleep(1)  # a timed wait keeps Ctrl+C deliverable
except KeyboardInterrupt:
    print("[server] stopping (Ctrl+C again to force)", flush=True)
    httpd.shutdown()
    time.sleep(float(frames["close_delay"]))  # QUIT to the engine
    httpd.server_close()
    print("[server] stopped", flush=True)
with open(os.path.join(STATE_DIR, "stopped"), "w") as out:
    out.write("clean")
exiter = threading.Timer(10.0, os._exit, [0])
exiter.daemon = True
exiter.start()
sys.exit(0)
'''


def _sse(data: dict | str) -> str:
    text = data if isinstance(data, str) else json.dumps(
        data, ensure_ascii=False)
    return f"data: {text}\n\n"


def _chunk(model: str, delta: dict, finish_reason=None) -> dict:
    return {
        "id": "chatcmpl-bs2",
        "object": "chat.completion.chunk",
        "created": 1797600000,
        "model": model,
        "choices": [{"index": 0, "delta": delta,
                     "finish_reason": finish_reason}],
    }


def _expected_sse(model: str, *, include_usage: bool) -> list[str]:
    """Frames of one stream, as ``openai_chunks`` and ``_openai`` send them."""
    finish = {**_chunk(model, {}, "stop"),
              "usage": None if include_usage else USAGE,
              "timings": TIMINGS}
    frames = [
        _sse(_chunk(model, {"role": "assistant", "content": ""})),
        ": keep-alive\n\n",
        _sse(_chunk(model, {"reasoning_content": "Think"})),
        _sse(_chunk(model, {"content": "Hel"})),
        _sse(_chunk(model, {"content": "lo!"})),
        _sse(finish),
    ]
    if include_usage:
        frames.append(_sse({"id": "chatcmpl-bs2",
                            "object": "chat.completion.chunk",
                            "created": 1797600000, "model": model,
                            "choices": [], "usage": USAGE}))
    return frames + ["data: [DONE]\n\n"]


def _expected_json(model: str) -> dict:
    return {
        "id": "chatcmpl-bs1",
        "object": "chat.completion",
        "created": 1797600000,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello!",
                            "reasoning_content": "Think"},
                "finish_reason": "stop",
            }
        ],
        "usage": USAGE,
        "timings": TIMINGS,
    }


def _example_recipe() -> tuple[str, dict]:
    raw_config = yaml.safe_load(Path("config.example.yaml").read_text())
    recipes = {
        model_id: entry
        for model_id, entry in raw_config.items()
        if isinstance(entry, dict)
        and "basalt serve" in str(entry.get("cmd", ""))
    }
    assert len(recipes) == 1
    return next(iter(recipes.items()))


def _install_fake(tmp_path: Path, monkeypatch, model: str, *,
                  register_delay: float, load_delay: float,
                  close_delay: float) -> Path:
    """Put a fake ``basalt`` first on PATH; return its state folder."""
    state = tmp_path / "state"
    state.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "basalt"
    fake.write_text(
        f"#!{sys.executable}\n"
        + FAKE_BASALT.replace("__STATE_DIR__", repr(str(state)))
    )
    fake.chmod(0o755)
    (state / "frames.json").write_text(json.dumps({
        "register_delay": register_delay,
        "load_delay": load_delay,
        "close_delay": close_delay,
        "json": _expected_json(model),
        "sse_usage_chunk": _expected_sse(model, include_usage=True),
        "sse_usage_on_finish": _expected_sse(model, include_usage=False),
    }))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return state


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@asynccontextmanager
async def _switcher_client(swapper: Swapper):
    async def switcher_handler(request):
        return await swapper.handle_request(request)

    app = aiohttp.web.Application()
    app.router.add_route("*", "/{path:.*}", switcher_handler)
    server = TestServer(app)
    await server.start_server()
    try:
        async with TestClient(server) as client:
            yield client
    finally:
        await server.close()
        await swapper.shutdown()


async def _model_requests(swapper: Swapper, model: str, total: int) -> dict:
    """Per-model request stats once ``total`` requests have been recorded."""
    deadline = time.monotonic() + 5
    while True:
        models = swapper.stats.snapshot()["models"]
        requests = models.get(model, {}).get("requests", {})
        if requests.get("total", 0) >= total or time.monotonic() > deadline:
            return requests
        await asyncio.sleep(0.01)


def _basalt_records(caplog) -> dict[str, logging.LogRecord]:
    return {
        record.getMessage(): record
        for record in caplog.records
        if record.name == "src.process_manager"
        and record.getMessage().startswith("[server] ")
    }


# ---------------------------------------------------------------------------
# Recipe
# ---------------------------------------------------------------------------


def test_example_recipe_runs_basalt_serve_with_alias_and_stop_grace(
    tmp_path,
):
    model_id, entry = _example_recipe()
    assert set(entry) == {"cmd", "stop_grace"}
    assert entry["stop_grace"] == 75
    tokens = shlex.split(entry["cmd"])
    assert tokens[:2] == ["basalt", "serve"]
    # The model file is the first argument, given by absolute path.
    assert tokens[2].startswith("/") and tokens[2].endswith(".basalt")
    # --alias makes replies and /v1/models report the config key.
    assert tokens[tokens.index("--alias") + 1] == model_id
    assert tokens[tokens.index("--port") + 1] == "${PORT}"
    # Basalt binds 127.0.0.1 by default; --config cannot take --alias.
    assert "--host" not in tokens
    assert "--config" not in tokens
    assert "--model" not in tokens

    isolated_path = tmp_path / "basalt.yaml"
    isolated_path.write_text(yaml.safe_dump({model_id: entry}))
    loaded = load_config(isolated_path).models[model_id]
    assert "${PORT}" not in loaded.cmd
    assert loaded.cmd.endswith(f"--port {loaded.port}")
    assert loaded.stop_grace == 75


# ---------------------------------------------------------------------------
# End to end through the real config, process, health, Swapper, and proxy
# ---------------------------------------------------------------------------


async def test_recipe_launched_fake_serves_json_sse_stats_logs_and_stops(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    # A global wait far below the fake's engine close: only the recipe's
    # stop_grace lets it finish.
    monkeypatch.setattr(pm, "GRACE_PERIOD", 0.2)
    model_id, entry = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, model_id,
                          register_delay=1.0, load_delay=1.0,
                          close_delay=1.0)
    config_path = tmp_path / "basalt.yaml"
    config_path.write_text(yaml.safe_dump({model_id: entry}))
    swapper = Swapper(load_config(config_path), timeout=30, idle_timeout=0)
    messages = [{"role": "user", "content": "Hello"}]

    async with _switcher_client(swapper) as client:
        started = time.monotonic()
        chat_json = await client.post(
            "/v1/chat/completions",
            json={"model": model_id, "messages": messages},
        )
        json_payload = await chat_json.json()
        # The first request waited through "starting" and "loading".
        assert time.monotonic() - started >= 2.0
        assert swapper.active_model == model_id
        process = swapper._current.process
        assert swapper._current.stop_grace == 75

        # The switcher adds include_usage: usage comes in its own chunk.
        sse_usage_chunk = await client.post(
            "/v1/chat/completions",
            json={"model": model_id, "messages": messages, "stream": True},
        )
        sse_usage_chunk_raw = await sse_usage_chunk.read()

        # A client that turns it off gets usage on the finish chunk.
        sse_usage_on_finish = await client.post(
            "/v1/chat/completions",
            json={"model": model_id, "messages": messages, "stream": True,
                  "stream_options": {"include_usage": False}},
        )
        sse_usage_on_finish_raw = await sse_usage_on_finish.read()

        refused = await client.post(
            "/v1/chat/completions",
            json={"model": model_id, "messages": messages},
            headers={"Origin": "https://page.example"},
        )
        refused_payload = await refused.json()

        embeddings = await client.post(
            "/v1/embeddings", json={"model": model_id, "input": "Hello"},
        )

        requests = await _model_requests(swapper, model_id, 5)
        stop_started = time.monotonic()

    stop_seconds = time.monotonic() - stop_started
    # Stopped by SIGTERM and allowed to finish its engine close.
    assert process.returncode == 0
    assert (state / "stopped").read_text() == "clean"
    assert stop_seconds >= 1.0
    assert not any(
        "sending SIGKILL" in record.getMessage() for record in caplog.records
    )

    launch = json.loads((state / "launch.json").read_text())
    assert launch["argv"][:2] == ["serve", shlex.split(entry["cmd"])[2]]
    assert launch["pid"] == process.pid

    # Readiness: the switcher saw 503 "starting" and 200 "loaded": false,
    # and sent the first request only after "loaded": true.
    health = [item["phase"] for item in _jsonl(state / "health.jsonl")]
    assert "starting" in health
    assert "loading" in health
    assert health[-1] == "loaded"
    assert health.index("loaded") > health.index("loading")
    received = _jsonl(state / "requests.jsonl")
    assert [item["phase"] for item in received] == ["loaded"] * 5

    # JSON and SSE pass through unchanged (keep-alive comment, finish chunk
    # with timings and usage or null usage, usage-only chunk, [DONE]).
    assert chat_json.status == 200
    assert json_payload == _expected_json(model_id)
    for response, raw, include_usage in (
        (sse_usage_chunk, sse_usage_chunk_raw, True),
        (sse_usage_on_finish, sse_usage_on_finish_raw, False),
    ):
        assert response.status == 200
        assert response.headers["Content-Type"].startswith(
            "text/event-stream")
        assert raw.decode("utf-8") == "".join(
            _expected_sse(model_id, include_usage=include_usage))
        assert raw.endswith(b"data: [DONE]\n\n")
    # Origin is forwarded unchanged, so Basalt's own guard answers.
    assert refused.status == 403
    assert refused_payload["error"]["type"] == "forbidden"
    assert embeddings.status == 501

    assert [item["path"] for item in received] == [
        "/v1/chat/completions"
    ] * 4 + ["/v1/embeddings"]
    for item in received:
        assert item["body"]["model"] == model_id
        # The switcher sends its own upstream address as Host.
        assert item["host"].startswith("127.0.0.1:")
    assert "stream_options" not in received[0]["body"]
    assert received[1]["body"]["stream_options"] == {"include_usage": True}
    assert received[2]["body"]["stream_options"] == {"include_usage": False}

    # Stats: three answered chats, each server-timed from ``timings``.
    assert requests["total"] == 5
    tokens = requests["tokens"]
    assert tokens["prompt"] == 3 * USAGE["prompt_tokens"]
    assert tokens["completion"] == 3 * USAGE["completion_tokens"]
    assert tokens["cached"] == 3 * 256
    assert tokens["prefill"] == 3 * 44
    prompt = requests["rates"]["prompt_tps"]
    assert abs(prompt["avg"] - 44 / 0.088) < 1e-6
    assert prompt["server_timed_share"] == 1.0
    gen = requests["rates"]["generation_tps"]
    assert abs(gen["avg"] - 10 / 0.040) < 1e-6
    assert gen["server_timed_share"] == 1.0
    # The snapshot gives only ratios for generation, so check the sample
    # total directly: a missing generation sample would leave it short.
    model_stats = swapper.stats._models[model_id]
    assert model_stats.decode_tokens == 3 * TIMINGS["predicted_n"]
    assert model_stats.decode_server_tokens == 3 * TIMINGS["predicted_n"]

    # Basalt's own lines reached the log at the right level.
    records = _basalt_records(caplog)
    port = launch["argv"][launch["argv"].index("--port") + 1]
    expected = {
        "[server] legend   pp=prompt read  tg=generation  c=cached":
            logging.INFO,
        f"[server] ready    http://127.0.0.1:{port}/v1  openai+anthropic  "
        f"stats http://127.0.0.1:{port}/": logging.INFO,
        "[server] warning  low RAM: 3.1 of 64 GB left after experts":
            logging.WARNING,
        "[server] weights  loaded, ctx=8192 images=off": logging.INFO,
        "[server] error: refused a request from web page "
        "'https://page.example' (--api-key KEY, --allowed-host, "
        "--cors-origin)": logging.ERROR,
        "[server] stopping (Ctrl+C again to force)": logging.INFO,
        "[server] stopped": logging.INFO,
    }
    for line, level in expected.items():
        assert records[line].levelno == level, line
        assert getattr(records[line], "plain_upstream", False) is (
            level == logging.INFO
        )


async def test_without_stop_grace_a_slow_close_is_killed(
    tmp_path, monkeypatch
):
    """Control case: the same fake with the default wait gets SIGKILL."""
    monkeypatch.setattr(pm, "GRACE_PERIOD", 0.2)
    model_id, entry = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, model_id,
                          register_delay=0.0, load_delay=0.0,
                          close_delay=1.0)
    config_path = tmp_path / "basalt.yaml"
    config_path.write_text(yaml.safe_dump({model_id: entry["cmd"]}))
    swapper = Swapper(load_config(config_path), timeout=30, idle_timeout=0)

    async with _switcher_client(swapper) as client:
        response = await client.get("/v1/models")
        assert response.status == 200
        assert await swapper.control_load_model(model_id) == "success"
        process = swapper._current.process
        assert swapper._current.stop_grace is None

    assert process.returncode == -9
    assert not (state / "stopped").exists()


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


def _document_section(path: str, heading: str) -> str:
    document = Path(path).read_text()
    return document.split(heading, 1)[1].split("\n## ", 1)[0]


def test_configuration_documents_basalt_launch_and_limits():
    section = _document_section("docs/CONFIGURATION.md", "## Basalt")
    model_id, entry = _example_recipe()

    for token in (
        "https://github.com/jesdga95/basalt",
        BASALT_VERSION,
        BASALT_TAG,
        "Blackwell",
        "R580",
        "cuBLAS",
        entry["cmd"],
        "bin/basalt",
        "--alias",
        "--port ${PORT}",
        "--config",
        "stop_grace: 75",
        "--conversation-cache-disk-mib",
        "/health",
        '"loaded": false',
        '"loaded": true',
        "--health-loading",
        "--timeout",
        "timings",
        "include_usage",
        "data: [DONE]",
        "/v1/embeddings",
        "501",
        "Host",
        "Origin",
        "[server] error:",
        "[server] warning",
        "SIGTERM",
        "SIGKILL",
        "--idle-unload",
        "--idle-sleep",
        "real hardware",
    ):
        assert token in section, token
    assert f'"model":"{model_id}"' in section


def test_configuration_lists_basalt_stop_grace():
    section = _document_section("docs/CONFIGURATION.md", "## Configuration")
    assert "[Basalt](#basalt) (`stop_grace: 75`)" in section


def test_speed_tables_list_basalt():
    section = _document_section("docs/STATISTICS.md", "## Statistics")
    assert section.count("| Basalt | none |") == 2
    assert "(llama.cpp, TabbyAPI, Strata, Basalt)" in section


def test_decision_records_basalt_choices():
    section = _document_section(
        "docs/decisions/runtime.md", "## P-20261219-01 — Basalt Compatibility"
    )

    for token in (
        BASALT_VERSION,
        BASALT_TAG,
        '"loaded": false',
        "[server] ",
        "stop_grace: 75",
        "--alias",
        "prompt_n",
        "predicted_ms",
        "deterministic loopback fake",
    ):
        assert token in section, token
    index = Path("docs/DECISIONS.md").read_text()
    assert (
        "[P-20261219-01 — Basalt Compatibility]"
        "(decisions/runtime.md#p-20261219-01--basalt-compatibility)"
    ) in index
