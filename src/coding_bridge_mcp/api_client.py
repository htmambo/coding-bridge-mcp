"""OpenAI-compatible HTTP API client for coding plan services."""

from __future__ import annotations

import asyncio
import json
import random
import re
import time
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Tuple
from urllib.parse import urlparse

import httpx

from coding_bridge_mcp.config import Settings
from coding_bridge_mcp.logging_config import get_logger

logger = get_logger(__name__)

_MAX_ERROR_BODY_CHARS = 4096


def _build_client_kwargs(settings: Settings) -> Dict[str, Any]:
    """Return httpx.AsyncClient kwargs derived from settings.proxy_mode.

    | PROXY      | trust_env | proxy transport                         |
    |------------|-----------|------------------------------------------|
    | false (def)| False     | not set (no env injection, no override)  |
    | true / env | True      | not set                                  |
    | custom     | False     | scheme-specific AsyncHTTPTransport mounts|

    Centralising this keeps the call() body free of branching logic and gives
    tests a single seam to assert on. ``httpx>=0.28`` accepts one ``proxy``
    value, so custom HTTP/HTTPS endpoints use transport mounts instead of a
    mapping passed to the removed ``proxy`` parameter.
    """
    timeout = httpx.Timeout(
        timeout=settings.timeout_seconds,
        connect=settings.connect_timeout_seconds,
        read=settings.timeout_seconds,
        write=settings.write_timeout_seconds,
        pool=settings.pool_timeout_seconds,
    )
    limits = httpx.Limits(
        max_connections=settings.max_connections,
        max_keepalive_connections=settings.max_keepalive_connections,
    )
    common: Dict[str, Any] = {"timeout": timeout, "limits": limits}

    mode = settings.proxy_mode
    if mode == "custom":
        mounts: Dict[str, httpx.AsyncBaseTransport] = {}
        if settings.proxy_http is not None:
            mounts["http://"] = httpx.AsyncHTTPTransport(
                proxy=settings.proxy_http.url()
            )
        if settings.proxy_https is not None:
            mounts["https://"] = httpx.AsyncHTTPTransport(
                proxy=settings.proxy_https.url()
            )
        return {**common, "trust_env": False, "mounts": mounts}
    if mode in {"true", "env"}:
        return {**common, "trust_env": True}
    # mode == "false" — default; never honor env, never use proxy override.
    return {**common, "trust_env": False}


