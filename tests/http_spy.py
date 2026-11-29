"""Shared HTTP doubles for the provider contract tests.

The HTTP client speaks two dialects against the same OpenAI-compatible
endpoints:

* ``client.stream(...)`` — the production path. The provider answers with
  ``text/event-stream`` and a sequence of ``data: {json}`` frames.
* ``client.post(...)`` — the fallback path, used when a provider rejects
  ``stream`` or answers with a plain JSON body.

Every provider contract test needs to fake both, so the doubles live here
instead of being copy-pasted into each provider's test module.

``make_spy_client`` returns a factory that patches ``httpx.AsyncClient`` and
records every request in a dict the caller inspects.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional
from unittest.mock import AsyncMock, MagicMock, patch

import httpx


def sse_frames(
    content: str,
    *,
    reasoning: str = "",
    usage: Optional[dict] = None,
    finish_reason: str = "stop",
) -> List[str]:
    """Return the SSE lines a provider would emit for one answer.

    Mirrors the real wire shape observed on the qianfan endpoint: the
    assistant text arrives in ``delta.content``, the thinking chain in
    ``delta.reasoning_content``, and the terminal frame carries ``usage``
    alongside ``finish_reason``.
    """
    frames: List[str] = []
    if reasoning:
        frames.append(
            "data: " + json.dumps(
                {"choices": [{"index": 0, "delta": {"reasoning_content": reasoning}}]},
                ensure_ascii=False,
            )
        )
    frames.append(
        "data: " + json.dumps(
            {"choices": [{"index": 0, "delta": {"content": content}}]},
            ensure_ascii=False,
        )
    )
    terminal: Dict[str, Any] = {
        "choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": finish_reason}]
    }
    if usage is not None:
        terminal["usage"] = usage
    frames.append("data: " + json.dumps(terminal, ensure_ascii=False))
    frames.append("data: [DONE]")
    return frames


def _stream_lines(
    body: dict,
    stream_content: str,
    stream_reasoning: str,
    stream_usage: Optional[dict],
) -> List[str]:
    """Build the SSE lines for a streaming response.

    Two failure shapes are reproduced rather than answered:

    * a provider-level failure (HTTP 200 with ``code != 0``) rides on the
      stream as a single error frame — that is how such providers surface it
      while streaming;
    * an OpenAI-style ``{"error": {...}}`` frame, which carries no ``code``.
    """
    if body.get("code") not in (None, 0) or isinstance(
        body.get("error"), (dict, str)
    ):
        return [
            "data: " + json.dumps(body, ensure_ascii=False),
            "data: [DONE]",
        ]
    if stream_content == "" and not stream_reasoning and stream_usage is None:
        # A stream that carries no frame at all — used to model a gateway
        # that mislabels its content type.
        return []
    return sse_frames(
        stream_content,
        reasoning=stream_reasoning,
        usage=stream_usage,
    )


class _FakeStreamResponse:
    """Minimal stand-in for ``httpx.Response`` used in streaming mode.

    The read-once semantics of a genuinely streamed response are modelled:
    once the lines have been iterated, the body can no longer be read. Real
    httpx raises ``httpx.StreamConsumed`` there — a ``RuntimeError``, not an
    ``httpx.RequestError`` — so a fake that always answers ``aread()``
    would hide exactly that defect.
    """

    def __init__(
        self,
        status_code: int,
        *,
        content_type: str = "text/event-stream",
        lines: Optional[Iterable[str]] = None,
        body: bytes = b"",
        headers: Optional[Dict[str, str]] = None,
    ) -> None:
        self.status_code = status_code
        self.headers = headers or {}
        self.headers.setdefault("content-type", content_type)
        self._lines = list(lines or [])
        self._body = body
        self._consumed = False

    async def aiter_lines(self):
        self._consumed = True
        for line in self._lines:
            yield line

    async def aread(self) -> bytes:
        if self._consumed:
            raise httpx.StreamConsumed()
        return self._body


class _FakeStreamContext:
    """Async context manager returned by ``fake.stream(...)``."""

    def __init__(self, response: _FakeStreamResponse) -> None:
        self._response = response

    async def __aenter__(self) -> _FakeStreamResponse:
        return self._response

    async def __aexit__(self, *exc_info: Any) -> bool:
        return False


def make_spy_client(
    captured: dict,
    *,
    status_code: int = 200,
    body: Optional[dict] = None,
    headers: Optional[Dict[str, str]] = None,
    stream_content: str = "ok",
    stream_usage: Optional[dict] = None,
    stream_reasoning: str = "",
    stream_content_type: str = "text/event-stream",
    post_body: Optional[dict] = None,
    post_status_code: Optional[int] = None,
) -> Any:
    """Return a ``patch("httpx.AsyncClient")`` double covering both dialects.

    ``captured`` records:

    * ``ctor_args`` / ``ctor_kwargs`` — how the client was constructed
    * ``stream_url`` / ``stream_headers`` / ``stream_payload`` — the streaming
      request (the production path)
    * ``post_url`` / ``post_headers`` / ``post_payload`` — the buffered
      fallback request
    * ``post_count`` — how many buffered requests were issued, which is how
      tests assert that the fallback did *not* trigger

    ``status_code`` drives the streaming response; ``post_status_code``
    overrides the status of the buffered fallback response. They differ when
    the provider rejects streaming but serves buffered requests fine — the
    shape a real provider exhibits.
    """
    response_body = body if body is not None else {
        "code": 0,
        "choices": [{"message": {"content": "ok"}}],
    }
    buffered_body = post_body if post_body is not None else response_body
    buffered_status = post_status_code if post_status_code is not None else status_code

    def _spy(*args, **kwargs):
        captured["ctor_args"] = args
        captured["ctor_kwargs"] = dict(kwargs)
        fake = MagicMock()
        fake.__aenter__ = AsyncMock(return_value=fake)
        fake.__aexit__ = AsyncMock(return_value=None)

        stream_response = _FakeStreamResponse(
            status_code,
            content_type=stream_content_type,
            lines=_stream_lines(
                response_body,
                stream_content,
                stream_reasoning,
                stream_usage,
            ),
            body=json.dumps(response_body, ensure_ascii=False).encode("utf-8"),
            headers=dict(headers or {}),
        )

        def _stream(method, url, **stream_kwargs):
            captured["stream_method"] = method
            captured["stream_url"] = url
            captured["stream_headers"] = stream_kwargs.get("headers", {})
            captured["stream_payload"] = stream_kwargs.get("json")
            return _FakeStreamContext(stream_response)

        fake.stream = _stream

        post_response = MagicMock()
        post_response.status_code = buffered_status
        post_response.json.return_value = buffered_body
        post_response.text = json.dumps(buffered_body, ensure_ascii=False)
        post_response.content = post_response.text.encode("utf-8")
        post_response.headers = dict(headers or {})

        async def _post(*post_args, **post_kwargs):
            captured["post_count"] = captured.get("post_count", 0) + 1
            captured["post_url"] = post_args[0] if post_args else post_kwargs.get("url")
            captured["post_headers"] = post_kwargs.get("headers", {})
            captured["post_payload"] = post_kwargs.get("json")
            return post_response

        fake.post = _post
        return fake

    return patch("httpx.AsyncClient", side_effect=_spy)
