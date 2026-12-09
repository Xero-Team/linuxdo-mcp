from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any

import httpx
import pytest

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from linuxdo_mcp import sites
from linuxdo_mcp.errors import (
    AuthRequiredError,
    ChallengeError,
    NotFoundError,
    OutboundUrlError,
    RateLimitedError,
    UpstreamError,
)
from linuxdo_mcp.http import Http, _with_params, is_challenge
from linuxdo_mcp.session import Session
from linuxdo_mcp.transport import Headers

CHALLENGE_HTML = b"<html><head><title>Just a moment...</title></head><body>cf_chl_opt</body></html>"
CHINESE_CHALLENGE_HTML = (
    "<html><head><title>请稍候…</title></head><body>linux.do | Cloudflare</body></html>".encode()
)


class FakeSession(Session):
    """A Session with fixed credentials, so no browser ever runs in tests."""

    def __init__(self, cookie: str | None = "cf_clearance=abc", agent: str = "agent/1") -> None:
        self._cookie = cookie
        self._user_agent = agent
        self._acquired_at = "2026-12-01T00:00:00+00:00"
        self._acquired_ts = 0.0
        self._last_challenge: str | None = None
        self._generation = 0
        self.refreshes = 0
        self.state_file = None  # type: ignore[assignment]
        self.profile_dir = None  # type: ignore[assignment]

    async def refresh(self) -> str:
        self.refreshes += 1
        self._generation += 1
        self._cookie = f"cf_clearance=refreshed{self.refreshes}"
        return self._cookie

    def record_challenge(self) -> None:
        self._last_challenge = "2026-12-01T00:00:01+00:00"


def make_http(handler: Any, session: Session | None = None) -> Http:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return Http(client, session or FakeSession())


def make_idcflare(handler: Any) -> Http:
    """An idcflare client: no clearance, so no session is involved at all."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False)
    return Http(client, site=sites.IDCFLARE)


def windowed(*responses: Any) -> tuple[Any, list[httpx.Request]]:
    """Serve the given responses in order, repeating the last one."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        index = min(len(seen) - 1, len(responses) - 1)
        return responses[index]

    return handler, seen


class FloodStream:
    """A response that declares no length and never stops sending."""

    status_code = 200
    headers = Headers({})

    def iter_bytes(self) -> AsyncIterator[bytes]:
        async def chunks() -> AsyncIterator[bytes]:
            for _ in range(9):
                yield b"x" * (1024 * 1024)

        return chunks()


class FloodTransport:
    """The smallest transport that satisfies the streaming interface."""

    def __init__(self) -> None:
        self.calls = 0

    @asynccontextmanager
    async def stream(self, url: str, *, headers: Any) -> AsyncIterator[FloodStream]:
        self.calls += 1
        yield FloodStream()


def test_challenge_detected_from_header() -> None:
    response = httpx.Response(
        200, headers={"cf-mitigated": "challenge"}, content=b"{}", request=httpx.Request("GET", "/")
    )
    assert is_challenge(response)


def test_challenge_detected_from_body() -> None:
    response = httpx.Response(
        403,
        headers={"content-type": "text/html; charset=UTF-8"},
        content=CHALLENGE_HTML,
        request=httpx.Request("GET", "/"),
    )
    assert is_challenge(response)


def test_plain_403_is_not_a_challenge() -> None:
    response = httpx.Response(
        403,
        headers={"content-type": "application/json"},
        content=b"{}",
        request=httpx.Request("GET", "/"),
    )
    assert not is_challenge(response)


@pytest.mark.anyio
async def test_refreshes_once_then_succeeds() -> None:
    handler, seen = windowed(
        httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE_HTML),
        httpx.Response(200, json={"topic_list": {"topics": []}}),
    )
    session = FakeSession()
    http = make_http(handler, session)
    payload = await http.get_json("/latest.json")
    assert payload == {"topic_list": {"topics": []}}
    assert session.refreshes == 1
    assert len(seen) == 2
    # The retry carries the refreshed cookie, not the stale one.
    assert seen[1].headers["cookie"] == "cf_clearance=refreshed1"