class ApiError(Exception):
    """Raised when the API returns an error.

    ``retryable`` tells the retry loop whether another attempt is worthwhile;
    ``retry_after`` carries the server-provided delay hint (seconds) when the
    response included a parseable ``Retry-After`` header.
    """

    def __init__(
        self,
        message: str,
        *,
        retryable: bool = False,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.retry_after = retry_after


class _StreamUnsupported(Exception):
    """Raised internally when the provider cannot serve a streaming request.

    ``body`` carries the response body when one was already read. A provider
    that ignores the ``stream`` flag sends the complete answer as a plain
    JSON body; handing that body back lets the caller parse it instead of
    requesting the answer a second time.

    ``reason`` names the trigger so the fallback can be counted per cause
    (``status_blame`` / ``non_sse`` / ``no_frames``) — the earliest signal
    that a provider changed its streaming contract.

    This is a control-flow signal, not a user-facing error — it never escapes
    ``_request_attempt``.
    """

    def __init__(self, body: bytes | None = None, reason: str = "") -> None:
        super().__init__("streaming not supported by provider")
        self.body = body
        self.reason = reason


class _UnparsedBody(Exception):
    """Raised when a 200 response body has no usable chat structure.

    This separates *structural* failures — the body is not a chat completion
    at all (empty, NDJSON, a mislabelled event stream) — from *semantic*
    ones such as a provider error code or an empty answer. A structural
    failure means the answer was never delivered, so re-requesting it in
    buffered mode is the only way forward; a semantic failure would produce
    the same result again.
    """

    def __init__(self, body: bytes) -> None:
        super().__init__("response body has no usable chat structure")
        self.body = body


class _LineCapture:
    """Capture the raw lines of a response while they are being parsed.

    A response body can be read only once: once ``httpx`` has iterated the
    stream, ``aread()`` raises ``httpx.StreamConsumed`` — a ``RuntimeError``
    rather than an ``httpx.RequestError``, so it would slip past the
    transport-error mapping and escape the retry layer entirely.

    The body of a response that turns out *not* to be an event stream is
    still needed (it may carry the complete answer), so the lines are kept
    while they are parsed and released as soon as the first frame proves
    the stream is usable.
    """

    def __init__(self) -> None:
        self._lines: List[str] = []
        self._capturing = True

    def capture(self, lines: Any) -> Any:
        """Return an async iterator over ``lines`` that also records them."""
        return self._capture(lines)

    async def _capture(self, lines: Any) -> Any:
        async for line in lines:
            if self._capturing:
                self._lines.append(line)
            yield line

    def release(self) -> None:
        """Stop capturing and drop what was captured so far."""
        self._capturing = False
        self._lines.clear()

    def body(self) -> bytes:
        """Return the captured lines as a body the buffered parser accepts.

        The lines are rejoined with ``\\n``: httpx strips the line
        terminators, and JSON does not care how its whitespace is laid out.
        """
        return "\n".join(self._lines).encode("utf-8")


# Keywords in error responses that indicate a retryable rate-limit / throttling
# condition, even when the HTTP status code is not 429 (e.g. qianfan returns 200
# with a provider-level error on burst protection).
#
# Note: this list is intentionally narrower than "quota exceeded" alone —
# providers (notably sensenova) return 4xx messages like "Workspace allocated
# quota exceeded" for HARD configuration limits (max_tokens wall, etc.) that
# the client must NOT retry. The override list below takes precedence and is
# the single source of truth for "hard error, do not retry". See
# ``_NON_RETRYABLE_OVERRIDE_KEYWORDS`` and ``_first_override_keyword``.
_RETRYABLE_RATE_LIMIT_HINTS = (
    "request burst",
    "rate limit",
    "rate-limit",
    "too many requests",
    "system protection",
    "系统保护",
    "限流",
    "throttl",
)

# Defensive override: body keywords that indicate a non-transient
# configuration / billing / hard-limit error. When present, the response must
# NOT be treated as a retryable rate-limit regardless of HTTP status.
# Tested explicitly in ``tests/test_api_client_retry.py``.
_NON_RETRYABLE_OVERRIDE_KEYWORDS = (
    "workspace allocated quota",
    "workspace quota",
    "insufficient balance",
    "insufficient credits",
    "余额不足",
    "欠费",
    "payment required",
    "subscription expired",
    "billing limit",
    "plan limit",
)


def _is_retryable_status(status_code: int) -> bool:
    """Return True for HTTP status codes we should retry on."""
    if status_code == 429:
        return True
    if 500 <= status_code < 600:
        return True
    return False


def _flatten_body_text(body: Any) -> str:
    """Return a lowercased flattened string of all string values in ``body``.

    Walks dicts and lists up to depth 3 so nested error objects like
    ``{"error": {"message": "..."}}`` are covered. The single string input
    case is the fast path. Any other shape falls back to ``repr()``.
    """
    if isinstance(body, str):
        return body.lower()
    if isinstance(body, dict):
        parts: list[str] = []

        def _walk(obj: Any, depth: int = 0) -> None:
            if depth > 3:
                return
            if isinstance(obj, str):
                parts.append(obj)
            elif isinstance(obj, dict):
                for v in obj.values():
                    _walk(v, depth + 1)
            elif isinstance(obj, list):
                for v in obj:
                    _walk(v, depth + 1)

        _walk(body)
        return " ".join(parts).lower()
    return str(body).lower()


def _first_override_keyword(body: Any) -> str | None:
    """Return the first ``_NON_RETRYABLE_OVERRIDE_KEYWORDS`` that matches ``body``,
    or ``None`` if none match. Used for diagnostic logging when the override
    short-circuits the retry decision in ``_request_attempt``.
    """
    text = _flatten_body_text(body)
    for kw in _NON_RETRYABLE_OVERRIDE_KEYWORDS:
        if kw in text:
            return kw
    return None


def _body_hints_rate_limit(body: Any) -> bool:
    """Heuristic: does the response body mention a transient rate-limit / throttling
    condition that warrants retry?

    Two-step logic:
      1. If any ``_NON_RETRYABLE_OVERRIDE_KEYWORDS`` matches, return ``False``
         — hard configuration / billing errors must never look like rate limits.
      2. Otherwise, scan for ``_RETRYABLE_RATE_LIMIT_HINTS``.

    Robust against varying field names across providers (``message``,
    ``error_msg``, ``msg``, ``error.message``, etc.) without needing an
    exhaustive schema list. Case-insensitive substring match tolerates
    variations like ``"Workspace Allocated Quota"`` or ``"workspace  allocated  quota"``.
    """
    text = _flatten_body_text(body)
    if any(kw in text for kw in _NON_RETRYABLE_OVERRIDE_KEYWORDS):
        return False
    return any(kw in text for kw in _RETRYABLE_RATE_LIMIT_HINTS)


def _body_mentions_stream(body: bytes | str) -> bool:
    """Return True when an error body blames the ``stream`` parameter.

    Providers that do not implement streaming usually answer a streaming
    request with a 400 whose message mentions ``stream``. That specific
    case is the signal to retry the same request in buffered mode; every
    other error keeps its normal semantics.
    """
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = body
    return "stream" in text.lower()


def _extract_retry_after(headers: Dict[str, Any]) -> float | None:
    """Parse Retry-After header (delay-seconds or HTTP-date) into seconds.

    Returns None when the header is absent or unparseable.
    """
    raw = headers.get("retry-after")
    if raw is None:
        # httpx lowercases header names by default; try original-case just in case.
        raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        pass
    # HTTP-date form (RFC 7231 §7.1.3), e.g. "Wed, 21 Oct 2015 07:28:00 GMT".
    # Best-effort: any parse failure is treated the same as a missing header.
    try:
        retry_at = parsedate_to_datetime(str(raw))
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at is None:  # defensive; parsedate_to_datetime raises on 3.10+
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())


def _compute_backoff_delay(
    attempt: int,
    base_delay: float,
    max_delay: float = 30.0,
    retry_after: float | None = None,
) -> float:
    """Compute exponential backoff delay for the given (0-based) attempt.

    ``attempt`` is 0 for the first retry.  Delay grows as
    ``base_delay * 2^attempt`` capped at ``max_delay``, plus ±20% jitter.
    When ``retry_after`` is provided and is larger, it wins (never wait less
    than the server asked).
    """
    exponential = min(base_delay * (2**attempt), max_delay)
    # ±20% jitter
    jitter = exponential * random.uniform(-0.2, 0.2)
    delay = exponential + jitter
    if retry_after is not None and retry_after > delay:
        delay = retry_after
    return max(0.0, delay)


