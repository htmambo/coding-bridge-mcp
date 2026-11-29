"""Contract tests for the streaming request path.

The client talks to every provider over ``client.stream(...)`` by default so
that long thinking-mode generations deliver their first bytes in seconds
instead of blocking until the whole response is buffered. When a provider
cannot serve a streaming request, the client falls back to the classic
buffered request.

What is locked down here:

1. The production path issues a streaming request and folds the SSE frames
   into the final content.
2. The thinking chain (``delta.reasoning_content``) is accumulated but never
   returned as the answer.
3. A provider that answers with a non-SSE body falls back to the buffered
   request instead of failing.
4. A provider that rejects ``stream`` with a 400 falls back as well.
5. HTTP errors that are *not* about streaming keep their retry semantics.
6. A provider-level failure carried on a 200 stream is surfaced as an error.
7. A stream that yields only reasoning raises the "empty content" error.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from unittest.mock import MagicMock, patch

from coding_bridge_mcp import api_client as api_client_module
from coding_bridge_mcp.config import Settings
from tests import http_spy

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
        "api_password": "test-key",
        "default_model": "glm-5.3",
        "timeout_seconds": 30.0,
        "max_context_chars": 96_000,
        "max_messages": 40,
        "max_tokens": 65_536,
        "proxy_mode": "false",
        "proxy_http": None,
        "proxy_https": None,
    }
    base.update(overrides)
    return Settings(**base)


def _call(client):
    return asyncio.run(
        client.call([{"role": "user", "content": "ping"}], model="glm-5.3")
    )


class TestStreamingHappyPath:
    def test_streaming_is_the_default_request_dialect(self) -> None:
        """The client must ask for a stream, not a buffered response."""
        captured: dict = {}
        with http_spy.make_spy_client(captured):
            _call(_http_client_class()(_settings()))
        assert captured["stream_method"] == "POST"
        assert captured["stream_payload"]["stream"] is True
        assert captured.get("post_count", 0) == 0, "buffered fallback must not trigger"

    def test_sse_frames_are_folded_into_content(self) -> None:
        """Multiple content frames concatenate into the final answer."""
        captured: dict = {}
        with http_spy.make_spy_client(captured, stream_content="hello world"):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "hello world"

    def test_reasoning_is_not_returned_as_the_answer(self) -> None:
        """The thinking chain is accumulated separately from the answer."""
        captured: dict = {}
        with http_spy.make_spy_client(
            captured,
            stream_content="final answer",
            stream_reasoning="step 1... step 2...",
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "final answer"
        assert "step 1" not in content

    def test_usage_from_terminal_frame_is_normalized(self) -> None:
        """The terminal frame carries usage; it must reach the caller."""
        captured: dict = {}
        with http_spy.make_spy_client(
            captured,
            stream_usage={
                "prompt_tokens": 10,
                "completion_tokens": 20,
                "total_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 5},
            },
        ):
            _, usage = _call(_http_client_class()(_settings()))
        assert usage == {
            "prompt_tokens": 10,
            "completion_tokens": 20,
            "total_tokens": 30,
            "cached_tokens": 5,
            "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0,
        }


class TestBufferedFallback:
    def test_non_sse_body_is_parsed_without_a_second_request(self) -> None:
        """A plain JSON answer is parsed as-is — no second request.

        The provider ignored the ``stream`` flag and already sent the whole
        answer. Asking again would bill the generation twice and would block
        on the buffered read this change exists to avoid.
        """
        captured: dict = {}
        body = {"code": 0, "choices": [{"message": {"content": "buffered"}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured.get("post_count", 0) == 0, (
            "the answer was already delivered — it must not be requested again"
        )

    def test_stream_rejected_with_400_falls_back(self) -> None:
        """A 400 complaining about ``stream`` means: retry without streaming.

        Here the provider rejected the request outright, so the answer does
        not exist yet and the client must ask again in buffered mode.
        """
        captured: dict = {}
        body = {"error": {"message": "'stream' is not supported by this model"}}
        with http_spy.make_spy_client(
            captured,
            status_code=400,
            body=body,
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1
        assert captured["post_payload"]["stream"] is False


class TestStreamingErrorSemantics:
    def test_http_error_keeps_retry_semantics(self) -> None:
        """A 429 is not about streaming — it must stay retryable."""
        captured: dict = {}
        body = {"error": {"message": "rate limit exceeded"}}
        with http_spy.make_spy_client(captured, status_code=429, body=body):
            with pytest.raises(_api_error(), match="rate limit") as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True

    def test_provider_level_error_on_200_stream_is_surfaced(self) -> None:
        """A provider that signals failure with 200 + ``code`` still errors out.

        The marker rides on the stream itself, so the buffered path's
        classification has to run on streaming frames too.
        """
        captured: dict = {}
        error_frame = {
            "code": 1,
            "error_msg": "System protection triggered by request burst.",
        }
        with http_spy.make_spy_client(captured, body=error_frame, stream_content=""):
            with pytest.raises(_api_error(), match="System protection"):
                _call(_http_client_class()(_settings(max_retries=0)))

    def test_reasoning_only_stream_raises_empty_content(self) -> None:
        """A stream with no content frame must not yield a silent empty answer."""
        captured: dict = {}
        with http_spy.make_spy_client(
            captured,
            stream_content="",
            stream_reasoning="thinking without concluding",
        ):
            with pytest.raises(_api_error(), match="empty content"):
                _call(_http_client_class()(_settings()))

    def test_malformed_chunk_raises_parse_error(self) -> None:
        """A corrupt frame is a real failure, not something to swallow."""
        from coding_bridge_mcp.api_client import _iter_sse_payloads

        async def _lines():
            yield "data: {not json"

        with pytest.raises(_api_error(), match="Failed to parse streaming chunk"):
            asyncio.run(_collect(_iter_sse_payloads(_lines())))


async def _collect(agen):
    return [item async for item in agen]


class TestSseParser:
    def test_blank_and_comment_lines_are_skipped(self) -> None:
        from coding_bridge_mcp.api_client import _iter_sse_payloads

        async def _lines():
            yield ""
            yield ": keep-alive comment"
            yield "data: {\"a\": 1}"

        payloads = asyncio.run(_collect(_iter_sse_payloads(_lines())))
        assert payloads == [{"a": 1}]

    def test_done_sentinel_is_not_yielded(self) -> None:
        from coding_bridge_mcp.api_client import _iter_sse_payloads

        async def _lines():
            yield "data: {\"a\": 1}"
            yield "data: [DONE]"

        payloads = asyncio.run(_collect(_iter_sse_payloads(_lines())))
        assert payloads == [{"a": 1}]


class TestStreamUsageAbsent:
    def test_missing_usage_yields_none(self) -> None:
        """A stream without a usage frame must not crash the caller."""
        captured: dict = {}
        with http_spy.make_spy_client(captured, stream_content="ok", stream_usage=None):
            content, usage = _call(_http_client_class()(_settings()))
        assert content == "ok"
        assert usage is None


class TestStreamFramesShape:
    def test_sse_frames_helper_matches_wire_shape(self) -> None:
        """The frame builder must emit the ``data:`` framing providers use."""
        frames = http_spy.sse_frames("hello", reasoning="think", usage={"total_tokens": 3})
        assert frames[0].startswith("data: ")
        assert json.loads(frames[0][len("data: "):])["choices"][0]["delta"]["reasoning_content"] == "think"
        assert json.loads(frames[1][len("data: "):])["choices"][0]["delta"]["content"] == "hello"
        assert json.loads(frames[2][len("data: "):])["usage"] == {"total_tokens": 3}
        assert frames[-1] == "data: [DONE]"


class TestProviderErrorClassification:
    """The streaming and buffered paths must classify failures identically."""

    def test_stream_code_error_with_override_is_not_retried(self) -> None:
        """A hard-quota error on a 200 stream must not be retried.

        The buffered path short-circuits the retry loop for these via
        ``_NON_RETRYABLE_OVERRIDE_KEYWORDS``; the streaming path must do the
        same, otherwise a billing wall turns into a retry loop.
        """
        captured: dict = {}
        error_frame = {
            "code": 17,
            "error_msg": "Workspace allocated quota exceeded",
        }
        with http_spy.make_spy_client(captured, body=error_frame):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=3)))
        assert exc_info.value.retryable is False

    def test_stream_code_error_with_rate_limit_is_retried(self) -> None:
        """A burst-protection error on a 200 stream stays retryable."""
        captured: dict = {}
        error_frame = {
            "code": 1,
            "error_msg": "System protection triggered by request burst.",
        }
        with http_spy.make_spy_client(captured, body=error_frame):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True

    def test_null_code_means_no_error_on_both_paths(self) -> None:
        """``code: null`` is "no error" — the two paths must agree.

        Some OpenAI-compatible gateways always send ``"code": null``. The
        streaming path treats it as success; the buffered path must not treat
        the same value as an error.
        """
        captured: dict = {}
        body = {"code": None, "choices": [{"message": {"content": "ok"}}]}
        with http_spy.make_spy_client(
            captured, body=body, post_body=body, stream_content_type="application/json"
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "ok"

    def test_openai_style_error_frame_is_surfaced(self) -> None:
        """A ``{"error": {...}}`` frame must not be silently swallowed."""
        captured: dict = {}
        error_frame = {"error": {"message": "upstream connection reset"}}
        with http_spy.make_spy_client(captured, body=error_frame):
            with pytest.raises(_api_error(), match="upstream connection reset"):
                _call(_http_client_class()(_settings()))


class TestStreamFallbackDetection:
    def test_stream_not_supported_in_error_body_triggers_fallback(self) -> None:
        """A 400 blaming ``stream`` must fall back to a buffered request."""
        captured: dict = {}
        body = {"error": {"message": "streaming is not supported by this model"}}
        with http_spy.make_spy_client(
            captured,
            status_code=400,
            body=body,
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1

    def test_501_not_implemented_triggers_fallback(self) -> None:
        """501 is the canonical "streaming not implemented" status."""
        captured: dict = {}
        body = {"error": {"message": "streaming not implemented"}}
        with http_spy.make_spy_client(
            captured,
            status_code=501,
            body=body,
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1

    def test_chinese_stream_rejection_triggers_fallback(self) -> None:
        """Chinese wording must be recognised too."""
        captured: dict = {}
        body = {"error": {"message": "该模型不支持流式输出"}}
        with http_spy.make_spy_client(
            captured,
            status_code=400,
            body=body,
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1

    def test_unrelated_stream_word_does_not_trigger_fallback(self) -> None:
        """A 429 that merely echoes "stream" must keep its retry semantics."""
        captured: dict = {}
        body = {"error": {"message": "rate limit exceeded for stream requests"}}
        with http_spy.make_spy_client(captured, status_code=429, body=body):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True
        assert captured.get("post_count", 0) == 0, (
            "a rate-limit error must not be mistaken for a streaming rejection"
        )


class TestRobustness:
    def test_null_content_in_message_does_not_crash(self) -> None:
        """``content: null`` in a message must not break the request."""
        captured: dict = {}
        with http_spy.make_spy_client(captured):
            client = _http_client_class()(_settings())
            content, _ = asyncio.run(
                client.call(
                    [
                        {"role": "user", "content": "hi"},
                        {"role": "assistant", "content": None},
                    ],
                    model="glm-5.3",
                )
            )
        assert content == "ok"


class TestUnparsedBodyFallback:
    """A 200 response with no usable chat structure must be re-requested."""

    def test_empty_non_sse_body_triggers_buffered_retry(self) -> None:
        """An empty body is a structural failure — ask again, buffered."""
        captured: dict = {}
        with http_spy.make_spy_client(
            captured,
            body={"code": 0},
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            stream_content_type="application/json",
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1, (
            "an unusable body must be re-requested, not reported as a failure"
        )

    def test_non_json_non_sse_body_triggers_buffered_retry(self) -> None:
        """A body that is not JSON at all is also a structural failure."""
        captured: dict = {}
        with http_spy.make_spy_client(
            captured,
            body={"code": 0},
            post_body={"code": 0, "choices": [{"message": {"content": "buffered"}}]},
            stream_content_type="text/plain",
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"
        assert captured["post_count"] == 1

    def test_usable_non_sse_body_is_not_re_requested(self) -> None:
        """A body that parses must be used as-is — no second request."""
        captured: dict = {}
        body = {"code": 0, "choices": [{"message": {"content": "once"}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "once"
        assert captured.get("post_count", 0) == 0


class TestProviderErrorEquivalence:
    def test_buffered_error_object_is_classified(self) -> None:
        """HTTP 200 + ``{"error": {...}}`` must classify like the stream path."""
        captured: dict = {}
        body = {"error": {"message": "rate limit exceeded"}}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True

    def test_buffered_error_object_with_override_is_not_retried(self) -> None:
        """The hard-quota override must apply on the buffered path too."""
        captured: dict = {}
        body = {"error": {"message": "Workspace allocated quota exceeded"}}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=3)))
        assert exc_info.value.retryable is False

    def test_string_success_code_is_not_an_error(self) -> None:
        """``"code": "200"`` is a success literal, not a failure."""
        captured: dict = {}
        body = {"code": "200", "choices": [{"message": {"content": "ok"}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "ok"


class TestMalformedFrames:
    def test_malformed_choices_frame_is_ignored(self) -> None:
        """A frame with a broken ``choices`` must not raise an untyped error.

        The frame carries no usable content, so it is skipped; the answer that
        follows it is still returned.
        """
        from coding_bridge_mcp.api_client import _accumulate_stream_chunk

        content_parts: list = []
        reasoning_parts: list = []

        # ``choices`` is a dict instead of a list — the guard must skip it.
        _accumulate_stream_chunk(
            {"choices": {"not": "a list"}}, content_parts, reasoning_parts
        )
        # ``choices[0]`` is a string instead of an object.
        _accumulate_stream_chunk(
            {"choices": ["not an object"]}, content_parts, reasoning_parts
        )
        # ``delta`` is missing entirely.
        _accumulate_stream_chunk(
            {"choices": [{"index": 0}]}, content_parts, reasoning_parts
        )
        assert content_parts == []
        assert reasoning_parts == []

    def test_malformed_frame_does_not_break_the_stream(self) -> None:
        """A broken frame in the middle of a stream is skipped, not fatal."""
        from coding_bridge_mcp.api_client import (
            _accumulate_stream_chunk,
            _iter_sse_payloads,
        )

        async def _lines():
            yield 'data: {"choices": {"broken": true}}'
            yield 'data: {"choices": [{"delta": {"content": "recovered"}}]}'
            yield "data: [DONE]"

        payloads = asyncio.run(_collect(_iter_sse_payloads(_lines())))
        content_parts: list = []
        reasoning_parts: list = []
        for payload in payloads:
            _accumulate_stream_chunk(payload, content_parts, reasoning_parts)
        assert "".join(content_parts) == "recovered"


class TestStreamTermMatching:
    def test_upstream_word_does_not_trigger_fallback(self) -> None:
        """"upstream" contains "stream" but is not about streaming."""
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert _body_blames_stream(b"invalid upstream model") is False
        assert _body_blames_stream(b"downstream timeout") is False

    def test_disabled_wording_triggers_fallback(self) -> None:
        """A common phrasing must be recognised."""
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert _body_blames_stream(b"streaming is disabled") is True

    def test_generic_rejection_word_needs_streaming_in_the_same_message(self) -> None:
        """"invalid" only blames the stream when the message says so.

        A generic rejection word occurs in unrelated errors too, and the
        request body is echoed back by some gateways — so "invalid api key"
        plus a ``stream`` field must not trigger a doomed buffered retry.
        """
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert (
            _body_blames_stream(
                b'{"error_msg": "invalid api key", "param": "stream"}'
            )
            is False
        )
        assert (
            _body_blames_stream(b'{"error_msg": "invalid stream parameter"}') is True
        )

    def test_echoed_request_body_does_not_blame_the_stream(self) -> None:
        """An unrelated error plus an echoed request must not fall back.

        Providers that echo the request body put ``"stream": true`` into
        every error — so "model not supported" would otherwise be blamed on
        streaming and cost a doomed extra request.
        """
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert (
            _body_blames_stream(
                b'{"error": {"message": "model gpt-x is not supported"},'
                b' "echoed_request": {"stream": true}}'
            )
            is False
        )

    def test_named_stream_parameter_blames_the_stream(self) -> None:
        """A body that names the offending parameter is about the stream."""
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert (
            _body_blames_stream(b'{"error_msg": "not supported", "param": "stream"}')
            is True
        )
        assert _body_blames_stream(b'{"error_msg": "stream is not supported"}') is True
        assert _body_blames_stream(b'{"error_msg": "streaming is disabled"}') is True

    def test_downstream_field_name_does_not_trigger_fallback(self) -> None:
        """A gateway error about the downstream service is not about streaming.

        ``downstream`` is a real field name in gateway errors, and it contains
        "stream" — the word-boundary rule must keep it out.
        """
        from coding_bridge_mcp.api_client import _body_blames_stream

        assert (
            _body_blames_stream(b'{"downstream": "service not available"}') is False
        )


class TestRealProviderErrorShapes:
    """Error bodies captured from the live qianfan endpoint.

    The 401 body nests the message inside ``error``; other qianfan errors use
    a flat ``error_msg``. Both must be recognised.
    """

    def test_nested_error_message_is_extracted(self) -> None:
        from coding_bridge_mcp.api_client import _provider_error_message

        body = {
            "error": {
                "code": "invalid_iam_token",
                "message": "invalid_iam_token",
                "type": "invalid_request_error",
            },
            "id": "as-a5ymm7v2mv",
        }
        assert _provider_error_message(body) == "invalid_iam_token"

    def test_flat_error_msg_is_extracted(self) -> None:
        from coding_bridge_mcp.api_client import _provider_error_message

        body = {
            "code": 1,
            "error_msg": "System protection triggered by request burst. Please slow down.",
        }
        assert "request burst" in _provider_error_message(body)

    def test_burst_protection_is_retryable(self) -> None:
        from coding_bridge_mcp.api_client import _provider_error_retryable

        body = {
            "code": 1,
            "error_msg": "System protection triggered by request burst. Please slow down.",
        }
        assert _provider_error_retryable(body) is True

    def test_invalid_token_is_not_retryable(self) -> None:
        from coding_bridge_mcp.api_client import _provider_error_retryable

        body = {
            "error": {
                "code": "invalid_iam_token",
                "message": "invalid_iam_token",
                "type": "invalid_request_error",
            },
        }
        assert _provider_error_retryable(body) is False


class TestTransportErrorMapping:
    """Transport failures must never escape as raw httpx exceptions.

    The retry loop only understands ``ApiError``; a bare ``httpx`` exception
    would crash the whole call instead of being retried.
    """

    def test_buffered_retry_timeout_is_mapped(self) -> None:
        """A timeout during the buffered retry surfaces as a retryable ApiError."""
        import httpx

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/json"}

            async def aread(self):
                return b"not json at all"

        class _CM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *exc_info):
                return False

        fake = MagicMock()
        fake.stream = lambda *a, **k: _CM()

        async def _post(*a, **k):
            raise httpx.ReadTimeout("buffered retry timed out")

        fake.post = _post

        with patch("httpx.AsyncClient", return_value=fake):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True
        assert "timed out" in str(exc_info.value)

    def test_buffered_retry_connection_error_is_mapped(self) -> None:
        """A connection failure during the buffered retry is mapped too."""
        import httpx

        class _Resp:
            status_code = 200
            headers = {"content-type": "application/json"}

            async def aread(self):
                return b"not json at all"

        class _CM:
            async def __aenter__(self):
                return _Resp()

            async def __aexit__(self, *exc_info):
                return False

        fake = MagicMock()
        fake.stream = lambda *a, **k: _CM()

        async def _post(*a, **k):
            raise httpx.ConnectError("connection refused")

        fake.post = _post

        with patch("httpx.AsyncClient", return_value=fake):
            with pytest.raises(_api_error()) as exc_info:
                _call(_http_client_class()(_settings(max_retries=0)))
        assert exc_info.value.retryable is True


class TestMislabelledEventStream:
    def test_bare_json_with_event_stream_content_type_falls_back(self) -> None:
        """A gateway that mislabels its content type must still be handled.

        The body carries a complete answer but no ``data:`` frame, so the
        streaming parser sees nothing. That is a structural failure — the
        buffered path can still deliver the answer.
        """
        captured: dict = {}
        body = {"code": 0, "choices": [{"message": {"content": "buffered"}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="text/event-stream",
            stream_content="",  # no frames at all
            post_status_code=200,
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "buffered"


class TestErrorTruthiness:
    def test_empty_error_field_is_not_a_failure(self) -> None:
        """``error: ""`` / ``error: {}`` must not be treated as an error."""
        captured: dict = {}
        body = {"error": {}, "choices": [{"message": {"content": "ok"}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            content, _ = _call(_http_client_class()(_settings()))
        assert content == "ok"


class TestNonStringContent:
    def test_buffered_list_content_is_rejected(self) -> None:
        """A non-string answer must not be handed to the caller."""
        captured: dict = {}
        body = {"code": 0, "choices": [{"message": {"content": ["a", "b"]}}]}
        with http_spy.make_spy_client(
            captured,
            body=body,
            post_body=body,
            stream_content_type="application/json",
        ):
            with pytest.raises(_api_error(), match="empty content"):
                _call(_http_client_class()(_settings()))