@pytest.mark.anyio
async def test_second_challenge_raises_after_refresh() -> None:
    handler, _ = windowed(
        httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE_HTML)
    )
    session = FakeSession()
    http = make_http(handler, session)
    with pytest.raises(ChallengeError):
        await http.get_json("/latest.json")
    assert session.refreshes == 1


class SlowRefreshSession(FakeSession):
    """Yields inside refresh so a second caller reaches the lock while it is held."""

    async def refresh(self) -> str:
        await asyncio.sleep(0.01)
        return await super().refresh()


@pytest.mark.anyio
async def test_requests_challenged_together_share_one_browser_run() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("cookie") == "cf_clearance=abc":
            return httpx.Response(
                403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE_HTML
            )
        return httpx.Response(200, json={"ok": True})

    session = SlowRefreshSession()
    http = make_http(handler, session)
    results = await asyncio.gather(http.get_json("/latest.json"), http.get_json("/latest.json"))
    # Both were challenged with the stale cookie; only the first pays for a browser
    # run, because the other sees the clearance already replaced.
    assert results == [{"ok": True}, {"ok": True}]
    assert session.refreshes == 1


@pytest.mark.anyio
async def test_a_redirect_is_reported_instead_of_followed() -> None:
    handler, seen = windowed(
        httpx.Response(301, headers={"location": "https://example.com/moved"}, json={})
    )
    http = make_http(handler)
    # Following the hop would leave the site's allowlist; both transports refuse it.
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/c/announcement/49.json")
    assert len(seen) == 1
    assert "https://example.com/moved" in str(excinfo.value)
    assert "does not follow redirects" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_persistently_failing_image_reports_the_attempts() -> None:
    handler, seen = windowed(httpx.Response(503, json={}))
    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_image("https://cdn3.ldstatic.com/original/x.png", max_bytes=1024)
    assert len(seen) == 3
    assert "HTTP 503" in str(excinfo.value)
    assert "after 3 attempts" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_redirected_image_is_not_followed_off_the_media_host() -> None:
    handler, seen = windowed(
        httpx.Response(302, headers={"location": "https://evil.example/x.png"})
    )
    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_image("https://cdn3.ldstatic.com/original/x.png", max_bytes=1024)
    assert len(seen) == 1
    assert "https://evil.example/x.png" in str(excinfo.value)
    assert "not followed" in str(excinfo.value)


@pytest.mark.anyio
async def test_not_found_carries_the_path() -> None:
    handler, _ = windowed(httpx.Response(404, json={"errors": []}))
    http = make_http(handler)
    with pytest.raises(NotFoundError) as excinfo:
        await http.get_json("/t/99999999.json")
    assert "/t/99999999.json" in str(excinfo.value)
    assert "deleted, private, or never existed" in str(excinfo.value)


@pytest.mark.anyio
async def test_rate_limit_reports_wait() -> None:
    handler, seen = windowed(httpx.Response(429, headers={"retry-after": "37"}, json={}))
    http = make_http(handler)
    with pytest.raises(RateLimitedError) as excinfo:
        await http.get_json("/latest.json")
    assert excinfo.value.retry_after == 37
    assert "retry in 37s" in str(excinfo.value)
    # A cooldown longer than a tool call should sit through is reported, not slept.
    assert len(seen) == 1


@pytest.mark.anyio
async def test_a_short_rate_limit_is_waited_out_once() -> None:
    handler, seen = windowed(
        httpx.Response(429, headers={"retry-after": "0.01"}, json={"error_type": "rate_limit"}),
        httpx.Response(200, json={"ok": True}),
    )
    http = make_http(handler)
    # The forum named a wait this call can afford, so it retries instead of
    # failing a tool call the caller could only re-run blindly.
    assert await http.get_json("/latest.json") == {"ok": True}
    assert len(seen) == 2


@pytest.mark.anyio
async def test_a_rate_limit_that_repeats_is_reported_after_one_wait() -> None:
    handler, seen = windowed(httpx.Response(429, headers={"retry-after": "0.01"}, json={}))
    http = make_http(handler)
    with pytest.raises(RateLimitedError):
        await http.get_json("/latest.json")
    # One wait, one retry: sleeping twice over the same cooldown is how a caller
    # earns a longer one.
    assert len(seen) == 2


