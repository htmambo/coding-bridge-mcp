"""Tests for the shared HTTP client's lifecycle and bounded diagnostics."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from coding_bridge_mcp.api_client import ApiError, HttpApiClient
from coding_bridge_mcp.config import Settings


def _settings() -> Settings:
    return Settings(
        provider="xfyun-coding",
        mode="http",
        api_url="https://example.invalid/v2/chat/completions",
        api_password="test-key",
        default_model="astron-code-latest",
        timeout_seconds=30.0,
        max_context_chars=96_000,
        max_messages=40,
        max_tokens=8_192,
        proxy_mode="false",
        proxy_http=None,
        proxy_https=None,
    )


def _response(*, status_code: int = 200, body: dict | None = None) -> MagicMock:
    response = MagicMock()
    response.status_code = status_code
    payload = body or {
        "code": 0,
        "choices": [{"message": {"content": "ok"}}],
    }
    response.json.return_value = payload
    # Keep the textual body consistent with the parsed body: the streaming
    # error path reads the raw bytes, so a mismatched ``text`` would hide
    # the upstream message.
    response.text = json.dumps(payload, ensure_ascii=False)
    response.content = response.text.encode("utf-8")
    return response


def _fake_client(response: MagicMock) -> MagicMock:
    """Build a fake httpx client that serves ``response`` over both dialects.

    The production path streams; the buffered path is the fallback. Both are
    backed by the same response so a test can assert against either without
    caring which one the client chose.
    """
    from tests.http_spy import _FakeStreamContext, _FakeStreamResponse, sse_frames

    fake = MagicMock()
    fake.aclose = AsyncMock()
    calls = {"stream": 0, "post": 0}

    body = response.json.return_value
    message = ""
    choices = body.get("choices") or []
    if choices:
        message = (choices[0].get("message") or {}).get("content") or ""

    stream_response = _FakeStreamResponse(
        response.status_code,
        content_type="text/event-stream",
        lines=sse_frames(message, usage=body.get("usage")),
        body=response.text.encode("utf-8"),
    )

    def _stream(*args, **kwargs):
        calls["stream"] += 1
        return _FakeStreamContext(stream_response)

    async def _post(*args, **kwargs):
        calls["post"] += 1
        return response

    fake.stream = _stream
    fake.post = _post
    fake.calls = calls
    return fake


@pytest.mark.asyncio
async def test_http_client_is_reused_and_closed() -> None:
    fake = _fake_client(_response())

    with patch("coding_bridge_mcp.api_client.httpx.AsyncClient", return_value=fake) as factory:
        client = HttpApiClient(_settings())
        messages = [{"role": "user", "content": "ping"}]
        await client.call(messages, model="astron-code-latest")
        await client.call(messages, model="astron-code-latest")
        await client.aclose()

    factory.assert_called_once()
    # Two calls, each issuing exactly one streaming request.
    assert fake.calls["stream"] == 2
    assert fake.calls["post"] == 0
    fake.aclose.assert_awaited_once()


@pytest.mark.asyncio
async def test_error_body_is_bounded() -> None:
    fake = _fake_client(
        _response(
            status_code=500,
            body={"error": {"message": "x" * 10_000}},
        )
    )

    with patch("coding_bridge_mcp.api_client.httpx.AsyncClient", return_value=fake):
        client = HttpApiClient(_settings())
        with pytest.raises(ApiError, match="truncated") as exc_info:
            await client.call(
                [{"role": "user", "content": "ping"}],
                model="astron-code-latest",
            )
        await client.aclose()

    assert len(str(exc_info.value)) < 4500