_PROVIDER_SUCCESS_CODES = frozenset({"0", "ok", "success", "200"})


def _provider_error_code(payload: Dict[str, Any]) -> int | None:
    """Return the provider's own error code, or ``None`` when there is none.

    Providers such as qianfan wrap the OpenAI shape with a ``code`` field:
    ``0`` means success, anything else is an error. The value is not always an
    int — some gateways send ``null``, a numeric string, or an HTTP-style
    success literal — so it is normalised here.

    ``None`` (the key is absent or ``null``) means "no error". Known success
    literals are treated as success too; a value that cannot be parsed is
    reported as an error, because treating an unreadable code as success would
    silently swallow a real failure.
    """
    raw = payload.get("code")
    if raw is None:
        return None
    if isinstance(raw, str):
        stripped = raw.strip().lower()
        if stripped in _PROVIDER_SUCCESS_CODES:
            return 0
    if isinstance(raw, bool):
        return -1
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return -1
    # ``200`` is a success literal (some gateways echo the HTTP status), and it
    # must mean the same thing whether it arrives as ``"200"`` or as ``200``.
    return 0 if value == 200 else value


def _provider_error_message(payload: Dict[str, Any]) -> str:
    """Extract the provider's error message from a payload.

    Field names differ across providers (``error_msg`` on qianfan,
    ``message`` elsewhere, ``msg`` on some gateways), so all known aliases are
    tried in turn.
    """
    for key in ("error_msg", "message", "msg", "error"):
        value = payload.get(key)
        if isinstance(value, dict):
            nested = value.get("message") or value.get("detail")
            if nested:
                return str(nested)
            return str(value)
        if value:
            return str(value)
    return "unknown error"


def _provider_error_retryable(payload: Dict[str, Any]) -> bool:
    """Return True when a provider-level error is worth retrying.

    Mirrors the classification the HTTP-status path applies: hard
    configuration / billing errors are never retried, while rate-limit and
    burst-protection messages are.
    """
    if _first_override_keyword(payload) is not None:
        return False
    return _body_hints_rate_limit(payload)


_STREAM_FALLBACK_STATUSES = (400, 404, 405, 415, 422, 501)

# Words that, together with a "stream"-shaped term, indicate the provider
# rejected the request *because* of streaming — the only case where retrying
# without ``stream`` is the right move.
# Negation words that mean the provider refused the request *because* of
# streaming. They are specific enough to be decisive on their own once the
# body mentions streaming at all.
_STREAM_NEGATION_HINTS_SPECIFIC = (
    "not support",
    "unsupported",
    "not implemented",
    "not currently supported",
    "not enabled",
    "not available",
    "unavailable",
    "不支持",
    "未实现",
    "未开启",
    "不可用",
)

# Generic rejection words. They also occur in unrelated errors ("invalid api
# key", "unknown model", "account disabled"), so they only blame the stream
# when the *same* message mentions streaming as well.
_STREAM_NEGATION_HINTS_GENERIC = (
    "invalid",
    "unknown",
    "not allowed",
    "disabled",
    "无效",
    "非法",
)

# Values that name the offending parameter in an error body ("param": "stream").
# A provider that reports the parameter it rejected is talking about the
# stream itself, even when the message itself does not repeat the word.
_STREAM_PARAMETER_NAMES = frozenset({"stream", "streaming", "stream_parameter"})

# ``stream`` as a standalone word, so "upstream" / "downstream" do not match.
# Only letters are excluded at the boundaries: "text/event-stream" and
# "stream_data" therefore match on purpose, while "restreaming" and
# "streamer" do not.
_STREAM_TERM_RE = re.compile(r"(?<![a-z])(?:streaming|streamed|streams?)(?![a-z])")


def _mentions_stream(text: str) -> bool:
    """Return True when the text mentions streaming.

    ``stream`` must appear as a standalone word, so "upstream" / "downstream"
    do not match; the Chinese wording is accepted too.
    """
    lowered = text.lower()
    return bool(_STREAM_TERM_RE.search(lowered)) or "流式" in lowered or "串流" in lowered


def _message_units(text: str) -> List[Tuple[str, str]]:
    """Split an error body into its ``(key, value)`` message units.

    A JSON error body holds several strings: the message, the offending
    parameter, an echoed request field. Only the unit that actually contains
    the rejection word matters — combining a word from one field with a
    stream mention from another field is what makes "invalid api key" plus an
    echoed ``"stream": true`` look like a stream rejection.

    A body that is not JSON is a single unit. The traversal is iterative so
    that a pathologically nested body cannot raise ``RecursionError``.

    Only *string* leaves become units: a non-string scalar (a number, a
    boolean) produces nothing. That is what keeps an echoed request body
    (``"stream": true``) from being read as a mention of streaming — the
    key is dropped together with its non-string value. Do not "fix" this by
    stringifying scalars: it would reintroduce the echoed-body false
    positive this unit split was made to remove.
    """
    try:
        data = json.loads(text)
    except Exception:
        return [("", text)]

    units: List[Tuple[str, str]] = []
    stack: List[Tuple[str, Any]] = [("", data)]
    while stack:
        key, node = stack.pop()
        if isinstance(node, str):
            units.append((key, node))
        elif isinstance(node, dict):
            for item_key, item in node.items():
                stack.append((str(item_key), item))
        elif isinstance(node, list):
            for item in node:
                stack.append((key, item))
    return units or [("", text)]