@pytest.mark.anyio
async def test_a_rate_limit_without_a_wait_is_reported() -> None:
    handler, seen = windowed(httpx.Response(429, json={"errors": ["slow down"]}))
    http = make_http(handler)
    with pytest.raises(RateLimitedError):
        await http.get_json("/latest.json")
    # No Retry-After means the forum did not say how long; guessing is worse than
    # telling the caller to retry in the default window.
    assert len(seen) == 1


@pytest.mark.anyio
async def test_a_challenge_under_429_refreshes_instead_of_waiting() -> None:
    handler, seen = windowed(
        httpx.Response(
            429,
            headers={"cf-mitigated": "challenge", "retry-after": "0"},
            content=CHALLENGE_HTML,
        ),
        httpx.Response(200, json={"ok": True}),
    )
    session = FakeSession()
    http = make_http(handler, session)
    assert await http.get_json("/latest.json") == {"ok": True}
    # The edge serves its interstitial under 429 too; slowing down would leave the
    # stale clearance in place, so this has to reach the refresher.
    assert session.refreshes == 1
    assert len(seen) == 2


def test_a_challenge_under_429_is_recognised_from_the_body() -> None:
    response = httpx.Response(
        429,
        headers={"content-type": "text/html; charset=UTF-8"},
        content=CHALLENGE_HTML,
        request=httpx.Request("GET", "/"),
    )
    assert is_challenge(response)


def test_the_chinese_interstitial_is_recognised() -> None:
    response = httpx.Response(
        403,
        headers={"content-type": "text/html; charset=UTF-8"},
        content=CHINESE_CHALLENGE_HTML,
        request=httpx.Request("GET", "/"),
    )

    assert is_challenge(response)


def test_a_chinese_sentence_without_the_edge_is_not_a_challenge() -> None:
    # Both halves are needed: either word alone shows up in ordinary forum pages.
    response = httpx.Response(
        403,
        headers={"content-type": "text/html; charset=UTF-8"},
        content="<html><title>请稍候</title><body>稍后再看</body></html>".encode(),
        request=httpx.Request("GET", "/"),
    )
    assert not is_challenge(response)


def test_a_plain_429_json_body_is_not_a_challenge() -> None:
    response = httpx.Response(
        429,
        headers={"content-type": "application/json"},
        content=b'{"errors":["too many requests"]}',
        request=httpx.Request("GET", "/"),
    )
    assert not is_challenge(response)


@pytest.mark.anyio
async def test_server_errors_are_retried_then_reported() -> None:
    handler, seen = windowed(httpx.Response(503, json={}))
    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert len(seen) == 3
    assert "HTTP 503" in str(excinfo.value)
    assert "after 3 attempts" in str(excinfo.value)


@pytest.mark.anyio
async def test_timeouts_are_retried_then_reported() -> None:
    attempts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(1)
        raise httpx.ConnectTimeout("no route", request=request)

    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert len(attempts) == 3
    assert "did not answer" in str(excinfo.value)
    assert "ConnectTimeout" in str(excinfo.value)


@pytest.mark.anyio
async def test_dropped_connection_never_leaks_a_raw_httpx_exception() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    http = make_http(handler)
    # The layer promises typed errors only; an httpx exception must not escape.
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert "could not reach linux.do" in str(excinfo.value)
    assert "ConnectError" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, httpx.TransportError)


@pytest.mark.anyio
async def test_401_without_challenge_asks_for_a_login() -> None:
    handler, _ = windowed(
        httpx.Response(401, headers={"content-type": "application/json"}, json={})
    )
    http = make_http(handler)
    with pytest.raises(AuthRequiredError):
        await http.get_json("/notifications.json")


@pytest.mark.anyio
async def test_cache_serves_the_second_call() -> None:
    handler, seen = windowed(httpx.Response(200, json={"ok": True}))
    http = make_http(handler)
    await http.get_json("/categories.json", ttl=60)
    await http.get_json("/categories.json", ttl=60)
    assert len(seen) == 1


