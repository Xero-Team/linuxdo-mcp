from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from linuxdo_mcp.discourse import media
from linuxdo_mcp.discourse.html import images as post_images
from linuxdo_mcp.errors import (
    ImageTooLargeError,
    NotFoundError,
    OutboundUrlError,
    RateLimitedError,
    UpstreamError,
)
from linuxdo_mcp.http import Http

TOPIC = 4242
POST = 99
FULL = "https://cdn3.ldstatic.com/original/4X/a/b/c/abc.jpeg"
THUMB = "https://cdn3.ldstatic.com/optimized/4X/a/b/c/abc_2_512x499.jpeg"


class StubSession:
    cookie = "cf_clearance=stub"
    user_agent = "stub/1"

    def record_challenge(self) -> None:
        return None

    async def refresh(self) -> str:
        raise AssertionError("a fixture test must never refresh the session")


def http_for(handler: Any) -> Http:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Http(client, StubSession())  # type: ignore[arg-type]


def lightbox(full: str = FULL, thumb: str = THUMB) -> str:
    """A post body whose only image is the usual clickable lightbox."""
    return (
        "<p>图</p>"
        '<div class="lightbox-wrapper">'
        f'<a class="lightbox" href="{full}">'
        f'<img src="{thumb}" alt="image">'
        "</a></div>"
    )


def payload(cooked: str) -> dict[str, Any]:
    return {
        "post_stream": {
            "posts": [
                {
                    "id": POST,
                    "post_number": 1,
                    "username": "someone",
                    "created_at": "2026-12-01T00:00:00.000Z",
                    "cooked": cooked,
                    "raw": "图",
                }
            ]
        }
    }


def routed(
    *,
    full: httpx.Response | None = None,
    thumb: httpx.Response | None = None,
    cooked: str | None = None,
) -> tuple[Http, list[str]]:
    """Serve the post document from linux.do and the files from the CDN."""
    seen: list[str] = []
    document = payload(cooked if cooked is not None else lightbox())

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.host == "linux.do":
            return httpx.Response(200, json=document, request=request)
        answer = thumb if "optimized" in request.url.path else full
        if answer is None:
            return httpx.Response(404, request=request)
        answer.request = request
        return answer

    return http_for(handler), seen


def file(content: bytes = b"\xff\xd8\xff\xe0jpeg", mime: str = "image/jpeg") -> httpx.Response:
    return httpx.Response(200, content=content, headers={"content-type": mime})


@pytest.mark.anyio
async def test_image_bytes_and_mime_come_back() -> None:
    http = http_for(lambda request: file(b"\x89PNG\r\n", "image/png"))
    data, mime = await http.get_image(FULL, max_bytes=1024)
    assert data == b"\x89PNG\r\n"
    assert mime == "image/png"


@pytest.mark.anyio
async def test_the_clearance_cookie_never_reaches_the_cdn() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return file()

    await http_for(handler).get_image(FULL, max_bytes=1024)
    # The cookie belongs to linux.do; sending it to the CDN would leak a credential
    # to a host that has no use for it.
    assert "cookie" not in seen[0]
    assert seen[0]["accept"].startswith("image/")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "url",
    [
        "http://cdn3.ldstatic.com/a.png",
        "https://evil.example/a.png",
        "https://ldstatic.com.evil.example/a.png",
        "https://not-ldstatic.com/a.png",
        "https://cdn3.ldstatic.com:8443/a.png",
    ],
)
async def test_only_the_media_cdn_over_https_is_fetchable(url: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a refused URL must not be requested")

    with pytest.raises(OutboundUrlError):
        await http_for(handler).get_image(url, max_bytes=1024)


@pytest.mark.anyio
async def test_a_declared_oversize_file_is_refused_before_reading() -> None:
    http = http_for(lambda request: file(b"x" * 5000))
    with pytest.raises(ImageTooLargeError):
        await http.get_image(FULL, max_bytes=1024)


@pytest.mark.anyio
async def test_an_oversize_stream_without_a_length_header_is_refused_too() -> None:
    async def chunks():  # an async body is chunked, so there is no length to check first
        yield b"x" * 900
        yield b"y" * 900

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=chunks(), headers={"content-type": "image/jpeg"})

    with pytest.raises(ImageTooLargeError):
        await http_for(handler).get_image(FULL, max_bytes=1024)


@pytest.mark.anyio
async def test_a_non_image_body_is_refused() -> None:
    http = http_for(lambda request: file(b"<html>", "text/html; charset=utf-8"))
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_image(FULL, max_bytes=1024)
    assert "not an image" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_content_type_without_a_subtype_is_refused() -> None:
    # ``image/`` alone names no format, and the tool wraps the subtype in an MCP
    # image block, so accepting it would hand the client an unrenderable payload.
    http = http_for(lambda request: file(b"x", "image/"))
    with pytest.raises(UpstreamError) as excinfo:
        await http.get_image(FULL, max_bytes=1024)
    assert "not an image" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_missing_file_is_a_not_found() -> None:
    http = http_for(lambda request: httpx.Response(404, request=request))
    with pytest.raises(NotFoundError):
        await http.get_image(FULL, max_bytes=1024)


