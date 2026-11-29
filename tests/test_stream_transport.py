"""Transport-level regression tests for the streaming request path.

``tests/http_spy.py`` models the HTTP layer loosely: its ``aread()`` always
returns the body, even after the stream was iterated. Real httpx does not —
a response that was really streamed can be read only once, and reading it
again raises ``httpx.StreamConsumed``. That exception is a ``RuntimeError``,
not an ``httpx.RequestError``, so it slips past the transport-error mapping
and escapes the retry layer entirely.

These tests drive the client through a real ``httpx.MockTransport`` with
one-shot streams, so the read-once behaviour is exercised for real instead
of being papered over by a fake.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, List

import httpx
import pytest

from coding_bridge_mcp import api_client as api_client_module
from coding_bridge_mcp.config import Settings

# ``api_client_module`` is reloaded by ``test_config.test_client_factory``,
# which rebuilds the ApiError class. Resolve the classes per use so a reload
# elsewhere in the suite cannot leave this module holding a stale identity.
def _api_error():
    return api_client_module.ApiError


def _http_client_class():
    return api_client_module.HttpApiClient


def _settings(**overrides: Any) -> Settings:
    base = {
        "provider": "qianfan-coding",
        "mode": "http",
        "api_url": "https://qianfan.example.test/v2/chat/completions",
        "api_password": "test-token",
        "default_model": "glm-5.3",
        "timeout_seconds": 30.0,
        "max_context_chars": 96_000,
        "max_messages": 40,
        "max_tokens": 65_536,
        "proxy_mode": "false",
        "proxy_http": None,
        "proxy_https": None,
        "max_retries": 0,
        "retry_base_delay": 0.01,
    }
    base.update(overrides)
    return Settings(**base)


class _OneShotStream(httpx.AsyncByteStream):
    """A response body that can be consumed exactly once, like a real one.

    ``httpx.Response(content=...)`` preloads the body, so reading it twice
    succeeds — which is why a fake built on it cannot reproduce the
    read-once semantics of a streamed response.
    """

    def __init__(self, chunks: List[bytes]) -> None:
        self._chunks = list(chunks)

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


class _FailingStream(httpx.AsyncByteStream):
    """A stream that dies mid-flight, like a dropped connection."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    async def __aiter__(self):
        raise self._error
        yield b""  # pragma: no cover - makes this an async generator


def _sse_response(*lines: str) -> httpx.Response:
    """Return a one-shot SSE response carrying the given lines."""
    body = "".join(line + "\n" for line in lines).encode("utf-8")
    return httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        stream=_OneShotStream([body]),
    )


def _json_response(payload: Any, status_code: int = 200) -> httpx.Response:
    """Return a plain JSON response (buffered semantics)."""
    return httpx.Response(status_code, json=payload)


def _build_client(handler, settings: Settings):
    """Return a client whose transport is the given ``httpx.MockTransport``."""
    client = _http_client_class()(settings)
    client._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
    )
    return client


def _call(client, settings: Settings):
    """Run one request against the fake transport and return its result."""

    async def _run():
        try:
            return await client.call(
                [{"role": "user", "content": "ping"}], model=settings.default_model
            )
        finally:
            await client.aclose()

    return asyncio.run(_run())


def _is_streaming_request(request: httpx.Request) -> bool:
    """Return True when the request asked for a streamed answer."""
    payload = json.loads(request.content.decode("utf-8"))
    return bool(payload.get("stream"))


class TestReadOnceSemantics:
    """The response body of a streamed answer must not be read twice."""

    def test_zero_frame_stream_falls_back_without_reading_the_body_again(self) -> None:
        """A mislabelled event stream must not read a consumed body.

        The provider claims to send an event stream but carries no frame at
        all. The client has already iterated the stream, so the body cannot
        be read again — ``aread()`` would raise ``httpx.StreamConsumed``,
        which is not an ``httpx.RequestError`` and would escape the
        transport-error mapping and crash the whole MCP call.

        The buffered fallback must still deliver the answer.
        """
        requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if _is_streaming_request(request):
                # An event stream with no frame at all.
                return _sse_response()
            return _json_response(
                {"choices": [{"message": {"content": "buffered answer"}}]}
            )

        settings = _settings()
        content, _ = _call(_build_client(handler, settings), settings)

        assert content == "buffered answer"
        assert len(requests) == 2, "the fallback must issue exactly one extra request"

    def test_non_sse_body_is_parsed_in_place_without_a_second_request(self) -> None:
        """A provider that ignores ``stream`` must not be asked twice.

        The complete answer is already in the body; requesting it again
        would bill the generation twice.
        """
        requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            body = json.dumps(
                {"choices": [{"message": {"content": "direct answer"}}]}
            ).encode("utf-8")
            return httpx.Response(
                200,
                headers={"content-type": "application/json"},
                stream=_OneShotStream([body]),
            )

        settings = _settings()
        content, _ = _call(_build_client(handler, settings), settings)

        assert content == "direct answer"
        assert len(requests) == 1, "a second request would bill the answer twice"

    def test_stream_consumed_is_not_an_httpx_request_error(self) -> None:
        """The guard the fix relies on: httpx raises a ``RuntimeError``.

        ``httpx.StreamConsumed`` inherits from ``RuntimeError``, so neither
        ``except httpx.TimeoutException`` nor ``except httpx.RequestError``
        catches it — the reason the safety net had to be widened.
        """
        assert issubclass(httpx.StreamConsumed, RuntimeError)
        assert not issubclass(httpx.StreamConsumed, httpx.RequestError)
        assert not issubclass(httpx.StreamConsumed, httpx.TimeoutException)


