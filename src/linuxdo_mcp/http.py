"""The only place that performs HTTP against the forum for this server."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final
from urllib.parse import urlencode, urlparse

from linuxdo_mcp import sites
from linuxdo_mcp.errors import (
    AuthRequiredError,
    ChallengeError,
    ImageTooLargeError,
    NotFoundError,
    OutboundUrlError,
    RateLimitedError,
    UpstreamError,
)
from linuxdo_mcp.transport import (
    Response,
    StreamingResponse,
    TransportError,
    TransportLike,
    as_transport,
)

if TYPE_CHECKING:
    from linuxdo_mcp.session import Session
    from linuxdo_mcp.sites import Site

logger = logging.getLogger(__name__)

RETRY_ATTEMPTS: Final = 3
RETRY_BACKOFF: Final = 0.5
RETRY_STATUSES: Final = frozenset({502, 503, 504})
MAX_BODY_BYTES: Final = 8 * 1024 * 1024
# Hard ceiling on one image read. The tool advertises a smaller default; this is
# the last line of defence, so a caller cannot make the process buffer more.
MAX_IMAGE_BYTES: Final = 8 * 1024 * 1024
CACHE_TTL: Final = 60.0
CACHE_SIZE: Final = 64
DEFAULT_HEADERS: Final = {
    "Accept": "application/json",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_CHALLENGE_MARKERS: Final = (b"Just a moment...", b"cf_chl_opt", b"cf-challenge")


@dataclass
class _CacheEntry:
    expires: float
    value: Any


def _default_port(parsed: Any) -> bool:
    """Whether a parsed URL points at 443, the only port the allowlists cover.

    ``parsed.port`` raises on a malformed or out-of-range port in untrusted input,
    which is a refusal rather than an error worth surfacing.
    """
    try:
        return parsed.port in (None, 443)
    except ValueError:
        return False


def is_challenge(response: Any) -> bool:
    """Whether the edge answered instead of Discourse.

    Two independent signals: the documented ``cf-mitigated`` header, and the HTML
    interstitial body that shows up when a challenge is served without the header.
    """
    if response.headers.get("cf-mitigated"):
        return True
    if response.status_code not in {401, 403}:
        return False
    if not response.headers.get("content-type", "").startswith("text/html"):
        return False
    body = response.content[:4096]
    return any(marker in body for marker in _CHALLENGE_MARKERS)


class Http:
    """Retry, cache, size caps, allowlist, and the challenge-refresh handshake."""

    def __init__(
        self,
        transport: TransportLike,
        session: Session | None = None,
        *,
        site: Site | None = None,
        cache_ttl: float = CACHE_TTL,
        cache_size: int = CACHE_SIZE,
    ) -> None:
        self.transport = as_transport(transport)
        self.session = session
        self.site = site or sites.DEFAULT
        self._cache_ttl = cache_ttl
        self._cache_size = cache_size
        self._cache: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._refresh_lock = asyncio.Lock()

    async def get_json(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        ttl: float | None = None,
    ) -> Any:
        """Fetch a forum JSON document, refreshing the clearance at most once."""
        url = self._url(path)
        cache_ttl = self._cache_ttl if ttl is None else ttl
        key = _cache_key(url, params)
        if cache_ttl > 0 and (cached := self._cache_take(key)) is not None:
            return cached

        response = await self._send(url, params)
        if is_challenge(response):
            if not self._can_refresh():
                raise self._challenge_error()
            self.session.record_challenge()
            response = await self._refresh_and_retry(url, params)

        body = self._decode(response, path)
        if cache_ttl > 0:
            self._cache_put(key, body, cache_ttl)
        return body

    async def get_image(self, url: str, *, max_bytes: int) -> tuple[bytes, str]:
        """Read one post image from the media hosts, bounded by ``max_bytes``.

        Unlike :meth:`get_json` this never sends the clearance cookie: the media
        hosts serve these files publicly, and the cookie belongs to the forum
        host alone. The body is streamed so a huge file fails on the cap instead
        of being buffered whole first.
        """
        target = self._media_url(url)
        headers = _image_headers()
        limit = min(max_bytes, MAX_IMAGE_BYTES)
        path = urlparse(target).path
        last_status: int | None = None
        last_error: TransportError | None = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                async with self.transport.stream(target, headers=headers) as response:
                    if response.status_code in RETRY_STATUSES:
                        last_status = response.status_code
                        if attempt == RETRY_ATTEMPTS - 1:
                            break
                    else:
                        return await _read_image(response, path, limit, self.site.name)
            except TransportError as exc:
                last_error = exc
                if attempt == RETRY_ATTEMPTS - 1:
                    break
            await asyncio.sleep(RETRY_BACKOFF * (2**attempt))
        if last_error is not None:
            raise UpstreamError(self._transport_message(last_error, path)) from _underlying(
                last_error
            )
        raise UpstreamError(
            f"the {self.site.name} media hosts returned HTTP {last_status} for {path} after "
            f"{RETRY_ATTEMPTS} attempts."
        )

    def _can_refresh(self) -> bool:
        """Whether a challenged request has a browser fallback to pay for."""
        return self.site.requires_clearance and self.session is not None

    async def _refresh_and_retry(self, url: str, params: dict[str, Any] | None) -> Response:
        seen = self.session.generation
        async with self._refresh_lock:
            # Requests challenged together queue here. The first one's browser run
            # already replaced the cookie, so the rest must not launch another: the
            # edge treats repeated challenge solving as abuse.
            if self.session.generation == seen:
                await self.session.refresh()
        response = await self._send(url, params)
        if is_challenge(response):
            self.session.record_challenge()
            raise self._challenge_error()
        return response

    async def _send(self, url: str, params: dict[str, Any] | None) -> Response:
        target = _with_params(url, params)
        headers = self._headers()
        path = urlparse(target).path
        last_status: int | None = None
        last_error: TransportError | None = None
        for attempt in range(RETRY_ATTEMPTS):
            try:
                async with self.transport.stream(target, headers=headers) as response:
                    if response.status_code in RETRY_STATUSES:
                        last_status = response.status_code
                        if attempt == RETRY_ATTEMPTS - 1:
                            break
                    else:
                        return await _read_body(response, path, self.site.name)
            except TransportError as exc:
                # A timeout, a dropped connection, or a stream cut mid-body is as
                # retryable as a 5xx, and it must never escape this layer as a raw
                # client exception: callers only handle the typed errors from
                # linuxdo_mcp.errors.
                last_error = exc
                if attempt == RETRY_ATTEMPTS - 1:
                    break
            await asyncio.sleep(RETRY_BACKOFF * (2**attempt))
        if last_error is not None:
            raise UpstreamError(self._transport_message(last_error, path)) from _underlying(
                last_error
            )
        raise UpstreamError(
            f"{self.site.name} returned HTTP {last_status} for {path} after "
            f"{RETRY_ATTEMPTS} attempts."
        )

    def _headers(self) -> dict[str, str]:
        headers = dict(DEFAULT_HEADERS)
        if not self._can_refresh():
            return headers
        cookie = self.session.cookie
        if cookie:
            headers["Cookie"] = cookie
        user_agent = self.session.user_agent
        if user_agent:
            headers["User-Agent"] = user_agent
        return headers

    def _url(self, path: str) -> str:
        url = path if path.startswith("http") else f"{self.site.base_url}{path}"
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if parsed.scheme != "https" or host != self.site.host or not _default_port(parsed):
            raise OutboundUrlError(
                f"Refusing to request {parsed.scheme or 'unknown'}://{host or url}: only "
                f"https://{self.site.host} on port 443 is allowed."
            )
        return url

    def _decode(self, response: Response, path: str) -> Any:
        status = response.status_code
        if status in {404, 410}:
            raise NotFoundError(
                f"{self.site.name} returned HTTP {status} for {path}: "
                "deleted, private, or never existed."
            )
        if 300 <= status < 400:
            raise UpstreamError(
                f"{self.site.name} redirected {path} to "
                f"{response.headers.get('location') or 'another location'} (HTTP {status}); "
                "this server does not follow redirects."
            )
        if status in {401, 403}:
            raise AuthRequiredError(
                f"{self.site.name} returned HTTP {status} for {path}: {self._auth_reason()}"
            )
        if status == 429:
            raise RateLimitedError(retry_after=_retry_after(response), site=self.site.name)
        if status >= 400:
            raise UpstreamError(f"{self.site.name} returned HTTP {status} for {path}.")
        try:
            return response.json()
        except ValueError as exc:
            raise UpstreamError(
                f"{self.site.name} returned a non-JSON body for {path} "
                f"({response.headers.get('content-type', 'unknown type')})."
            ) from exc

    def _auth_reason(self) -> str:
        """Say what a 401/403 means on this site, since only one of them is a login."""
        if self._can_refresh():
            return (
                "this route needs a login. The server reads anonymously; run "
                "'linuxdo-mcp doctor' to inspect the session."
            )
        return (
            "this route needs a login or is restricted to members, and this server "
            f"reads {self.site.name} anonymously with no account."
        )

    def _challenge_error(self) -> ChallengeError:
        if self._can_refresh():
            return ChallengeError(
                f"{self.site.name} blocked this request with a Cloudflare challenge that the "
                "browser fallback could not clear. Run 'linuxdo-mcp doctor --refresh' on a "
                "desktop session to solve it once."
            )
        return ChallengeError(
            f"{self.site.name} answered with a Cloudflare challenge even though this site needs "
            "no credentials, which means the edge judged the TLS fingerprint. The transport is "
            f"impersonating {self.site.impersonate!r}; a newer curl_cffi, or a different "
            "impersonation target, is what fixes this."
        )

    def _media_url(self, url: str) -> str:
        """Check an image URL before any request is built.

        Post images are untrusted content from the forum, so the host is pinned to
        the site's media allowlist over https: following whatever URL a post embeds
        would be a server-side request forgery primitive.
        """
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if (
            parsed.scheme != "https"
            or not _default_port(parsed)
            or not sites.media_host_allowed(self.site, host)
        ):
            allowed = ", ".join(self.site.media_hosts)
            raise OutboundUrlError(
                f"Refusing to fetch {host or url}: post images are served from "
                f"{allowed} hosts over https on port 443 only."
            )
        return url

    def _transport_message(self, error: TransportError, path: str) -> str:
        """Name the failure in the caller's terms, without leaking connection details."""
        if error.timeout:
            return (
                f"{self.site.name} did not answer {path} within the timeout after "
                f"{RETRY_ATTEMPTS} attempts ({error.kind})."
            )
        return (
            f"could not reach {self.site.name} for {path} after {RETRY_ATTEMPTS} attempts "
            f"({error.kind})."
        )

    def _cache_take(self, key: str) -> Any | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        if entry.expires <= time.monotonic():
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return entry.value

    def _cache_put(self, key: str, value: Any, ttl: float) -> None:
        self._cache[key] = _CacheEntry(expires=time.monotonic() + ttl, value=value)
        self._cache.move_to_end(key)
        while len(self._cache) > self._cache_size:
            self._cache.popitem(last=False)