@pytest.mark.anyio
async def test_no_cache_when_ttl_is_zero() -> None:
    handler, seen = windowed(httpx.Response(200, json={"ok": True}))
    http = make_http(handler)
    await http.get_json("/t/1.json", ttl=0)
    await http.get_json("/t/1.json", ttl=0)
    assert len(seen) == 2


@pytest.mark.anyio
async def test_foreign_host_is_refused_before_any_request() -> None:
    handler, seen = windowed(httpx.Response(200, json={}))
    http = make_http(handler)
    with pytest.raises(OutboundUrlError):
        await http.get_json("https://example.com/latest.json")
    assert seen == []


@pytest.mark.anyio
async def test_params_that_encode_to_nothing_leave_no_trailing_mark() -> None:
    # An empty list is the one shape doseq drops entirely; sending a bare "?"
    # would be a URL no caller meant to build.
    assert _with_params("https://linux.do/t/1.json", {"post_ids[]": []}) == (
        "https://linux.do/t/1.json"
    )
    assert _with_params("https://linux.do/t/1.json", {"page": 0}) == (
        "https://linux.do/t/1.json?page=0"
    )


@pytest.mark.anyio
async def test_a_plain_http_url_is_refused_before_any_request() -> None:
    handler, seen = windowed(httpx.Response(200, json={}))
    http = make_http(handler)
    # Downgrading the scheme would send the clearance cookie in cleartext.
    with pytest.raises(OutboundUrlError) as excinfo:
        await http.get_json("http://linux.do/latest.json")
    assert seen == []
    assert "only https://linux.do" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_non_default_port_is_refused_before_any_request() -> None:
    handler, seen = windowed(httpx.Response(200, json={}))
    http = make_http(handler)
    # A port is part of the origin: :8443 is not the host the allowlist pins.
    with pytest.raises(OutboundUrlError):
        await http.get_json("https://linux.do:8443/latest.json")
    assert seen == []


@pytest.mark.anyio
async def test_oversized_body_is_rejected() -> None:
    handler, _ = windowed(
        httpx.Response(200, headers={"content-length": str(9 * 1024 * 1024)}, json={})
    )
    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/site.json")
    assert "limit is" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_chunked_body_is_cut_at_the_cap_not_buffered_whole() -> None:
    transport = FloodTransport()
    http = Http(transport)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert "more than" in str(excinfo.value)
    # One attempt: an oversized body is not a transient failure worth retrying.
    assert transport.calls == 1


@pytest.mark.anyio
async def test_non_json_body_is_reported() -> None:
    handler, _ = windowed(
        httpx.Response(200, headers={"content-type": "text/plain"}, content=b"nope")
    )
    http = make_http(handler)
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_json("/latest.json")
    assert "non-JSON" in str(excinfo.value)


@pytest.mark.anyio
async def test_errors_name_the_site_that_was_actually_read() -> None:
    handler, _ = windowed(httpx.Response(404, json={}))
    with pytest.raises(NotFoundError) as excinfo:
        await make_idcflare(handler).get_json("/t/1.json")
    assert "idcflare.com" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_challenge_without_a_browser_points_at_the_transport() -> None:
    handler, _ = windowed(
        httpx.Response(403, headers={"cf-mitigated": "challenge"}, content=CHALLENGE_HTML)
    )
    with pytest.raises(ChallengeError) as excinfo:
        await make_idcflare(handler).get_json("/latest.json")
    # No clearance exists here, so the advice is about the TLS fingerprint, not doctor.
    assert "TLS fingerprint" in str(excinfo.value)
    assert "doctor" not in str(excinfo.value)


@pytest.mark.anyio
async def test_an_idcflare_image_is_read_from_its_own_host() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "image/png"}, content=b"png")

    data, mime = await make_idcflare(handler).get_image(
        "https://idcflare.com/uploads/x.png", max_bytes=1024
    )
    assert (data, mime) == (b"png", "image/png")


@pytest.mark.anyio
async def test_idcflare_refuses_a_linux_do_media_host() -> None:
    handler, seen = windowed(httpx.Response(200, content=b""))
    with pytest.raises(OutboundUrlError):
        await make_idcflare(handler).get_image(
            "https://cdn3.ldstatic.com/original/x.png", max_bytes=1024
        )
    assert seen == []


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
