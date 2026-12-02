from __future__ import annotations

from typing import Any

import httpx
import pytest

from linuxdo_mcp.transport import CurlCffiTransport, Headers, HttpxTransport, TransportError


def test_headers_fold_case_because_http2_lowercases_them() -> None:
    headers = Headers({"Content-Type": "application/json", "CF-Mitigated": "challenge"})
    assert headers["content-type"] == "application/json"
    assert headers["CONTENT-TYPE"] == "application/json"
    assert headers["cf-mitigated"] == "challenge"
    # Lookups fold case; iteration exposes the lowercased names only.
    assert set(headers) == {"content-type", "cf-mitigated"}


@pytest.mark.anyio
async def test_httpx_transport_returns_the_whole_response() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True}, headers={"x-test": "1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        response = await HttpxTransport(client).get("https://idcflare.com/latest.json", headers={})
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert response.headers["x-test"] == "1"


@pytest.mark.anyio
async def test_httpx_transport_streams_in_chunks() -> None:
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
            await HttpxTransport(client).get("https://idcflare.com/latest.json", headers={})
    assert excinfo.value.timeout is True
    assert excinfo.value.kind == "ConnectTimeout"
    assert isinstance(excinfo.value.__cause__, httpx.ConnectTimeout)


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

    async def get(self, url: str, **kwargs: Any) -> Any:
        self.calls.append({"url": url, **kwargs})
        raise self._error


@pytest.mark.anyio
async def test_curl_timeouts_are_recognised_by_libcurl_code() -> None:
    session = StubCurlSession(FakeCurlError(28))
    with pytest.raises(TransportError) as excinfo:
        await CurlCffiTransport(session).get("https://idcflare.com/latest.json", headers={})
    assert excinfo.value.timeout is True
    assert excinfo.value.kind == "FakeCurlError"


@pytest.mark.anyio
async def test_a_non_timeout_curl_failure_is_not_reported_as_one() -> None:
    session = StubCurlSession(FakeCurlError(7, "Failed to connect"))
    with pytest.raises(TransportError) as excinfo:
        await CurlCffiTransport(session).get("https://idcflare.com/latest.json", headers={})
    assert excinfo.value.timeout is False
    assert "Failed to connect" in str(excinfo.value)


@pytest.mark.anyio
async def test_the_curl_transport_states_its_impersonation_on_every_request() -> None:
    session = StubCurlSession(FakeCurlError(7))
    with pytest.raises(TransportError):
        await CurlCffiTransport(session, impersonate="safari").get(
            "https://idcflare.com/latest.json", headers={}
        )
    assert session.calls[0]["impersonate"] == "safari"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
