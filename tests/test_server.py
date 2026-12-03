from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

from linuxdo_mcp import server
from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.models import ListingPage, TopicSummary
from linuxdo_mcp.server import (
    _check_tag,
    _check_topic_window,
    _tag_not_found,
    _trim,
    mcp,
)
from linuxdo_mcp.transport import TransportError

TOOLS = {
    "browse_topics",
    "get_post",
    "get_post_image",
    "get_topic",
    "get_user",
    "list_categories",
    "list_tags",
    "session_status",
}


def call_text(result: object) -> str:
    return " ".join(getattr(item, "text", "") for item in getattr(result, "content", []) or [])


def test_topic_window_accepts_no_selector() -> None:
    _check_topic_window(None, None)


def test_topic_window_accepts_exact_ids() -> None:
    _check_topic_window([1, 2], None)


def test_topic_window_accepts_a_post_number() -> None:
    _check_topic_window(None, 21)


def test_topic_window_rejects_both_selectors() -> None:
    with pytest.raises(ToolError) as excinfo:
        _check_topic_window([1, 2], 21)
    assert "not both" in str(excinfo.value)
    assert "post_number" in str(excinfo.value)


@pytest.mark.anyio
async def test_the_tool_surface_is_exactly_this() -> None:
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    assert {tool.name for tool in tools} == TOOLS
    for tool in tools:
        assert tool.description, f"{tool.name} has no docstring for the caller"


@pytest.mark.anyio
async def test_every_tool_announces_read_only() -> None:
    async with Client(mcp) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        annotations = tool.annotations
        assert annotations is not None, f"{tool.name} carries no annotations"
        assert annotations.read_only_hint is True, tool.name
        assert annotations.idempotent_hint is True, tool.name
        assert annotations.open_world_hint is True, tool.name


@pytest.mark.anyio
async def test_get_topic_offers_both_selectors_and_the_body_controls() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    schema = tools["get_topic"].input_schema
    assert set(schema.get("properties", {})) == {
        "topic_id",
        "post_ids",
        "post_number",
        "include_raw",
        "max_post_chars",
    }
    assert schema.get("required") == ["topic_id"]


@pytest.mark.anyio
async def test_get_post_carries_the_same_body_controls() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    properties = tools["get_post"].input_schema.get("properties", {})
    assert set(properties) == {"topic_id", "post_id", "include_raw", "max_post_chars"}
    assert properties["max_post_chars"]["default"] == 8000
    assert properties["max_post_chars"]["minimum"] == 500
    assert properties["max_post_chars"]["maximum"] == 50000
    assert properties["include_raw"]["default"] is True


@pytest.mark.anyio
async def test_get_post_image_schema_bounds_its_three_choices() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    properties = tools["get_post_image"].input_schema.get("properties", {})
    assert set(properties) == {"topic_id", "post_id", "index", "size", "max_bytes"}
    assert properties["index"]["default"] == 0
    assert properties["size"]["default"] == "full"
    assert set(properties["size"]["enum"]) == {"full", "thumb"}
    assert properties["max_bytes"]["default"] == 4 * 1024 * 1024
    assert properties["max_bytes"]["maximum"] == 8_000_000
    # The tool returns image blocks, so it must not advertise a JSON output schema.
    assert tools["get_post_image"].output_schema is None


@pytest.mark.anyio
async def test_browse_topics_schema_covers_every_sort_and_bounds_the_page() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    properties = tools["browse_topics"].input_schema.get("properties", {})
    assert set(properties["sort"]["enum"]) == {
        "latest",
        "top",
        "hot",
        "category",
        "tag",
        "filter",
    }
    assert set(properties["order"]["enum"]) == {"latest", "likes", "views", "posts"}
    assert set(properties["status"]["anyOf"][0]["enum"]) == {"open", "closed", "archived"}
    assert properties["page"]["minimum"] == 0
    # No upper bound: the caller follows next_page until it is null, and a hard cap
    # here would reject the cursor the tool itself handed out.
    assert "maximum" not in properties["page"]
    assert properties["limit"]["default"] == 50
    assert properties["limit"]["minimum"] == 1
    assert properties["limit"]["maximum"] == 50


@pytest.mark.anyio
async def test_list_tags_schema_offers_the_filters_that_keep_it_small() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    properties = tools["list_tags"].input_schema.get("properties", {})
    assert set(properties) == {"query", "min_count", "limit"}
    assert properties["min_count"]["default"] == 0
    assert properties["limit"]["default"] == 100
    assert properties["limit"]["maximum"] == 1000


@pytest.mark.anyio
async def test_cursor_fields_are_documented_in_the_descriptions() -> None:
    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
    # The caller learns the paging contract from the docstring, not from a probe.
    assert "next_post_number" in tools["get_topic"].description
    assert "next_page" in tools["browse_topics"].description
    # The body contract too: a cut body and the images are only visible here.
    assert "truncated" in tools["get_topic"].description
    assert "images" in tools["get_post"].description


