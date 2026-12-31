"""Sushi compatibility contracts for plan P-20261231-01.

The deterministic fixtures follow beamivalice/sushi at release v2.0.0
(tag commit c9c2d70, 2026-12-31); copies of the files read are saved in
``artifacts/P-20261231-01/web-researcher-*.txt``:
- launch ``sushi serve --model DIR [--alias NAME] [--port N]``; the port
  defaults to 12345, ``--log-file`` to ``~/.sushi/logs/sushi-<port>.log``
  (``off`` disables it): ``docs/flags.md``, ``src/cli_serve.zig``
- an empty ``model``, ``"sushi"``, the exact id, or the path of a known
  model is served; other names get 404 ``model_not_found``. The alias
  replaces the pack's own id: ``src/http_conn.zig``, ``src/server.zig``
- the server listens while the model loads; ``/health`` answers 503
  ``{"status":"loading"}``, then 200 ``{"status":"ok"}``. A failed load
  exits with code 1: ``src/boot_gate.zig``, ``src/server.zig``
- final responses carry ``Connection: close``; SSE is ``data:`` frames,
  ``: keepalive`` comments, ``data: [DONE]``: ``src/http_conn.zig``,
  ``src/generation_stream.zig``
- ``timings.prompt_n`` is the whole prompt, ``timings.cached_n`` its cached
  part. Chat streams send usage and timings only with ``include_usage``, in
  a ``choices: []`` chunk before ``[DONE]``; ``/v1/completions`` streams
  send usage without timings: ``src/generation_stream.zig``,
  ``src/chat_completions.zig``, ``src/completions.zig``
- ``/metrics`` has ``vllm:generation_tokens_total`` (grows when a request
  succeeds) and ``sushi:generation_tokens_live`` (gauge, grows per decode
  tick, never falls): ``src/metrics.zig``, ``src/scheduler/queue_ops.zig``
- some routes (not chat or completions) refuse a foreign ``Origin`` with
  403: ``src/http_routes.zig``, ``src/http_conn.zig``
- log lines go to stderr with no level tag: ``src/log.zig``
- SIGTERM is handled only after the load; then in-flight work is cancelled
  and connections get up to 35 s before the teardown: ``src/server.zig``

Tests use a loopback fake launched through the ``config.example.yaml``
recipe as a real subprocess (a fake ``sushi`` on ``PATH``) and never
install Sushi, download models, or need a Mac.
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
import pytest
import yaml

from src.config import load_config
import src.process_manager as pm
from src.swapper import Swapper


SUSHI_VERSION = "v2.0.0"
SUSHI_TAG = "c9c2d70"
CHAT = "/v1/chat/completions"
LIVE_TPS = 100  # tokens per second of the fake's slow stream


def _usage(cached: int) -> dict:
    return {
        "prompt_tokens": 300,
        "completion_tokens": 10,
        "total_tokens": 310,
        "prompt_tokens_details": {"cached_tokens": cached},
    }


def _timings(cached: int) -> dict:
    # formatTimingsObject: prompt_n is the whole prompt, cached_n included;
    # prompt_per_second is Sushi's own (prompt - cached) / prompt_ms.
    new = 300 - cached
    prompt_ms = 88.0 if new else 5.0
    return {
        "prompt_n": 300,
        "cached_n": cached,
        "prompt_ms": prompt_ms,
        "prompt_per_second": new / prompt_ms * 1000,
        "predicted_n": 10,
        "predicted_ms": 40.0,
        "predicted_per_second": 250.0,
        "tokenize_ms": 0.5,
    }


# The user message picks the reply: a partly cached prompt (44 of 300 tokens
# are new) or a fully cached one.
CACHED = {"partly cached": 256, "fully cached": 300}


# A Sushi-shaped stdlib server installed as a fake ``sushi`` on PATH.
# STATE_DIR is substituted when the script is written.
FAKE_SUSHI = r'''
import argparse, json, os, signal, sys, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STATE_DIR = __STATE_DIR__


def log(text):
    # src/log.zig: plain text on stderr, no level tag
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


def note(name, payload):
    with open(os.path.join(STATE_DIR, name), "a") as out:
        out.write(json.dumps(payload) + "\n")


if sys.argv[1:2] != ["serve"]:
    log("error: expected serve")
    sys.exit(1)
parser = argparse.ArgumentParser(prog="sushi serve")
parser.add_argument("--model", required=True)
parser.add_argument("--alias")
parser.add_argument("--host", default="127.0.0.1")
parser.add_argument("--port", type=int, default=12345)
parser.add_argument("--log-file")
args = parser.parse_args(sys.argv[2:])
served = args.alias or os.path.basename(args.model.rstrip("/"))
plan = json.load(open(os.path.join(STATE_DIR, "plan.json")))
with open(os.path.join(STATE_DIR, "launch.json"), "w") as out:
    json.dump({"argv": sys.argv[1:], "pid": os.getpid()}, out)

lock = threading.Lock()
state = {"phase": "loading", "req": 0, "live": 0, "completed": 0}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, content_type="application/json"):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode())

    def _error(self, code, kind, message):
        self._json(code, {"error": {"message": message, "type": kind,
                                    "code": code}})

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        if path == "/health":
            phase = state["phase"]
            note("health.jsonl", {"phase": phase})
            if phase == "loading":
                self._json(503, {"status": "loading"})
            else:
                self._json(200, {"status": "ok"})
        elif path == "/metrics":
            with lock:
                live, completed = state["live"], state["completed"]
            note("metrics.jsonl", {"live": live, "completed": completed})
            self._send(200, (
                "# HELP vllm:generation_tokens_total Total generated tokens\n"
                "# TYPE vllm:generation_tokens_total counter\n"
                f"vllm:generation_tokens_total {completed}\n\n"
                "# HELP sushi:generation_tokens_live Generation tokens "
                "generated so far by every request, ended or in flight\n"
                "# TYPE sushi:generation_tokens_live gauge\n"
                f"sushi:generation_tokens_live {live}\n\n").encode(),
                "text/plain; version=0.0.4")
        else:
            self._error(404, "not_found", "Unknown endpoint")

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        path = self.path.split("?", 1)[0]
        note("requests.jsonl", {"path": path, "body": req,
                                "host": self.headers.get("Host"),
                                "phase": state["phase"]})
        if path == "/v1/responses/compact":
            # CrossOriginGuard.always on a 127.0.0.1 bind (http.originMatches)
            origin = self.headers.get("Origin")
            own = [f"http://{h}:{args.port}" for h in ("127.0.0.1",
                                                       "localhost")]
            if origin is not None and origin not in own:
                return self._error(403, "invalid_request_error",
                                   "This route accepts browser requests from "
                                   "this server's own page only")
            return self._json(200, {"object": "response.compaction"})
        if path not in ("/v1/chat/completions", "/v1/completions"):
            return self._error(404, "not_found", "Unknown endpoint")
        if req.get("model", "") not in ("", "sushi", served):
            return self._error(404, "model_not_found", "Unknown model id")
        if path == "/v1/chat/completions" and "messages" not in req:
            log("POST /v1/chat/completions -> 400 (missing messages)")
            return self._error(400, "invalid_request_error",
                               "Missing messages")
        with lock:
            state["req"] += 1
            number = state["req"]
        stream = bool(req.get("stream"))
        usage = bool((req.get("stream_options") or {}).get("include_usage"))
        if path == "/v1/completions":
            return self._stream(plan["completion_sse"])
        prompt = req["messages"][-1]["content"]
        log(f"POST /v1/chat/completions (1 msgs, max_tokens=4096 (default), "
            f"temp=1.00, top_p=0.95, top_k=0, stream={str(stream).lower()}, "
            f"thinking=true, sys=0b, user={len(prompt)}b, tools=0b, "
            f"tool_msgs=0) req={number}")
        log(f'  > "{prompt}"')
        if prompt == "fail":
            log(f"[slot] request {number} failed (prefilling): "
                "PrefillDoesNotFit")
            log("  -> PrefillDoesNotFit")
            return self._error(503, "server_error", "PrefillDoesNotFit")
        if prompt == "slow":
            self._stream(plan["slow_sse"], during=self._generate)
        elif stream:
            key = "usage" if usage else "plain"
            self._stream(plan["sse"][prompt][key])
        else:
            self._json(200, plan["json"][prompt])
        with lock:
            if prompt != "slow":
                state["live"] += 10
                state["completed"] += 10
            else:
                state["completed"] = state["live"]
        log("  <- 300+10 tokens (128ms) [prefill: 500.0 tok/s (256 cached / "
            f"300 total), decode: 250.0 tok/s] [stop] req={number}")

    def _generate(self):
        """Decode for a while without sending text; only live grows."""
        with lock:
            base = state["live"]
        started = time.monotonic()
        while (spent := time.monotonic() - started) < plan["slow_seconds"]:
            with lock:
                state["live"] = base + int(spent * plan["live_tps"])
            time.sleep(0.005)

    def _stream(self, frames, during=None):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for frame in frames:
            if frame == "<generate>":
                during()
                continue
            self.wfile.write(frame.encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.02)


stopping = threading.Event()
httpd = ThreadingHTTPServer((args.host, args.port), Handler)
httpd.daemon_threads = True
log("sushi 2.0.0 (Cooler)")
log(f"[args] model: {args.model}")
log(f"[args] alias: {args.alias}")
threading.Thread(target=httpd.serve_forever, daemon=True).start()
log(f"\nServer listening on http://{args.host}:{args.port}\n")
time.sleep(plan["load_delay"])  # SIGTERM ends the process here
if plan["load_fails"]:
    log("[scheduler] model load failed: NotEnoughMemory")
    log("error: LoadFailed")
    os._exit(1)
log("Model ready (loaded on inference thread).")
signal.signal(signal.SIGTERM, lambda signum, frame: stopping.set())
state["phase"] = "ready"
while not stopping.wait(0.05):
    pass
httpd.shutdown()
time.sleep(plan["stop_delay"])  # connection drain and scheduler teardown
log("\nShutting down gracefully...\n")
with open(os.path.join(STATE_DIR, "stopped"), "w") as out:
    out.write("clean")
'''


def _sse(data: dict | str) -> str:
    text = data if isinstance(data, str) else json.dumps(
        data, ensure_ascii=False)
    return f"data: {text}\n\n"


def _chunk(model: str, delta: dict, finish_reason=None) -> dict:
    return {
        "id": "chatcmpl-42",
        "object": "chat.completion.chunk",
        "created": 1798700000,
        "model": model,
        "system_fingerprint": "sushi",
        "choices": [{"index": 0, "delta": delta,
                     "finish_reason": finish_reason}],
    }


def _usage_chunk(model: str, cached: int) -> str:
    return _sse({**_chunk(model, {}), "choices": [],
                 "usage": _usage(cached), "timings": _timings(cached)})


def _expected_sse(model: str, prompt: str, *, include_usage: bool) -> list[str]:
    frames = [
        _sse(_chunk(model, {"role": "assistant", "content": ""})),
        ": keepalive\n\n",
        _sse(_chunk(model, {"reasoning_content": "Think"})),
        _sse(_chunk(model, {"content": "Hel"})),
        _sse(_chunk(model, {"content": "lo!"})),
        _sse(_chunk(model, {}, "stop")),
    ]
    if include_usage:
        frames.append(_usage_chunk(model, CACHED[prompt]))
    return frames + ["data: [DONE]\n\n"]


def _slow_sse(model: str) -> list[str]:
    return [
        _sse(_chunk(model, {"role": "assistant", "content": ""})),
        _sse(_chunk(model, {"content": "Hel"})),
        "<generate>",
        _sse(_chunk(model, {"content": "lo!"})),
        _sse(_chunk(model, {}, "stop")),
        _usage_chunk(model, 256),
        "data: [DONE]\n\n",
    ]


def _completion_sse(model: str) -> list[str]:
    head = {"id": "cmpl-42", "object": "text_completion",
            "created": 1798700000, "model": model}
    return [
        _sse({**head, "choices": [{"index": 0, "text": "Hel",
                                   "finish_reason": None}]}),
        _sse({**head, "choices": [{"index": 0, "text": "lo!",
                                   "finish_reason": None}]}),
        _sse({**head, "choices": [{"index": 0, "text": "",
                                   "finish_reason": "stop"}]}),
        _sse({**head, "choices": [], "usage": _usage(256)}),  # no timings
        "data: [DONE]\n\n",
    ]


def _expected_json(model: str, prompt: str) -> dict:
    return {
        "id": "chatcmpl-41",
        "object": "chat.completion",
        "created": 1798700000,
        "model": model,
        "system_fingerprint": "sushi",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "Hello!",
                            "reasoning_content": "Think"},
                "finish_reason": "stop",
            }
        ],
        "usage": _usage(CACHED[prompt]),
        "timings": _timings(CACHED[prompt]),
    }


def _example_recipe() -> tuple[str, dict]:
    raw_config = yaml.safe_load(Path("config.example.yaml").read_text())
    recipes = {
        model_id: entry
        for model_id, entry in raw_config.items()
        if isinstance(entry, dict)
        and "sushi serve" in str(entry.get("cmd", ""))
    }
    assert len(recipes) == 1
    return next(iter(recipes.items()))


def _install_fake(tmp_path: Path, monkeypatch, *, load_delay: float = 0.0,
                  stop_delay: float = 0.0, slow_seconds: float = 0.0,
                  load_fails: bool = False) -> Path:
    """Put a fake ``sushi`` first on PATH; return its state folder."""
    model, _ = _example_recipe()
    state = tmp_path / "state"
    state.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "sushi"
    fake.write_text(
        f"#!{sys.executable}\n"
        + FAKE_SUSHI.replace("__STATE_DIR__", repr(str(state)))
    )
    fake.chmod(0o755)
    (state / "plan.json").write_text(json.dumps({
        "load_delay": load_delay,
        "load_fails": load_fails,
        "stop_delay": stop_delay,
        "slow_seconds": slow_seconds,
        "live_tps": LIVE_TPS,
        "json": {p: _expected_json(model, p) for p in CACHED},
        "sse": {p: {"usage": _expected_sse(model, p, include_usage=True),
                    "plain": _expected_sse(model, p, include_usage=False)}
                for p in CACHED},
        "slow_sse": _slow_sse(model),
        "completion_sse": _completion_sse(model),
    }))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return state


def _swapper(tmp_path: Path, entries: dict | None = None, *,
             timeout: float = 30) -> Swapper:
    """A real Swapper on the example recipe, or on the given entries."""
    if entries is None:
        entries = dict([_example_recipe()])
    config_path = tmp_path / "sushi.yaml"
    config_path.write_text(yaml.safe_dump(entries))
    return Swapper(load_config(config_path), timeout=timeout, idle_timeout=0)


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


def _chat(model: str, prompt: str, **extra) -> dict:
    return {"model": model,
            "messages": [{"role": "user", "content": prompt}], **extra}


async def _until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


async def _model_requests(swapper: Swapper, model: str, total: int) -> dict:
    """Per-model request stats once ``total`` requests have been recorded."""
    def requests() -> dict:
        models = swapper.stats.snapshot()["models"]
        return models.get(model, {}).get("requests", {})

    await _until(lambda: requests().get("total", 0) >= total)
    return requests()


# ---------------------------------------------------------------------------
# Recipe
# ---------------------------------------------------------------------------


def test_example_recipe_runs_sushi_serve_with_alias_and_stop_grace(tmp_path):
    model_id, entry = _example_recipe()
    assert set(entry) == {"cmd", "stop_grace"}
    assert entry["stop_grace"] == 60
    tokens = shlex.split(entry["cmd"])
    assert tokens[:2] == ["sushi", "serve"]
    assert tokens[tokens.index("--model") + 1].startswith("/")
    # Sushi answers 404 for a name that is not the alias.
    assert tokens[tokens.index("--alias") + 1] == model_id
    assert tokens[tokens.index("--port") + 1] == "${PORT}"
    assert tokens[tokens.index("--log-file") + 1] == "off"
    # Binds 127.0.0.1 by default; the switcher does the idle unload.
    assert "--host" not in tokens
    assert "--idle-evict-secs" not in tokens

    loaded = _swapper(tmp_path).config.models[model_id]
    assert "${PORT}" not in loaded.cmd
    assert f"--port {loaded.port} " in loaded.cmd
    assert loaded.stop_grace == 60


# ---------------------------------------------------------------------------
# End to end through the real config, process, health, Swapper, and proxy
# ---------------------------------------------------------------------------


async def test_recipe_launched_fake_serves_json_sse_stats_logs_and_stops(
    tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    # The fake's stop is slower than the default wait: only the recipe's
    # stop_grace lets it finish.
    assert pm.GRACE_PERIOD == 3
    model_id, entry = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, load_delay=1.5,
                          stop_delay=3.5)
    swapper = _swapper(tmp_path)
    json_replies, sse_replies = {}, {}

    async with _switcher_client(swapper) as client:
        started = time.monotonic()
        for prompt in CACHED:
            response = await client.post(CHAT, json=_chat(model_id, prompt))
            json_replies[prompt] = (response, await response.json())
            if prompt == "partly cached":
                # The first request waited for the load.
                assert time.monotonic() - started >= 1.5
                process = swapper._current.process
                assert swapper._current.stop_grace == 60
            # The switcher adds include_usage.
            response = await client.post(
                CHAT, json=_chat(model_id, prompt, stream=True))
            sse_replies[prompt] = (response, await response.read())
            if prompt == "partly cached":
                partly = await _model_requests(swapper, model_id, 2)
        requests = await _model_requests(swapper, model_id, 4)

        # Without usage, a chat stream has no timings either.
        plain = await client.post(CHAT, json=_chat(
            model_id, "partly cached", stream=True,
            stream_options={"include_usage": False}))
        plain_raw = await plain.read()

        foreign = {"Origin": "https://page.example"}
        browser_chat = await client.post(
            CHAT, json=_chat(model_id, "partly cached"), headers=foreign)
        browser_guarded = [
            await client.post("/v1/responses/compact",
                              json={"model": model_id},
                              headers={"Origin": origin})
            for origin in ("https://page.example",
                           f"http://127.0.0.1:{client.port}")
        ]
        sdk_guarded = await client.post("/v1/responses/compact",
                                        json={"model": model_id})
        embeddings = await client.post(
            "/v1/embeddings", json={"model": model_id, "input": "Hello"})
        bad = await client.post(CHAT, json={"model": model_id})
        failed = await client.post(CHAT, json=_chat(model_id, "fail"))
        await _model_requests(swapper, model_id, 12)
        stop_started = time.monotonic()

    stop_seconds = time.monotonic() - stop_started
    # Criterion 5: stopped by SIGTERM and allowed to finish.
    assert process.returncode == 0
    assert (state / "stopped").read_text() == "clean"
    assert stop_seconds >= 3.5
    assert not any("sending SIGKILL" in r.getMessage() for r in caplog.records)

    launch = json.loads((state / "launch.json").read_text())
    assert launch["pid"] == process.pid
    port = launch["argv"][launch["argv"].index("--port") + 1]
    assert launch["argv"] == shlex.split(
        entry["cmd"].replace("${PORT}", port))[1:]

    # Criterion 1: 503 "loading" was seen, and nothing but /health reached
    # the fake before 200 "ok".
    health = [item["phase"] for item in _jsonl(state / "health.jsonl")]
    assert health[0] == "loading" and health[-1] == "ready"
    received = _jsonl(state / "requests.jsonl")
    assert len(received) == 12
    assert {item["phase"] for item in received} == {"ready"}
    for item in received:
        assert item["body"]["model"] == model_id
        assert item["host"] == f"127.0.0.1:{port}"
    assert "stream_options" not in received[0]["body"]
    assert received[1]["body"]["stream_options"] == {"include_usage": True}
    assert received[4]["body"]["stream_options"] == {"include_usage": False}

    # JSON and SSE pass through unchanged.
    for prompt in CACHED:
        response, payload = json_replies[prompt]
        assert response.status == 200
        assert payload == _expected_json(model_id, prompt)
        response, raw = sse_replies[prompt]
        assert response.status == 200
        assert response.headers["Content-Type"].startswith(
            "text/event-stream")
        assert raw.decode() == "".join(
            _expected_sse(model_id, prompt, include_usage=True))
        assert raw.endswith(b"data: [DONE]\n\n")
    assert plain_raw.decode() == "".join(
        _expected_sse(model_id, "partly cached", include_usage=False))

    # Sushi guards the browser Origin on some routes, not on chat. The
    # switcher's own address is a foreign origin to Sushi too.
    assert browser_chat.status == 200
    assert [r.status for r in browser_guarded] == [403, 403]
    assert sdk_guarded.status == 200
    assert embeddings.status == 404
    assert bad.status == 400
    assert failed.status == 503

    # Criterion 2: 44 new tokens / 88 ms for JSON and stream, not 300.
    assert partly["tokens"]["prefill"] == 2 * 44
    assert partly["rates"]["prompt_tps"]["avg"] == pytest.approx(500.0)
    # The two fully cached replies count tokens but add no prompt speed.
    assert requests["tokens"]["prompt"] == 4 * 300
    assert requests["tokens"]["cached"] == 2 * 256 + 2 * 300
    assert requests["tokens"]["completion"] == 4 * 10
    assert requests["tokens"]["prefill"] == 2 * 44
    prompt_tps = requests["rates"]["prompt_tps"]
    assert prompt_tps["avg"] == pytest.approx(500.0)
    assert prompt_tps["server_timed_share"] == 1.0
    assert prompt_tps["skipped_unknown_cache"] == 0
    generation = requests["rates"]["generation_tps"]
    assert generation["avg"] == pytest.approx(10 / 0.040)
    assert generation["server_timed_share"] == 1.0
    # Four samples from the replies above and one from browser_chat; the
    # stream without usage and the failed requests add none.
    assert swapper.stats._models[model_id].decode_server_tokens == 5 * 10

    # Criterion 4: Sushi's own lines reached the log at the right level.
    records = {
        r.getMessage(): r for r in caplog.records
        if r.name == "src.process_manager"
    }
    expected = {
        "sushi 2.0.0 (Cooler)": logging.INFO,
        f"Server listening on http://127.0.0.1:{port}": logging.INFO,
        "Model ready (loaded on inference thread).": logging.INFO,
        '  > "partly cached"': logging.INFO,
        "  <- 300+10 tokens (128ms) [prefill: 500.0 tok/s (256 cached / 300 "
        "total), decode: 250.0 tok/s] [stop] req=1": logging.INFO,
        "POST /v1/chat/completions -> 400 (missing messages)":
            logging.WARNING,
        "[slot] request 7 failed (prefilling): PrefillDoesNotFit":
            logging.ERROR,
        "  -> PrefillDoesNotFit": logging.ERROR,
        "Shutting down gracefully...": logging.INFO,
    }
    for line, level in expected.items():
        assert records[line].levelno == level, line
        assert getattr(records[line], "plain_upstream", False) is (
            level == logging.INFO
        )


async def test_live_rate_follows_the_sushi_counter_during_a_stream(
    tmp_path, monkeypatch
):
    model_id, _ = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, slow_seconds=4.0)
    swapper = _swapper(tmp_path)

    def live() -> dict:
        models = swapper.stats.snapshot()["models"]
        return models[model_id]["requests"]["rates"]["generation_tps"]["live"]

    async with _switcher_client(swapper) as client:
        # Raise both counters first, so a flat one is not simply zero.
        first = await client.post(CHAT, json=_chat(model_id, "partly cached"))
        assert first.status == 200
        stream = asyncio.create_task(client.post(
            CHAT, json=_chat(model_id, "slow", stream=True)))
        response = await stream
        await _until(lambda: (state / "metrics.jsonl").exists()
                     and len(_jsonl(state / "metrics.jsonl")) >= 3)
        await _until(lambda: live()["source"] == "engine", timeout=1.0)
        during = live()
        raw = await response.read()

    # Two text chunks were sent; only the counter shows the real speed.
    assert during["estimate"] is False
    assert during["tps"] == pytest.approx(LIVE_TPS, rel=0.25)
    assert raw.endswith(b"data: [DONE]\n\n")
    polled = _jsonl(state / "metrics.jsonl")[:3]
    assert [item["completed"] for item in polled] == [10, 10, 10]
    values = [item["live"] for item in polled]
    assert values == sorted(set(values))


async def test_completions_stream_without_timings_uses_switcher_timing(
    tmp_path, monkeypatch
):
    model_id, _ = _example_recipe()
    _install_fake(tmp_path, monkeypatch)
    swapper = _swapper(tmp_path)
    async with _switcher_client(swapper) as client:
        response = await client.post("/v1/completions", json={
            "model": model_id, "prompt": "Hello", "stream": True})
        raw = await response.read()
        requests = await _model_requests(swapper, model_id, 1)

    assert raw.decode() == "".join(_completion_sse(model_id))
    assert requests["tokens"]["completion"] == 10
    assert requests["tokens"]["prefill"] == 44
    for rate in ("prompt_tps", "generation_tps"):
        assert requests["rates"][rate]["avg"] > 0
        assert requests["rates"][rate]["server_timed_share"] == 0.0


async def test_name_other_than_the_alias_gets_sushis_404(
    tmp_path, monkeypatch
):
    """Control case: a config key that differs from ``--alias``."""
    _, entry = _example_recipe()
    _install_fake(tmp_path, monkeypatch)
    swapper = _swapper(tmp_path, {"other-key": entry})
    async with _switcher_client(swapper) as client:
        response = await client.post(CHAT, json=_chat("other-key", "x"))
        payload = await response.json()
    assert response.status == 404
    assert payload["error"]["type"] == "model_not_found"


async def test_without_stop_grace_a_slow_stop_is_killed(
    tmp_path, monkeypatch
):
    """Control case: the same fake with the default 3 s wait."""
    model_id, entry = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, stop_delay=3.5)
    swapper = _swapper(tmp_path, {model_id: entry["cmd"]})
    async with _switcher_client(swapper):
        assert await swapper.control_load_model(model_id) == "success"
        process = swapper._current.process
        assert swapper._current.stop_grace is None
    assert process.returncode == -9
    assert not (state / "stopped").exists()


async def test_sigterm_while_loading_ends_the_process_at_once(
    tmp_path, monkeypatch
):
    model_id, _ = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, load_delay=20.0,
                          stop_delay=3.5)
    swapper = _swapper(tmp_path)
    load = asyncio.create_task(swapper.control_load_model(model_id))
    try:
        await _until(lambda: (state / "health.jsonl").exists())
        process = swapper._current.process
        started = time.monotonic()
    finally:
        await swapper.shutdown()
        result = await load
    assert time.monotonic() - started < 3.0
    assert result == "shutting_down"
    assert process.returncode == -15
    assert not (state / "stopped").exists()


async def test_failed_load_exits_and_the_request_times_out(
    tmp_path, monkeypatch, caplog
):
    """The switcher does not notice the exit; it waits for ``--timeout``."""
    caplog.set_level(logging.INFO)
    model_id, _ = _example_recipe()
    state = _install_fake(tmp_path, monkeypatch, load_fails=True,
                          load_delay=0.3)
    swapper = _swapper(tmp_path, timeout=2)
    async with _switcher_client(swapper) as client:
        started = time.monotonic()
        pending = asyncio.create_task(
            client.post(CHAT, json=_chat(model_id, "partly cached")))
        await _until(lambda: swapper._current is not None)
        process = swapper._current.process
        response = await pending
        elapsed = time.monotonic() - started
    assert response.status == 504
    assert elapsed >= 2.0
    assert process.returncode == 1
    assert not (state / "requests.jsonl").exists()
    levels = {r.getMessage(): r.levelno for r in caplog.records}
    assert levels["[scheduler] model load failed: NotEnoughMemory"] == (
        logging.ERROR)
    assert levels["error: LoadFailed"] == logging.ERROR


# ---------------------------------------------------------------------------
# Documentation
# ---------------------------------------------------------------------------


def _document_section(path: str, heading: str) -> str:
    document = Path(path).read_text()
    return document.split(heading, 1)[1].split("\n## ", 1)[0]


def test_configuration_documents_sushi_launch_and_limits():
    section = _document_section("docs/CONFIGURATION.md", "## Sushi")
    model_id, entry = _example_recipe()

    for token in (
        "https://github.com/beamivalice/sushi",
        SUSHI_VERSION,
        SUSHI_TAG,
        "M1",
        "macOS 26.2",
        entry["cmd"],
        "--alias",
        "12345",
        "--log-file off",
        "stop_grace: 60",
        "/health",
        '{"status": "loading"}',
        "--timeout",
        "code 1",
        "--idle-evict-secs",
        "--max-concurrent",
        "cached_n",
        "include_usage",
        "data: [DONE]",
        "sushi:generation_tokens_live",
        "--no-metrics",
        "/v1/completions",
        "/v1/embeddings",
        "predicted_ms",
        "Origin",
        "SIGTERM",
        "SIGKILL",
        "35 s",
        "not listed here stays info",
        "real hardware",
    ):
        assert token in section, token
    assert f'"model":"{model_id}"' in section


def test_configuration_lists_sushi_stop_grace():
    section = _document_section("docs/CONFIGURATION.md", "## Configuration")
    assert "[Sushi](#sushi) (`stop_grace: 60`)" in section


def test_statistics_lists_sushi_sources():
    section = _document_section("docs/STATISTICS.md", "## Statistics")
    assert section.count("| Sushi | none") == 2
    assert "`timings.cached_n`" in section
    assert "`sushi:generation_tokens_live`" in section


def test_decision_records_sushi_choices():
    section = _document_section(
        "docs/decisions/runtime.md", "## P-20261231-01 — Sushi Compatibility"
    )
    for token in (
        SUSHI_VERSION,
        SUSHI_TAG,
        "--alias",
        "--log-file off",
        "cached_n",
        "sushi:generation_tokens_live",
        "stop_grace: 60",
        "deterministic loopback fake",
    ):
        assert token in section, token
    index = Path("docs/DECISIONS.md").read_text()
    assert (
        "[P-20261231-01 — Sushi Compatibility]"
        "(decisions/runtime.md#p-20261231-01--sushi-compatibility)"
    ) in index