def _underlying(error: TransportError) -> BaseException:
    """The library exception behind a :class:`TransportError`.

    Chaining to it keeps the original cause visible to whoever reports the
    failure, while the message stays in the forum's own terms.
    """
    return error.__cause__ or error


def _with_params(url: str, params: dict[str, Any] | None) -> str:
    """Append ``params`` to ``url`` here, so both transports encode them the same way."""
    query = urlencode(params, doseq=True) if params else ""
    if not query:
        # An empty list value encodes to nothing; a bare trailing '?' is not a URL
        # any caller meant to send.
        return url
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{query}"


def _cache_key(url: str, params: dict[str, Any] | None) -> str:
    return f"{url}?{urlencode(sorted(params.items()), doseq=True)}" if params else url


def _retry_after(response: Response) -> float:
    raw = response.headers.get("retry-after")
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            pass
    return 20.0


async def _read_image(
    response: StreamingResponse, path: str, limit: int, site_name: str
) -> tuple[bytes, str]:
    """Validate one image response and stream it in under the byte cap."""
    status = response.status_code
    if status in {404, 410}:
        raise NotFoundError(f"{site_name}'s media host no longer has {path} (HTTP {status}).")
    if 300 <= status < 400:
        raise UpstreamError(
            f"{site_name}'s media host redirected {path} to "
            f"{response.headers.get('location') or 'another location'} (HTTP {status}); "
            "post images are fetched from the allowlist only, so redirects are not followed."
        )
    if status == 429:
        raise RateLimitedError(retry_after=_retry_after(response), site=f"{site_name}'s media host")
    if status >= 400:
        raise UpstreamError(f"{site_name}'s media host returned HTTP {status} for {path}.")
    mime = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if not mime.startswith("image/") or mime == "image/":
        raise UpstreamError(
            f"{site_name}'s media host served {mime or 'no content type'} for {path}, not an image."
        )
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise ImageTooLargeError(f"{path} is {declared} bytes; this call allows {limit}.")
    buffer = bytearray()
    async for chunk in response.iter_bytes():
        buffer.extend(chunk)
        if len(buffer) > limit:
            raise ImageTooLargeError(f"{path} is larger than the {limit} bytes this call allows.")
    return bytes(buffer), mime


def _image_headers() -> dict[str, str]:
    """Headers for the media hosts, which need no clearance and must not receive one."""
    headers = {key: value for key, value in DEFAULT_HEADERS.items() if key != "Accept"}
    headers["Accept"] = "image/avif,image/webp,image/png,image/jpeg"
    return headers


async def _read_body(response: StreamingResponse, path: str, site_name: str) -> Response:
    """Buffer one response under ``MAX_BODY_BYTES``, stopping at the cap.

    Reading through the stream is what makes the cap real: a chunked reply with no
    ``content-length`` would otherwise be buffered whole before any check ran.
    """
    declared = response.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        raise UpstreamError(
            f"{site_name} returned {declared} bytes for {path}; the limit is {MAX_BODY_BYTES}."
        )
    buffer = bytearray()
    async for chunk in response.iter_bytes():
        buffer.extend(chunk)
        if len(buffer) > MAX_BODY_BYTES:
            raise UpstreamError(
                f"{site_name} returned more than {MAX_BODY_BYTES} bytes for {path}."
            )
    return Response(
        status_code=response.status_code,
        headers=response.headers,
        content=bytes(buffer),
    )
