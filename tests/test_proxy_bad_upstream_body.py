"""Deeply nested upstream replies pass through unchanged (P-20261116-14).

``json.loads`` raises ``RecursionError`` for JSON nested past the recursion
limit. The usage parsers must treat that like any other unparseable body:
forward the bytes unchanged and leave the token fields unset. The end-to-end
tests send real requests through a Swapper (stats on) to a local aiohttp
upstream and compare the client-side bytes with the upstream bytes.
"""

from __future__ import annotations

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

from src.proxy import _extract_usage, _process_sse_line
from src.stats import Outcome

from tests.stats_helpers import _make_app, _stack

# Nested past the json C scanner's limit (about 10000 levels on Python
# 3.13): json.loads raises RecursionError. Open-only, and balanced (valid
# JSON that is too deep).
_NESTED_OPEN = b"[" * 100000
_NESTED_BALANCED = b"[" * 100000 + b"]" * 100000
# Depth 20000 is past the scanner limit, and the line stays under the 64 KiB
# SSE line buffer cap (_SSE_LINE_BUFFER_CAP in src/proxy.py). A longer line
# split over several reads could be dropped by the cap before it is parsed.
_NESTED_SSE = b"[" * 20000

_USAGE_LINE = (
    b'data: {"choices":[],"usage":{"prompt_tokens":5,'
    b'"completion_tokens":2}}'
)
_CONTENT_LINE = b'data: {"choices":[{"delta":{"content":"Hi"}}]}'

# Valid JSON with a 5000-digit integer beside a usage object. json.loads
# raises ValueError for it (int string digit limit), not JSONDecodeError.
_HUGE_INT = b"9" * 5000
_HUGE_BODY = (
    b'{"id":"ok","choices":[],"big":' + _HUGE_INT
    + b',"usage":{"prompt_tokens":5,"completion_tokens":2}}'
)
_HUGE_LINE = b'data: {"choices":[],"big":' + _HUGE_INT + b"}"


class TestUnitParsers:

    @pytest.mark.parametrize("body", [
        pytest.param(_NESTED_OPEN, id="open"),
        pytest.param(_NESTED_BALANCED, id="balanced"),
    ])
    def test_extract_usage_ignores_nested_body(self, body):
        outcome = Outcome()
        _extract_usage(body, outcome)
        assert outcome.prompt_tokens is None
        assert outcome.completion_tokens is None
        assert outcome.cached_tokens is None

    def test_sse_line_ignores_nested_payload(self):
        outcome = Outcome()
        _process_sse_line(b"data: " + _NESTED_SSE, outcome)
        assert outcome.first_token_at is None
        assert outcome.gen_chunks == 0
        assert outcome.prompt_tokens is None

    def test_later_valid_line_still_parsed(self):
        outcome = Outcome()
        _process_sse_line(b"data: " + _NESTED_SSE, outcome)
        _process_sse_line(_USAGE_LINE, outcome)
        assert outcome.prompt_tokens == 5
        assert outcome.completion_tokens == 2

    def test_extract_usage_ignores_huge_integer_body(self):
        outcome = Outcome()
        _extract_usage(_HUGE_BODY, outcome)
        assert outcome.prompt_tokens is None
        assert outcome.completion_tokens is None
        assert outcome.cached_tokens is None

    def test_sse_line_ignores_huge_integer_payload(self):
        outcome = Outcome()
        _process_sse_line(_HUGE_LINE, outcome)
        assert outcome.first_token_at is None
        assert outcome.gen_chunks == 0
        assert outcome.prompt_tokens is None

    def test_later_valid_line_after_huge_integer_still_parsed(self):
        outcome = Outcome()
        _process_sse_line(_HUGE_LINE, outcome)
        _process_sse_line(_USAGE_LINE, outcome)
        assert outcome.prompt_tokens == 5
        assert outcome.completion_tokens == 2


class TestEndToEnd:

    @pytest.mark.parametrize("body", [
        pytest.param(_NESTED_OPEN, id="open"),
        pytest.param(_NESTED_BALANCED, id="balanced"),
    ])
    async def test_nonstreaming_nested_reply_passes_through(
        self, monkeypatch, body,
    ):
        async def chat(request):
            return web.Response(
                body=body, content_type="application/json",
            )

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions", json={"model": "model-a"},
                )
                assert resp.status == 200
                assert await resp.read() == body
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 0

    async def test_sse_nested_line_in_middle_passes_through(
        self, monkeypatch,
    ):
        nested_line = b"data: " + _NESTED_SSE
        events = [_CONTENT_LINE, nested_line, _USAGE_LINE, b"data: [DONE]"]
        sent = b"".join(line + b"\n\n" for line in events)

        async def chat(request):
            resp = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            for line in events:
                await resp.write(line + b"\n\n")
            await resp.write_eof()
            return resp

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "model-a", "stream": True},
                )
                assert resp.status == 200
                assert await resp.read() == sent
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 5
            assert stats.completion_tokens == 2

    async def test_sse_nested_final_line_without_newline_passes(
        self, monkeypatch,
    ):
        events = [_USAGE_LINE + b"\n\n"]
        final = b"data: " + _NESTED_SSE  # no trailing newline
        sent = events[0] + final

        async def chat(request):
            resp = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            await resp.write(events[0])
            await resp.write(final)
            await resp.write_eof()
            return resp

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "model-a", "stream": True},
                )
                assert resp.status == 200
                assert await resp.read() == sent
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 5
            assert stats.completion_tokens == 2

    async def test_nonstreaming_huge_integer_reply_passes_through(
        self, monkeypatch,
    ):
        async def chat(request):
            return web.Response(
                body=_HUGE_BODY, content_type="application/json",
            )

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions", json={"model": "model-a"},
                )
                assert resp.status == 200
                assert await resp.read() == _HUGE_BODY
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 0

    async def test_sse_huge_integer_line_in_middle_passes_through(
        self, monkeypatch,
    ):
        events = [_CONTENT_LINE, _HUGE_LINE, _USAGE_LINE, b"data: [DONE]"]
        sent = b"".join(line + b"\n\n" for line in events)

        async def chat(request):
            resp = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            for line in events:
                await resp.write(line + b"\n\n")
            await resp.write_eof()
            return resp

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "model-a", "stream": True},
                )
                assert resp.status == 200
                assert await resp.read() == sent
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 5
            assert stats.completion_tokens == 2

    async def test_sse_huge_integer_final_line_without_newline_passes(
        self, monkeypatch,
    ):
        events = [_USAGE_LINE + b"\n\n"]
        final = _HUGE_LINE  # no trailing newline
        sent = events[0] + final

        async def chat(request):
            resp = web.StreamResponse(
                status=200, headers={"Content-Type": "text/event-stream"},
            )
            await resp.prepare(request)
            await resp.write(events[0])
            await resp.write(final)
            await resp.write_eof()
            return resp

        async with _stack(
            monkeypatch, {"model-a": _make_app(chat)}, seed="model-a"
        ) as stack:
            async with TestClient(stack.proxy) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "model-a", "stream": True},
                )
                assert resp.status == 200
                assert await resp.read() == sent
            stats = stack.swapper.stats._models["model-a"]
            assert stats.success == 1
            assert stats.prompt_tokens == 5
            assert stats.completion_tokens == 2
