from __future__ import annotations

import json
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from linuxdo_mcp.errors import NotFoundError, UpstreamError
from linuxdo_mcp.http import Http
from linuxdo_mcp.transport import CurlCffiTransport, Headers, HttpxTransport, TransportError


def test_headers_fold_case_because_http2_lowercases_them() -> None:
    headers = Headers({"Content-Type": "application/json", "CF-Mitigated": "challenge"})
    assert headers["content-type"] == "application/json"
    assert headers["CONTENT-TYPE"] == "application/json"
    assert headers["cf-mitigated"] == "challenge"
    # Lookups fold case; iteration exposes the lowercased names only.
    assert set(headers) == {"content-type", "cf-mitigated"}


@pytest.mark.anyio
async def test_httpx_transport_streams_the_whole_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True}, headers={"x-test": "1"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client,
        HttpxTransport(client).stream("https://idcflare.com/latest.json", headers={}) as response,
    ):
        assert response.status_code == 200
        assert response.headers["x-test"] == "1"
        chunks = [chunk async for chunk in response.iter_bytes()]
    assert json.loads(b"".join(chunks)) == {"ok": True}


@pytest.mark.anyio
async def test_httpx_transport_streams_an_image_in_chunks() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"abcdef", headers={"content-type": "image/png"})

    async with (
        httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client,
        HttpxTransport(client).stream("https://idcflare.com/uploads/x.png", headers={}) as response,
    ):
        assert response.headers["content-type"] == "image/png"
        chunks = [chunk async for chunk in response.iter_bytes()]
    assert b"".join(chunks) == b"abcdef"


@pytest.mark.anyio
async def test_httpx_timeouts_become_a_typed_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("no route", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransportError) as excinfo:
            async with HttpxTransport(client).stream(
                "https://idcflare.com/latest.json", headers={}
            ):
                pass
    assert excinfo.value.timeout is True
    assert excinfo.value.kind == "ConnectTimeout"
    assert isinstance(excinfo.value.__cause__, httpx.ConnectTimeout)


@pytest.mark.anyio
async def test_a_corrupt_body_becomes_a_typed_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.DecodingError("invalid gzip header", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(TransportError) as excinfo:
            async with HttpxTransport(client).stream(
                "https://idcflare.com/latest.json", headers={}
            ):
                pass
    # DecodingError is a sibling of TransportError, not a subclass: catching only
    # TransportError would leak a raw httpx type past the typed-error boundary.
    assert excinfo.value.kind == "DecodingError"
    assert excinfo.value.timeout is False


class FakeCurlError(Exception):
    """The shape curl_cffi raises: a message plus a libcurl result code."""

    def __init__(self, code: int, message: str = "Failed to perform") -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class StubCurlSession:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls: list[dict[str, Any]] = []

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[Any]:
        self.calls.append({"method": method, "url": url, **kwargs})
        raise self._error
        yield  # pragma: no cover - the stub never yields a response


@pytest.mark.anyio
async def test_curl_timeouts_are_recognised_by_libcurl_code() -> None:
    session = StubCurlSession(FakeCurlError(28))
    with pytest.raises(TransportError) as excinfo:
        async with CurlCffiTransport(session).stream(
            "https://idcflare.com/latest.json", headers={}
        ):
            pass
    assert excinfo.value.timeout is True
    assert excinfo.value.kind == "FakeCurlError"


@pytest.mark.anyio
async def test_a_non_timeout_curl_failure_is_not_reported_as_one() -> None:
    session = StubCurlSession(FakeCurlError(7, "Failed to connect"))
    with pytest.raises(TransportError) as excinfo:
        async with CurlCffiTransport(session).stream(
            "https://idcflare.com/latest.json", headers={}
        ):
            pass
    assert excinfo.value.timeout is False
    assert "Failed to connect" in str(excinfo.value)


@pytest.mark.anyio
async def test_the_curl_transport_states_its_impersonation_on_every_request() -> None:
    session = StubCurlSession(FakeCurlError(7))
    with pytest.raises(TransportError):
        async with CurlCffiTransport(session, impersonate="safari").stream(
            "https://idcflare.com/latest.json", headers={}
        ):
            pass
    assert session.calls[0]["impersonate"] == "safari"


@pytest.mark.anyio
async def test_the_curl_transport_does_not_follow_redirects() -> None:
    # curl_cffi follows redirects by default. Following one would take a
    # post-supplied media URL off the allowlist and make the two transports
    # disagree about what a 301 means.
    session = StubCurlSession(FakeCurlError(7))
    with pytest.raises(TransportError):
        async with CurlCffiTransport(session).stream(
            "https://idcflare.com/latest.json", headers={}
        ):
            pass
    assert session.calls[0]["allow_redirects"] is False


class FixedCurlResponse:
    """A streamed response the consumer validates; the body is never iterated."""

    def __init__(self, status_code: int) -> None:
        self.status_code = status_code
        self.headers = Headers({"content-type": "image/png"})

    def aiter_content(self) -> AsyncIterator[bytes]:
        async def empty() -> AsyncIterator[bytes]:
            yield b""

        return empty()


class FixedCurlSession:
    def __init__(self, response: Any) -> None:
        self._response = response
        self.calls = 0

    @asynccontextmanager
    async def stream(self, method: str, url: str, **kwargs: Any) -> AsyncIterator[Any]:
        self.calls += 1
        yield self._response


class FloodCurlResponse:
    """A response with no content-length that never stops sending."""

    status_code = 200
    headers = Headers({})

    def aiter_content(self) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(9):
                yield b"x" * (1024 * 1024)

        return chunks()


@pytest.mark.anyio
async def test_the_curl_transport_does_not_relabel_the_callers_own_error() -> None:
    # A 404 image or a byte-cap failure is raised inside the stream block. The
    # broad curl handler must not turn that definitive answer into a retryable
    # connection failure.
    session = FixedCurlSession(FixedCurlResponse(404))
    with pytest.raises(NotFoundError):
        async with CurlCffiTransport(session).stream("https://cdn3.ldstatic.com/x.png", headers={}):
            raise NotFoundError("the media host no longer has /x")


@pytest.mark.anyio
async def test_a_missing_curl_image_is_reported_once_not_retried() -> None:
    session = FixedCurlSession(FixedCurlResponse(404))
    http = Http(CurlCffiTransport(session))
    with pytest.raises(NotFoundError):
        await http.get_image("https://cdn3.ldstatic.com/x.png", max_bytes=1024)
    assert session.calls == 1


@pytest.mark.anyio
async def test_an_oversized_curl_body_is_one_attempt_not_three() -> None:
    session = FixedCurlSession(FloodCurlResponse())
    http = Http(CurlCffiTransport(session))
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert "more than" in str(excinfo.value)
    assert session.calls == 1


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
