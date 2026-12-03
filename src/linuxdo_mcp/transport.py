"""The HTTP clients this server can use, behind one narrow interface.

Two exist because a forum's edge can judge the TLS fingerprint before it looks
at the request: idcflare serves ``httpx`` a Cloudflare challenge and hands the
same request to ``curl`` a 200 (verified 2026-12-02). ``curl_cffi`` reproduces a
browser's fingerprint, ``httpx`` is what linux.do's clearance already works
with. Everything above this module sees :class:`Response` and
:class:`StreamingResponse` only, so no caller has to know which one ran.

Both implementations translate their library's transport failures into
:class:`TransportError`, which keeps :mod:`linuxdo_mcp.http` free of either
library's exception types.
"""

from __future__ import annotations

import json
from abc import abstractmethod
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx

from linuxdo_mcp.errors import UpstreamError

# curl's CURLE_OPERATION_TIMEDOUT. curl_cffi reports every failure as a
# CurlError subclass, so the code is what distinguishes a timeout from a refusal.
_CURL_TIMEOUT: int = 28


class Headers(Mapping[str, str]):
    """A case-insensitive header view.

    HTTP/2 lowercases header names but nothing guarantees it, and both clients
    disagree about what they hand back, so lookups fold case here instead of at
    every call site.
    """

    __slots__ = ("_values",)

    def __init__(self, raw: Mapping[str, str] | Iterable[tuple[str, str]]) -> None:
        items = raw.items() if isinstance(raw, Mapping) else raw
        self._values = {str(key).lower(): str(value) for key, value in items}

    def __getitem__(self, key: str) -> str:
        return self._values[key.lower()]

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


@dataclass(frozen=True)
class Response:
    """A complete HTTP response, small enough to hand around freely."""

    status_code: int
    headers: Headers
    content: bytes

    def json(self) -> Any:
        """Decode the body as JSON, raising ``ValueError`` when it is not."""
        return json.loads(self.content)


@runtime_checkable
class StreamingResponse(Protocol):
    """The part of a streamed response the image reader needs."""

    status_code: int
    headers: Headers

    @abstractmethod
    def iter_bytes(self) -> AsyncIterator[bytes]:
        """Yield the body in chunks, in arrival order."""


@dataclass
class TransportError(Exception):
    """A request that never produced a response: refused, dropped, or timed out."""

    kind: str
    detail: str
    timeout: bool = False

    def __str__(self) -> str:
        return f"{self.kind}: {self.detail}" if self.detail else self.kind


@runtime_checkable
class Transport(Protocol):
    """One HTTP client, reduced to what this server does with it.

    There is one read path, not two: every response is streamed so the caller can
    stop at its own byte cap instead of buffering whatever upstream sends.
    """

    @abstractmethod
    def stream(
        self, url: str, *, headers: Mapping[str, str]
    ) -> AbstractAsyncContextManager[StreamingResponse]:
        """Fetch one URL without buffering it, for a byte-capped read."""


# What :func:`as_transport` accepts: a transport, or an httpx client so tests can
# keep driving `httpx.MockTransport` without wrapping it themselves.
TransportLike = Transport | httpx.AsyncClient


class HttpxTransport:
    """``httpx``, which is what linux.do's clearance cookie works against."""

    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    @asynccontextmanager
    async def stream(self, url: str, *, headers: Mapping[str, str]) -> AsyncIterator[_HttpxStream]:
        try:
            async with self._client.stream("GET", url, headers=dict(headers)) as response:
                yield _HttpxStream(response)
        except httpx.RequestError as exc:
            # RequestError, not TransportError: a corrupt gzip body raises
            # DecodingError, which is a sibling of TransportError, and a stray
            # redirect loop raises TooManyRedirects. Both must leave this layer
            # as the typed failure http.py knows how to report.
            raise _httpx_failure(exc) from exc


class _HttpxStream:
    __slots__ = ("_response",)

    def __init__(self, response: httpx.Response) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> Headers:
        return Headers(self._response.headers)

    def iter_bytes(self) -> AsyncIterator[bytes]:
        return self._response.aiter_bytes()


class CurlCffiTransport:
    """``curl_cffi``, for a site that inspects the TLS fingerprint.

    The impersonation target is passed on every request rather than fixed on the
    session, so one session can be reused if a second fingerprint is ever needed.
    """

    def __init__(
        self,
        session: Any,
        *,
        impersonate: str = "chrome",
        timeout: float = 30.0,
    ) -> None:
        self._session = session
        self._impersonate = impersonate
        self._timeout = timeout

    @asynccontextmanager
    async def stream(self, url: str, *, headers: Mapping[str, str]) -> AsyncIterator[_CurlStream]:
        try:
            async with self._session.stream(
                "GET",
                url,
                headers=dict(headers),
                timeout=self._timeout,
                impersonate=self._impersonate,
                # curl_cffi follows redirects by default, which would let a
                # post-supplied media URL hop off the allowlist and would make
                # this transport behave differently from the httpx one.
                allow_redirects=False,
            ) as response:
                yield _CurlStream(response)
        except UpstreamError:
            # Raised by the consumer inside the block (a 404 image, a byte cap),
            # not by curl. Translating it would turn a definitive answer into a
            # retryable connection failure.
            raise
        except Exception as exc:
            raise _curl_failure(exc) from exc


class _CurlStream:
    __slots__ = ("_response",)

    def __init__(self, response: Any) -> None:
        self._response = response

    @property
    def status_code(self) -> int:
        return self._response.status_code

    @property
    def headers(self) -> Headers:
        return Headers(self._response.headers)

    def iter_bytes(self) -> AsyncIterator[bytes]:
        return self._response.aiter_content()


def open_curl_cffi() -> AbstractAsyncContextManager[Any]:
    """Create a ``curl_cffi`` session, naming the missing piece when it is absent.

    The import stays here so a linux.do-only install never loads the C extension.
    """
    try:
        from curl_cffi.requests import AsyncSession
    except ImportError as exc:
        raise TransportError(
            kind="CurlCffiUnavailable",
            detail=(
                "this site needs curl_cffi to reproduce a browser TLS fingerprint; "
                "install it with 'uv sync' or 'pip install curl_cffi'"
            ),
        ) from exc
    return AsyncSession()


def as_transport(client: Transport | httpx.AsyncClient) -> Transport:
    """Accept either a transport or an ``httpx`` client, which tests provide."""
    if isinstance(client, httpx.AsyncClient):
        return HttpxTransport(client)
    return client


def _httpx_failure(exc: httpx.RequestError) -> TransportError:
    return TransportError(
        kind=type(exc).__name__,
        detail=str(exc).strip(),
        timeout=isinstance(exc, httpx.TimeoutException),
    )


def _curl_failure(exc: Exception) -> TransportError:
    """Describe a curl failure without letting a library type reach the caller."""
    code = getattr(exc, "code", None)
    detail = getattr(exc, "message", None) or str(exc)
    return TransportError(
        kind=type(exc).__name__,
        detail=str(detail).strip(),
        timeout=code == _CURL_TIMEOUT,
    )