def _body_blames_stream(body: bytes | str) -> bool:
    """Return True when an error body blames the ``stream`` parameter.

    Providers that do not implement streaming answer a streaming request with
    an error mentioning ``stream``. Only that specific case means "retry
    without streaming"; every other error keeps its normal semantics.

    The match is deliberately narrow. A bare ``"stream" in body`` would also
    fire on unrelated text (``upstream``, ``downstream``, an echoed
    ``"stream": true`` request field), and each false positive costs a full
    extra round trip — a request that is doomed to fail again.

    So the rules are, per message unit (a ``key: value`` pair of the error
    body):

    * a *specific* negation word ("not supported", "unsupported", ...) blames
      the stream when the same unit mentions streaming, or when the body
      names the stream parameter ("param": "stream");
    * a *generic* rejection word ("invalid", "unknown", "not allowed",
      "disabled") — which also occurs in unrelated errors such as
      "invalid api key" — only blames the stream when the same unit mentions
      streaming.

    Known limitation: a provider that splits the message and the parameter
    across two fields ("error_msg": "not supported", "param": "stream") is
    only caught through the parameter name, not through the message.
    """
    if isinstance(body, bytes):
        text = body.decode("utf-8", errors="replace")
    else:
        text = body

    units = _message_units(text)
    # A unit whose value *is* the parameter name means the provider is
    # talking about the stream parameter itself.
    names_stream_parameter = any(
        value.strip().lower() in _STREAM_PARAMETER_NAMES for _, value in units
    )

    for key, value in units:
        haystack = f"{key}: {value}".lower()
        if any(hint in haystack for hint in _STREAM_NEGATION_HINTS_SPECIFIC):
            if _mentions_stream(haystack) or names_stream_parameter:
                return True
        elif any(hint in haystack for hint in _STREAM_NEGATION_HINTS_GENERIC):
            if _mentions_stream(haystack):
                return True
    return False


def _safe_url(url: str) -> str:
    """Return scheme+host+path of ``url`` with any credentials/query/fragment stripped.

    Used for logging to avoid leaking credentials that some providers place in
    the URL.
    """
    parsed = urlparse(url)
    host = parsed.hostname or ""
    # IPv6 addresses must be wrapped in brackets.
    if ":" in host:
        host = f"[{host}]"
    if parsed.port is not None:
        netloc = f"{host}:{parsed.port}"
    else:
        netloc = host
    return f"{parsed.scheme}://{netloc}{parsed.path or ''}"


def _bounded_text(value: Any, limit: int = _MAX_ERROR_BODY_CHARS) -> str:
    """Return a bounded diagnostic string suitable for errors and logs."""
    text = value if isinstance(value, str) else repr(value)
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"


# Transport failures a retry cannot fix: a malformed response, a redirect
# loop, an unsupported scheme. Retrying them only burns the backoff budget
# before the very same failure repeats.
_NON_RETRYABLE_REQUEST_ERRORS = (
    httpx.DecodingError,
    httpx.TooManyRedirects,
    httpx.UnsupportedProtocol,
)


def _map_transport_error(
    exc: Exception,
    *,
    url: str,
    model: str,
    started_at: float,
) -> ApiError:
    """Map an httpx transport exception to an ``ApiError``.

    Both request paths (streaming and buffered) funnel their transport
    failures through this helper, so a timeout always reads the same way and
    is always worth retrying. Mapping the same exception in two places led
    to the two paths drifting apart.

    The message is bounded because ``str(exc)`` of an httpx error can carry
    the full request URL, and that message reaches the MCP caller.
    """
    elapsed_ms = round((time.perf_counter() - started_at) * 1000, 2)
    if isinstance(exc, httpx.TimeoutException):
        logger.error(
            "http_request_timeout",
            url=url,
            model=model,
            elapsed_ms=elapsed_ms,
        )
        return ApiError(
            f"API request timed out: {type(exc).__name__}", retryable=True
        )
    retryable = not isinstance(exc, _NON_RETRYABLE_REQUEST_ERRORS)
    detail = _bounded_text(str(exc))
    logger.error(
        "http_request_failed",
        url=url,
        model=model,
        error=detail,
        elapsed_ms=elapsed_ms,
        retryable=retryable,
    )
    return ApiError(
        f"API request failed: {type(exc).__name__}: {detail}", retryable=retryable
    )