@pytest.mark.anyio
async def test_category_sort_without_an_id_is_a_tool_error() -> None:
    async with Client(mcp) as client:
        result = await client.call_tool("browse_topics", {"sort": "category"})
    text = call_text(result)
    assert "needs category_id" in text
    assert "list_categories" in text


@pytest.mark.anyio
async def test_tag_sort_without_a_tag_is_a_tool_error() -> None:
    async with Client(mcp) as client:
        result = await client.call_tool("browse_topics", {"sort": "tag"})
    text = call_text(result)
    assert "needs tag" in text
    assert "list_tags" in text


@pytest.mark.anyio
@pytest.mark.parametrize("tag", ["a b", "order:likes", "a/b", "a?b", "a#b", "a%2fb"])
async def test_a_tag_that_could_reach_another_route_or_term_is_refused(tag: str) -> None:
    async with Client(mcp) as client:
        result = await client.call_tool("browse_topics", {"sort": "filter", "tag": tag})
    text = call_text(result)
    assert "not a tag slug" in text
    assert "list_tags" in text


def test_a_plain_tag_passes_the_guard() -> None:
    for tag in ("ChatGPT", "openai", "开源", "claude-code"):
        _check_tag(tag)


def test_a_tag_404_points_at_the_name_instead_of_the_slug() -> None:
    message = _tag_not_found("31-tag", NotFoundError("returned HTTP 404 for /tag/31-tag.json"))
    assert "31-tag" in message
    assert "name" in message
    assert "list_tags" in message
    # With no tag involved the upstream message passes through unchanged.
    assert _tag_not_found(None, NotFoundError("returned HTTP 404")) == "returned HTTP 404"


def test_trim_cuts_topics_and_withdraws_the_skipping_cursor() -> None:
    row = TopicSummary(id=1, title="t", slug="s", posts_count=1, created_at="2026-12-01")
    page = ListingPage(
        topics=[row, row.model_copy(update={"id": 2}), row.model_copy(update={"id": 3})],
        more_topics_url="/latest?page=1",
        next_page=1,
        per_page=30,
    )
    trimmed = _trim(page, 2)
    assert [topic.id for topic in trimmed.topics] == [1, 2]
    # Page 1 starts after the whole upstream page, so keeping its cursor would
    # skip topic 3 forever. The withheld count is what the caller can act on.
    assert trimmed.next_page is None
    assert trimmed.more_topics_url is None
    assert trimmed.trimmed == 1
    assert trimmed.per_page == 30


def test_trim_that_cuts_nothing_keeps_the_cursor() -> None:
    row = TopicSummary(id=1, title="t", slug="s", posts_count=1, created_at="2026-12-01")
    page = ListingPage(topics=[row], more_topics_url="/latest?page=1", next_page=1, per_page=30)
    # A limit wide enough for the page returns the same object, not a copy.
    assert _trim(page, 1) is page
    assert _trim(page, 10) is page
    assert _trim(page, 1).next_page == 1


def test_a_not_found_does_not_blame_a_tag_the_request_ignored() -> None:
    exc = NotFoundError("linux.do returned HTTP 404 for /c/x/1.json: deleted")
    # A tag passed to sort="latest" never reaches the request, so the hint that
    # explains a failed tag route would point at the wrong argument.
    assert "non-ASCII" not in _tag_not_found(None, exc)
    assert "non-ASCII" in _tag_not_found("公告", exc)


@pytest.mark.anyio
async def test_both_topic_selectors_are_refused_before_any_request() -> None:
    async with Client(mcp) as client:
        result = await client.call_tool(
            "get_topic", {"topic_id": 1, "post_ids": [2], "post_number": 3}
        )
    assert "not both" in call_text(result)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_doctor_reports_a_transport_it_cannot_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @asynccontextmanager
    async def broken(site: object) -> AsyncIterator[object]:
        raise TransportError(kind="CurlCffiUnavailable", detail="no curl_cffi here")
        yield  # pragma: no cover - the context manager never yields

    # linux.do needs a clearance, and doctor stops before probing when it has none.
    monkeypatch.setattr(server, "SITE", replace(server.SITE, requires_clearance=False))
    monkeypatch.setattr(server, "_open_transport", broken)
    # A missing client is what doctor exists to name; it must not leave as a
    # traceback, and the caller still needs to know the connection is unverified.
    assert await server._doctor(refresh=False) is False
    assert "transport: FAILED" in capsys.readouterr().out


def test_a_failed_doctor_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    # Printing FAILED and exiting 0 would let a script treat a broken
    # connection as healthy.
    async def broken(*, refresh: bool) -> bool:
        return False

    monkeypatch.setattr(server, "_doctor", broken)
    with pytest.raises(SystemExit) as excinfo:
        server.main(["doctor"])
    assert excinfo.value.code == 1


def test_a_healthy_doctor_returns_instead_of_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    async def healthy(*, refresh: bool) -> bool:
        return True

    monkeypatch.setattr(server, "_doctor", healthy)
    # Falling through to mcp.run() would block this test forever.
    server.main(["doctor"])