@pytest.mark.anyio
async def test_a_rate_limited_cdn_says_when_to_retry() -> None:
    http = http_for(
        lambda request: httpx.Response(429, headers={"retry-after": "7"}, request=request)
    )
    with pytest.raises(RateLimitedError) as excinfo:
        await http.get_image(FULL, max_bytes=1024)
    assert excinfo.value.retry_after == 7.0


@pytest.mark.anyio
async def test_the_tool_reads_the_image_the_post_lists() -> None:
    http, seen = routed(full=file(b"\x89PNG\r\n", "image/png"))
    found = await media.fetch(http, TOPIC, POST)
    assert found.data == b"\x89PNG\r\n"
    assert found.mime_type == "image/png"
    assert found.url == FULL
    assert (found.index, found.total) == (0, 1)
    assert found.degraded_from is None
    # One read of the post document, one read of the file: nothing else.
    assert [urlparse(url).path for url in seen] == [
        f"/t/{TOPIC}/posts.json",
        urlparse(FULL).path,
    ]
    assert parse_qs(urlparse(seen[0]).query) == {"post_ids[]": ["99"]}


@pytest.mark.anyio
async def test_an_oversize_original_degrades_to_the_render() -> None:
    http, _ = routed(full=file(b"x" * 5000), thumb=file(b"y" * 10))
    found = await media.fetch(http, TOPIC, POST, max_bytes=1024)
    assert found.data == b"y" * 10
    assert found.url == THUMB
    assert found.degraded_from == FULL


@pytest.mark.anyio
async def test_a_render_that_is_still_too_big_is_reported_not_retried() -> None:
    http, _ = routed(thumb=file(b"x" * 5000))
    with pytest.raises(ImageTooLargeError):
        await media.fetch(http, TOPIC, POST, size="thumb", max_bytes=1024)


@pytest.mark.anyio
async def test_asking_for_the_render_never_touches_the_original() -> None:
    http, seen = routed(thumb=file(b"y" * 10))
    found = await media.fetch(http, TOPIC, POST, size="thumb")
    assert found.url == THUMB
    assert FULL not in seen


@pytest.mark.anyio
async def test_a_missing_render_is_named_instead_of_silently_served_as_the_original() -> None:
    # A plain <img> has no lightbox render, so thumb_url is None and thumb falls
    # back to the original; the note has to say that, not imply a smaller file.
    cooked = f'<p><img src="{FULL}" alt="image"></p>'
    http, _ = routed(cooked=cooked, full=file(b"\x89PNG\r\n", "image/png"))
    found = await media.fetch(http, TOPIC, POST, size="thumb")
    assert found.url == FULL
    assert found.render_absent is True
    note = found.note()
    assert "no downscaled render" in note
    assert FULL in note


@pytest.mark.anyio
async def test_an_index_past_the_end_names_what_the_post_has() -> None:
    http, _ = routed(full=file())
    with pytest.raises(NotFoundError) as excinfo:
        await media.fetch(http, TOPIC, POST, index=3)
    assert "has 1 images" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_negative_index_is_refused_instead_of_wrapping() -> None:
    # Only the tool schema enforces ge=0; a direct caller passing -1 would
    # otherwise silently get the last image.
    http, _ = routed(full=file())
    with pytest.raises(NotFoundError) as excinfo:
        await media.fetch(http, TOPIC, POST, index=-1)
    assert "out of range" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_post_without_images_says_so() -> None:
    http, _ = routed(cooked="<p>只有文字</p>")
    with pytest.raises(NotFoundError) as excinfo:
        await media.fetch(http, TOPIC, POST)
    assert "embeds no images" in str(excinfo.value)


@pytest.mark.anyio
async def test_the_note_names_the_image_post_and_size() -> None:
    http, _ = routed(full=file(b"\x89PNG\r\n", "image/png"))
    found = await media.fetch(http, TOPIC, POST)
    note = found.note()
    assert f"image 0 of 1 of post {POST}" in note
    assert FULL in note
    assert "image/png" in note
    assert "downscaled render" not in note


@pytest.mark.anyio
async def test_the_note_reports_the_substitution_and_the_cap() -> None:
    http, _ = routed(full=file(b"x" * 5000), thumb=file(b"y" * 10))
    note = (await media.fetch(http, TOPIC, POST, max_bytes=1024)).note()
    assert "downscaled render" in note
    assert FULL in note
    assert "1024" in note


def test_avatars_and_emoji_are_not_post_images() -> None:
    cooked = (
        '<p><img src="https://cdn3.ldstatic.com/original/a.png" alt="a">'
        '<img src="https://cdn.ldstatic.com/user_avatar/linux.do/x/48/1_2.png" alt="avatar">'
        '<img src="https://cdn3.ldstatic.com/images/emoji/twemoji/1f600.png" alt=":x:"></p>'
    )
    found = post_images(cooked)
    assert [image.url for image in found] == ["https://cdn3.ldstatic.com/original/a.png"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