def _normalize_usage(usage: Dict[str, Any] | None) -> Dict[str, Any] | None:
    """Normalize provider-specific usage dict into a stable schema.

    Returns a dict with these keys (missing values default to 0):

    - ``prompt_tokens``      — input tokens for this turn
    - ``completion_tokens``  — output tokens for this turn
    - ``total_tokens``       — sum of the two
    - ``cached_tokens``      — input tokens served from cache (Anthropic-style)
    - ``cache_creation_input_tokens``  — tokens written to cache this turn
    - ``cache_read_input_tokens``      — tokens read from cache this turn

    Both volcengine-coding and xfyun-coding are OpenAI-compatible. The
    OpenAI/Ark convention is ``usage.prompt_tokens_details.cached_tokens``;
    some providers (notably older xfyun responses) put it at the top level
    as ``cached_tokens``. We accept both shapes and emit the Anthropic-style
    triple so downstream consumers have a stable contract.

    If ``usage`` is ``None`` or empty, returns ``None``.
    """
    if not usage:
        return None

    def _coerce_int(value: Any) -> int:
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0

    prompt = _coerce_int(usage.get("prompt_tokens"))
    completion = _coerce_int(usage.get("completion_tokens"))
    total = _coerce_int(usage.get("total_tokens")) or (prompt + completion)

    details = usage.get("prompt_tokens_details") or {}
    if isinstance(details, dict):
        cached = _coerce_int(details.get("cached_tokens"))
    else:
        cached = 0
    # Fallback: top-level cached_tokens (some xfyun responses).
    if not cached:
        cached = _coerce_int(usage.get("cached_tokens"))

    return {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": total,
        "cached_tokens": cached,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
    }


async def _iter_sse_payloads(lines: Any) -> Any:
    """Yield decoded JSON payloads from an SSE line stream.

    Handles the OpenAI-compatible ``data: {json}`` framing plus the
    ``data: [DONE]`` sentinel. Blank lines and comment lines (``: ...``)
    are skipped. Malformed JSON raises ``ApiError`` — a truncated stream is
    a real failure, not something to paper over with a partial answer.
    """
    async for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith(":"):
            continue
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if not data or data == "[DONE]":
            continue
        try:
            payload = json.loads(data)
        except Exception as exc:
            raise ApiError(
                f"Failed to parse streaming chunk: {exc}\nData: {_bounded_text(data)}"
            )
        if isinstance(payload, dict):
            yield payload


def _accumulate_stream_chunk(
    payload: Dict[str, Any],
    content_parts: List[str],
    reasoning_parts: List[str],
) -> Dict[str, Any] | None:
    """Fold one streaming chunk into the accumulators; return its usage if any.

    OpenAI-compatible streams put the assistant text in ``choices[0].delta.content``
    and the thinking chain in ``choices[0].delta.reasoning_content``. The
    terminal chunk carries ``usage``; earlier chunks omit it.

    Failures ride on the stream itself in three shapes, all of which must be
    surfaced rather than silently skipped:

    * a provider-specific ``code`` (qianfan: ``code != 0`` with HTTP 200),
    * an OpenAI-style ``error`` object,
    * neither — in which case the frame simply carries no content.
    """
    code = _provider_error_code(payload)
    if code is not None and code != 0:
        message = _provider_error_message(payload)
        logger.error(
            "provider_error_code",
            code=code,
            error_message=message,
        )
        override_match = _first_override_keyword(payload)
        if override_match is not None:
            logger.warning(
                "non_retryable_override",
                code=code,
                matched_keyword=override_match,
            )
            retryable = False
        else:
            retryable = _provider_error_retryable(payload)
        raise ApiError(
            f"API error {code}: {message} (sid={payload.get('sid')})",
            retryable=retryable,
        )

    error = payload.get("error")
    if error and isinstance(error, (dict, str)):
        message = _provider_error_message(payload)
        logger.error("stream_error_frame", error_message=message)
        raise ApiError(
            f"API stream error: {message}",
            retryable=_provider_error_retryable(payload),
        )

    usage = payload.get("usage")
    choices = payload.get("choices")
    # A malformed frame must not raise an unclassified error: guard the shape
    # and simply ignore frames that carry nothing usable.
    if not isinstance(choices, list) or not choices:
        return usage
    first = choices[0]
    if not isinstance(first, dict):
        return usage
    delta = first.get("delta")
    if not isinstance(delta, dict):
        return usage
    text = delta.get("content")
    if isinstance(text, str) and text:
        content_parts.append(text)
    reasoning = delta.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        reasoning_parts.append(reasoning)
    return usage