class TestTransportErrorMapping:
    """Every transport failure must surface as a retryable ``ApiError``."""

    def test_read_timeout_mid_stream_is_a_retryable_api_error(self) -> None:
        """A connection that dies mid-stream must be classified, not crash."""
        settings = _settings()

        def handler(request: httpx.Request) -> httpx.Response:
            error = httpx.ReadTimeout("read timed out", request=request)
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_FailingStream(error),
            )

        client = _build_client(handler, settings)
        with pytest.raises(_api_error()) as excinfo:
            _call(client, settings)

        error = excinfo.value
        assert error.retryable is True
        assert not isinstance(error, httpx.TimeoutException)

    def test_read_timeout_after_the_fallback_is_a_retryable_api_error(self) -> None:
        """The buffered retry after a fallback must classify its failures.

        This is the regression the third round introduced: the fallback path
        issued a buffered request without mapping its transport errors, so a
        raw ``httpx.ReadTimeout`` escaped the client.
        """
        settings = _settings()

        def handler(request: httpx.Request) -> httpx.Response:
            if _is_streaming_request(request):
                # A body that is not a chat completion at all: the client
                # cannot use it and has to fall back.
                return httpx.Response(
                    200,
                    headers={"content-type": "application/json"},
                    stream=_OneShotStream([b"not-a-chat-completion"]),
                )
            raise httpx.ReadTimeout("read timed out", request=request)

        client = _build_client(handler, settings)
        with pytest.raises(_api_error()) as excinfo:
            _call(client, settings)

        error = excinfo.value
        assert error.retryable is True
        assert not isinstance(error, httpx.TimeoutException)

    def test_unclassified_exception_becomes_a_non_retryable_api_error(self) -> None:
        """An unexpected exception must not escape the client.

        The retry loop only understands ``ApiError``; anything else would
        crash the whole MCP tool call instead of being reported.
        """
        settings = _settings()

        def handler(request: httpx.Request) -> httpx.Response:
            raise ValueError("something nobody expected")

        client = _build_client(handler, settings)
        with pytest.raises(_api_error()) as excinfo:
            _call(client, settings)

        assert excinfo.value.retryable is False
        assert "something nobody expected" in str(excinfo.value)

    def test_api_error_is_not_an_httpx_transport_error(self) -> None:
        """Contract: the transport mapping must not catch ``ApiError``.

        Python matches except clauses by type, so an ``ApiError`` raised
        inside a request must pass through the ``httpx`` clauses untouched
        and keep its own retry semantics.
        """
        api_error = _api_error()
        assert not issubclass(api_error, httpx.TimeoutException)
        assert not issubclass(api_error, httpx.RequestError)

    def test_deterministic_transport_errors_are_not_retried(self) -> None:
        """A failure a retry cannot fix must not be retried.

        A malformed response or a redirect loop repeats itself; retrying it
        only burns the backoff budget before the same error appears again.
        """
        settings = _settings()

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.DecodingError("malformed chunk", request=request)

        client = _build_client(handler, settings)
        with pytest.raises(_api_error()) as excinfo:
            _call(client, settings)

        assert excinfo.value.retryable is False

    def test_transient_transport_errors_are_retried(self) -> None:
        """A connection failure is worth another attempt."""
        settings = _settings()

        def handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection refused", request=request)

        client = _build_client(handler, settings)
        with pytest.raises(_api_error()) as excinfo:
            _call(client, settings)

        assert excinfo.value.retryable is True


class TestStreamingSwitch:
    """``MCP_USE_STREAMING=false`` must fall back to buffered requests."""

    def test_streaming_can_be_switched_off(self) -> None:
        """The rollback switch must skip the streaming path entirely."""
        requests: List[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return _json_response(
                {"choices": [{"message": {"content": "buffered answer"}}]}
            )

        settings = _settings(use_streaming=False)
        content, _ = _call(_build_client(handler, settings), settings)

        assert content == "buffered answer"
        assert len(requests) == 1
        assert not _is_streaming_request(requests[0])