class ApiClient(ABC):
    """Abstract client for calling provider models."""

    @abstractmethod
    async def call(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 1.0,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Return (assistant_content, usage_dict_or_none)."""
        raise NotImplementedError

    async def aclose(self) -> None:
        """Release client resources. Stateless test clients may keep the default no-op."""


class HttpApiClient(ApiClient):
    """OpenAI-compatible HTTP client (uses APIPassword / API key)."""

    def __init__(self, settings: Settings):
        self.settings = settings
        self._http_client: httpx.AsyncClient | None = None
        self._http_client_lock = asyncio.Lock()

    async def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is not None:
            return self._http_client
        async with self._http_client_lock:
            if self._http_client is None:
                self._http_client = httpx.AsyncClient(
                    **_build_client_kwargs(self.settings)
                )
            return self._http_client

    async def aclose(self) -> None:
        async with self._http_client_lock:
            client = self._http_client
            self._http_client = None
        if client is not None:
            await client.aclose()

    async def call(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float = 1.0,
    ) -> Tuple[str, Dict[str, Any] | None]:
        max_retries = self.settings.max_retries
        base_delay = self.settings.retry_base_delay

        last_exc: BaseException | None = None
        for attempt in range(max_retries + 1):
            try:
                return await self._request_attempt(messages, model, temperature)
            except ApiError as exc:
                last_exc = exc
                if attempt >= max_retries:
                    raise
                # Decide if this error is worth retrying.
                if not exc.retryable:
                    raise
                delay = _compute_backoff_delay(
                    attempt, base_delay, retry_after=exc.retry_after
                )
                safe_url = _safe_url(self.settings.api_url)
                logger.warning(
                    "http_retry",
                    url=safe_url,
                    model=model,
                    attempt=attempt + 1,
                    max_retries=max_retries,
                    delay_seconds=round(delay, 3),
                    reason=_bounded_text(str(exc), 200),
                )
                await asyncio.sleep(delay)
        # Should be unreachable — loop either returns or raises.
        if last_exc is not None:
            raise last_exc
        raise ApiError("request failed for an unknown reason")

    async def _request_attempt(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Perform one attempt of the retry loop, with a safety net.

        Uses streaming by default so that long thinking-mode generations
        deliver their first bytes within seconds instead of blocking until
        the whole response is buffered. Falls back to a non-streaming request
        when the provider rejects ``stream`` or answers with a non-SSE body.

        ``settings.use_streaming=False`` skips the streaming path entirely —
        the rollback switch for a provider whose streaming behaviour is
        broken in a way the automatic fallback cannot cover.

        Raises ``ApiError`` on failure; ``ApiError.retryable`` tells the caller
        whether retrying makes sense.
        """
        try:
            return await self._request_with_fallback(messages, model, temperature)
        except ApiError:
            # Already classified — keep its retry semantics untouched.
            raise
        except Exception as exc:
            # Last line of defence. The retry loop only understands
            # ``ApiError``, so an unclassified exception (an httpx error that
            # is not a ``RequestError``, a programming mistake, ...) would
            # otherwise escape the retry loop and crash the whole MCP call.
            # It is not retried: an unknown failure is not known to be
            # transient, and retrying it would repeat the same mistake.
            #
            # The message is bounded because the text of an arbitrary
            # exception is untrusted and reaches the MCP caller.
            logger.exception(
                "unclassified_request_error",
                model=model,
                error=_bounded_text(str(exc)),
            )
            raise ApiError(
                f"API request failed unexpectedly: {_bounded_text(str(exc))}",
                retryable=False,
            ) from exc

    async def _request_with_fallback(
        self,
        messages: List[Dict[str, str]],
        model: str,
        temperature: float,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Run one request, falling back to buffered mode when needed.

        Invariant: the fallback logic lives in the ``except
        _StreamUnsupported`` handler *below*, and that handler may issue
        another HTTP request. Python does not route an exception raised
        inside a handler to a sibling handler of the same ``try``, so
        anything raised by the fallback path propagates out of this method
        unchanged — which is exactly why the safety net sits in the caller
        (``_request_attempt``) and not here. Do not move the fallback logic
        into a sibling ``except`` clause of this method's ``try``: the safety
        net would stop covering it.
        """
        use_streaming = self.settings.use_streaming
        payload: Dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": use_streaming,
            "temperature": temperature,
            "max_tokens": self.settings.max_tokens,
        }
        headers = {
            "Authorization": f"Bearer {self.settings.api_password}",
            "Content-Type": "application/json",
        }

        safe_url = _safe_url(self.settings.api_url)
        logger.info(
            "http_request",
            url=safe_url,
            model=model,
            message_count=len(messages),
            request_chars=sum(
                len(m["content"]) for m in messages if isinstance(m.get("content"), str)
            ),
            stream=use_streaming,
        )
        logger.debug("http_request_payload", model=model, max_tokens=self.settings.max_tokens)

        started_at = time.perf_counter()
        try:
            client = await self._get_http_client()
            if not use_streaming:
                result = await self._buffered_request(
                    client, payload, headers, model, safe_url, started_at
                )
            else:
                result = await self._request_streaming(
                    client, payload, headers, model, safe_url, started_at
                )
        except _StreamUnsupported as exc:
            # The provider cannot serve this request as a stream. If it already
            # produced a complete answer (it ignored the ``stream`` flag),
            # parse that body rather than asking for the answer a second time
            # — a second request would bill the generation twice and would
            # block until the whole response is buffered again.
            logger.info(
                "stream_unsupported_fallback",
                url=safe_url,
                model=model,
                elapsed_ms=round((time.perf_counter() - started_at) * 1000, 2),
                reason=exc.reason,
                has_body=exc.body is not None,
                body_bytes=len(exc.body) if exc.body is not None else 0,
            )
            if exc.body is not None:
                try:
                    result = self._parse_buffered_body(exc.body, model, safe_url)
                except _UnparsedBody as unparsed:
                    # The provider answered 200 but the body carries no usable
                    # chat structure — the answer never arrived. Re-request it
                    # in buffered mode, which is the only way to get one.
                    logger.info(
                        "stream_body_unparsed_retry",
                        url=safe_url,
                        model=model,
                        body_bytes=len(unparsed.body),
                    )
                    payload["stream"] = False
                    result = await self._buffered_request(
                        client, payload, headers, model, safe_url, started_at
                    )
            else:
                payload["stream"] = False
                result = await self._buffered_request(
                    client, payload, headers, model, safe_url, started_at
                )
        except httpx.RequestError as exc:
            raise _map_transport_error(
                exc, url=safe_url, model=model, started_at=started_at
            ) from exc

        content, usage = result
        return content, usage

    async def _request_streaming(
        self,
        client: httpx.AsyncClient,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        model: str,
        safe_url: str,
        started_at: float,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Stream the response and fold the chunks into (content, usage).

        Raises ``_StreamUnsupported`` when the provider answers with a
        non-SSE body or an HTTP error that indicates ``stream`` is not
        accepted — the caller then retries in buffered mode.
        """
        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        usage: Dict[str, Any] | None = None

        async with client.stream(
            "POST", self.settings.api_url, headers=headers, json=payload
        ) as response:
            if response.status_code != 200:
                # ``aread()`` is safe here: nothing has consumed the stream
                # yet, so the body is still available.
                body = await response.aread()
                # A status that blames ``stream`` means the provider does not
                # accept streaming requests — fall back to buffered mode.
                # Any other error (429 / 5xx / auth) must keep its normal
                # retry semantics, so it is raised, not swallowed.
                if response.status_code in _STREAM_FALLBACK_STATUSES and _body_blames_stream(body):
                    # No body is handed back here: this response describes a
                    # rejected request, not an answer. The answer only exists
                    # after a buffered retry.
                    raise _StreamUnsupported(reason="status_blame")
                # _raise_for_http_error always raises.
                self._raise_for_http_error(response, body, model, safe_url)

            content_type = (response.headers.get("content-type") or "").lower()
            if "text/event-stream" not in content_type:
                # The provider ignored the ``stream`` flag and answered with a
                # plain JSON body. The complete answer is already here — hand
                # it back so the caller can parse it instead of issuing a
                # second request (which would bill the generation twice).
                # The stream has not been consumed yet, so reading it is safe.
                raise _StreamUnsupported(body=await response.aread(), reason="non_sse")

            frame_count = 0
            # The body cannot be read again once the stream has been
            # iterated — httpx raises ``StreamConsumed`` — so the lines are
            # captured while they are parsed. The capture is released as soon
            # as a frame proves the stream is a usable event stream.
            capture = _LineCapture()
            async for chunk in _iter_sse_payloads(capture.capture(response.aiter_lines())):
                frame_count += 1
                if frame_count == 1:
                    capture.release()
                chunk_usage = _accumulate_stream_chunk(
                    chunk, content_parts, reasoning_parts
                )
                if chunk_usage:
                    usage = chunk_usage

            if frame_count == 0:
                # The response claimed to be an event stream but carried no
                # frame at all — a gateway that mislabelled its content type.
                # The answer never arrived, so this is a structural failure
                # and the buffered path may still deliver one. The captured
                # lines are handed back so an already-complete answer can be
                # parsed instead of being requested a second time.
                raise _StreamUnsupported(body=capture.body(), reason="no_frames")

        content = "".join(content_parts)
        reasoning = "".join(reasoning_parts)

        logger.info(
            "http_response",
            url=safe_url,
            model=model,
            status_code=200,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000, 2),
            stream=True,
            content_chars=len(content),
            reasoning_chars=len(reasoning),
            frames=frame_count,
        )

        if not content:
            hint = (
                " (model returned only reasoning_content; the final answer is "
                "empty — retry with a larger max_tokens, or switch to a "
                "non-thinking model)"
                if reasoning
                else ""
            )
            raise ApiError(f"API returned empty content{hint}", retryable=False)

        return content, _normalize_usage(usage)

    async def _buffered_request(
        self,
        client: httpx.AsyncClient,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        model: str,
        safe_url: str,
        started_at: float,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Issue a buffered request, mapping transport errors to ``ApiError``.

        Every buffered request goes through this helper so that a timeout or
        connection failure is always reported as a retryable ``ApiError``.
        Doing the mapping inline at each call site led to a branch that
        silently let raw ``httpx`` exceptions escape.
        """
        try:
            return await self._request_buffered(
                client, payload, headers, model, safe_url, started_at
            )
        except httpx.RequestError as exc:
            raise _map_transport_error(
                exc, url=safe_url, model=model, started_at=started_at
            ) from exc

    async def _request_buffered(
        self,
        client: httpx.AsyncClient,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        model: str,
        safe_url: str,
        started_at: float,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Perform the classic non-streaming request (fallback path)."""
        response = await client.post(
            self.settings.api_url, headers=headers, json=payload
        )
        elapsed_ms = round((time.perf_counter() - started_at) * 1000, 2)

        logger.info(
            "http_response",
            url=safe_url,
            model=model,
            status_code=response.status_code,
            elapsed_ms=elapsed_ms,
            response_bytes=len(response.content),
            stream=False,
        )

        if response.status_code != 200:
            self._raise_for_http_error(response, response.content, model, safe_url)

        try:
            return self._parse_buffered_body(response.content, model, safe_url)
        except _UnparsedBody as unparsed:
            raise ApiError(
                "Failed to parse API response: body has no usable chat structure\n"
                f"Body: {_bounded_text(unparsed.body)}",
                retryable=False,
            ) from None

    def _parse_buffered_body(
        self,
        body: bytes,
        model: str,
        safe_url: str,
    ) -> Tuple[str, Dict[str, Any] | None]:
        """Parse a buffered (non-streaming) JSON response.

        Shared by the buffered request path and the "provider ignored the
        ``stream`` flag" fallback, so both classify provider-level failures
        identically — including the hard-quota override that must never be
        retried.

        Structural failures (the body is not a chat completion at all) raise
        ``_UnparsedBody`` so the caller can re-request in buffered mode;
        semantic failures raise ``ApiError`` because re-requesting would
        produce the same result.
        """
        try:
            data = json.loads(body)
        except Exception as exc:
            raise _UnparsedBody(body) from exc

        if not isinstance(data, dict):
            raise _UnparsedBody(body)

        # An OpenAI-style error object on a 200 response is a real failure and
        # must be classified like the streaming path does — otherwise it would
        # fall through to the structural guard below and lose its retry
        # semantics and the hard-quota override.
        error = data.get("error")
        if isinstance(error, (dict, str)) and error:
            message = _provider_error_message(data)
            logger.error(
                "provider_error_message",
                url=safe_url,
                model=model,
                error_message=message,
            )
            raise ApiError(
                f"API error: {message}",
                retryable=_provider_error_retryable(data),
            )

        # Native providers may wrap their own code/message fields on top of the OpenAI shape.
        code = _provider_error_code(data)
        if code is not None and code != 0:
            message = _provider_error_message(data)
            logger.error(
                "provider_error_code",
                url=safe_url,
                model=model,
                code=code,
                error_message=message,
            )
            # Step 1: override takes precedence — hard configuration / billing
            # errors must not be retried even when the provider wraps them in
            # a code field.
            override_match = _first_override_keyword(data)
            if override_match is not None:
                logger.warning(
                    "non_retryable_override",
                    url=safe_url,
                    model=model,
                    code=code,
                    matched_keyword=override_match,
                )
                retryable = False
            else:
                # Provider-level errors are retryable when the message hints at
                # rate limiting / burst protection (e.g. qianfan's "System protection
                # triggered by request burst").
                retryable = _provider_error_retryable(data)
            raise ApiError(
                f"API error {code}: {message} (sid={data.get('sid')})",
                retryable=retryable,
            )

        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise _UnparsedBody(body) from exc

        # Thinking-mode models (e.g. deepseek-v4-pro) emit the chain-of-thought
        # in ``reasoning_content`` and the final answer in ``content``. A
        # missing/empty ``content`` means the model produced no final answer —
        # surface it explicitly rather than silently returning an empty string
        # (which would let a review tool proceed on empty input).
        #
        # A non-string content (e.g. a list of segments) is not an answer this
        # client can return either; treat it like the streaming path does.
        if not isinstance(content, str) or not content:
            # ``choices`` may be missing, None, or an empty list — guard the
            # index so the diagnostic hint itself never raises (which would
            # mask the real "empty content" cause with an IndexError).
            choices = data.get("choices") or [{}]
            msg = (choices[0] or {}).get("message") or {}
            has_reasoning = bool(msg.get("reasoning_content"))
            hint = (
                " (model returned only reasoning_content; the final answer is "
                "empty — retry with a larger max_tokens, or switch to a "
                "non-thinking model)"
                if has_reasoning
                else ""
            )
            # Empty content is usually a max_tokens issue, not a transient
            # error, so ``retryable`` stays False.
            raise ApiError(
                f"API returned empty content{hint}\nBody: {_bounded_text(data)}",
                retryable=False,
            )

        usage = _normalize_usage(data.get("usage"))
        return content, usage

    def _raise_for_http_error(
        self,
        response: httpx.Response,
        body: bytes,
        model: str,
        safe_url: str,
    ) -> None:
        """Raise ``ApiError`` for a non-200 HTTP response.

        Mirrors the retry classification rules: hard configuration / billing
        errors are never retried, 429 / 5xx and rate-limit hints are.
        """
        try:
            data = json.loads(body)
        except Exception:
            data = {}

        detail = None
        if isinstance(data, dict):
            # Use the shared extractor so ``error_msg`` (qianfan), ``message``
            # and ``msg`` are all recognised — otherwise the upstream message
            # is lost and the whole body is echoed instead.
            detail = _provider_error_message(data)
            if detail == "unknown error":
                detail = None
        body_text = body.decode("utf-8", errors="replace")
        logger.error(
            "http_error_response",
            url=safe_url,
            model=model,
            status_code=response.status_code,
            detail=detail,
        )
        # Step 1: hard configuration / billing errors must NEVER retry,
        # even when status is 429 / 5xx (e.g. sensenova's "Workspace
        # allocated quota exceeded" returns 429 but is a max_tokens wall).
        override_match = _first_override_keyword(data)
        if override_match is not None:
            logger.warning(
                "non_retryable_override",
                url=safe_url,
                model=model,
                status_code=response.status_code,
                matched_keyword=override_match,
            )
            retryable = False
        else:
            # Retryable on 429 / 5xx, or when the body hints at rate limiting.
            retryable = _is_retryable_status(response.status_code) or _body_hints_rate_limit(data)
        raise ApiError(
            f"API HTTP {response.status_code}: "
            f"{_bounded_text(detail or body_text or 'unknown error')}",
            retryable=retryable,
            retry_after=(
                _extract_retry_after(dict(response.headers)) if retryable else None
            ),
        )


def create_client(settings: Settings) -> ApiClient:
    """Factory: return an HTTP client for the configured provider."""
    if settings.mode == "http":
        return HttpApiClient(settings)
    raise ValueError(f"Unsupported API mode: {settings.mode!r}. Expected 'http'.")
