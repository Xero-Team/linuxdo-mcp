from __future__ import annotations

import inspect
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from linuxdo_mcp import server, sites
from linuxdo_mcp.discourse import search as search_mod
from linuxdo_mcp.errors import AuthRequiredError
from linuxdo_mcp.http import Http
from linuxdo_mcp.models import SearchHit, SearchResults
from linuxdo_mcp.server import _trim_hits

PAYLOAD: dict[str, Any] = {
    "posts": [
        {
            "id": 11,
            "topic_id": 7,
            "post_number": 1,
            "blurb": 'a <span class="search-highlight">probe</span> blurb',
            "username": "alice",
            "created_at": "2026-12-01T00:00:00.000Z",
            "like_count": 3,
        },
        {
            "id": 12,
            "topic_id": 8,
            "post_number": 2,
            # No topic in the response carries id 8, so there is no title to join.
            "blurb": "second hit",
            "username": "bob",
        },
    ],
    "topics": [{"id": 7, "title": "Probe tutorial", "slug": "topic"}],
    "grouped_search_result": {"more_posts": [21, 22]},
}


def http_for(payload: dict[str, Any], *, seen: list[httpx.Request] | None = None) -> Http:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=payload)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # idcflare is the only site with search, and it needs no clearance.
    return Http(client, site=sites.IDCFLARE)


@pytest.mark.anyio
async def test_search_joins_the_titles_and_returns_the_page_cursor() -> None:
    results = await search_mod.search(http_for(PAYLOAD), "probe")
    assert results.term == "probe"
    assert results.total == 2
    assert results.next_page == 1
    first, second = results.hits
    assert first.post_id == 11
    assert first.topic_id == 7
    assert first.topic_title == "Probe tutorial"
    assert first.like_count == 3
    # A hit whose topic is absent keeps its id and reports no title rather than "".
    assert second.topic_title is None


@pytest.mark.anyio
async def test_the_highlight_markup_never_reaches_the_caller() -> None:
    results = await search_mod.search(http_for(PAYLOAD), "probe")
    assert results.hits[0].blurb == "a probe blurb"


@pytest.mark.anyio
async def test_search_sends_the_term_and_the_shifted_page() -> None:
    seen: list[httpx.Request] = []
    await search_mod.search(http_for(PAYLOAD, seen=seen), "探针", page=2)
    request = seen[0]
    assert urlparse(str(request.url)).path == "/search.json"
    params = parse_qs(urlparse(str(request.url)).query)
    assert params["q"] == ["探针"]
    # The tool's cursor is 0-based; Discourse's page is 1-based (0 aliases 1).
    assert params["page"] == ["3"]


@pytest.mark.anyio
async def test_the_first_page_is_requested_as_discourse_page_one() -> None:
    seen: list[httpx.Request] = []
    # Requesting page=0 upstream returns the same rows as page=1, so the cursor
    # must start at 1 or the second call would repeat the first page forever.
    await search_mod.search(http_for(PAYLOAD, seen=seen), "probe")
    params = parse_qs(urlparse(str(seen[0].url)).query)
    assert params["page"] == ["1"]


@pytest.mark.anyio
async def test_a_partial_page_ends_the_search() -> None:
    payload = {**PAYLOAD, "grouped_search_result": {}}
    results = await search_mod.search(http_for(payload), "probe")
    assert results.next_page is None


@pytest.mark.anyio
async def test_a_full_page_continues_without_more_posts() -> None:
    # Current Discourse leaves `more_posts` null and reports a full page instead;
    # relying on `more_posts` alone made every search unpaginatable.
    payload: dict[str, Any] = {
        "posts": [{"id": post_id} for post_id in range(50)],
        "topics": [],
        "grouped_search_result": {"more_full_page_results": True},
    }
    results = await search_mod.search(http_for(payload), "probe", page=1)
    assert results.total == 50
    assert results.next_page == 2


@pytest.mark.anyio
async def test_an_empty_page_ends_the_search_even_when_marked_full() -> None:
    payload = {"posts": [], "grouped_search_result": {"more_full_page_results": True}}
    results = await search_mod.search(http_for(payload), "probe")
    assert results.next_page is None


@pytest.mark.anyio
async def test_a_refusal_is_a_typed_error_not_an_empty_result() -> None:
    payload = {
        "error_type": "invalid_access",
        "error": "You are not permitted to view the requested resource.",
    }
    with pytest.raises(AuthRequiredError) as excinfo:
        await search_mod.search(http_for(payload), "probe")
    assert "idcflare.com" in str(excinfo.value)
    assert "signed-in" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_refusal_list_reaches_the_caller_as_a_sentence() -> None:
    # linux.do puts the reason in `errors` as a one-item list; its repr is noise.
    payload = {"error_type": "not_logged_in", "errors": ["您需要登录才能执行此操作。"]}
    with pytest.raises(AuthRequiredError) as excinfo:
        await search_mod.search(http_for(payload), "probe")
    text = str(excinfo.value)
    assert "您需要登录才能执行此操作。" in text
    assert "['" not in text


def test_trimming_a_page_withdraws_the_cursor_it_can_no_longer_resume() -> None:
    hit = SearchHit(
        post_id=1,
        topic_id=2,
        post_number=1,
        topic_title="t",
        blurb="b",
        username="u",
    )
    results = SearchResults(
        term="t",
        hits=[hit, hit.model_copy(update={"post_id": 2}), hit.model_copy(update={"post_id": 3})],
        total=3,
        next_page=1,
    )
    trimmed = _trim_hits(results, 2)
    assert [h.post_id for h in trimmed.hits] == [1, 2]
    # Page 1 starts after the whole upstream page, so keeping the cursor would
    # skip hit 3 forever. `total` still says the page carried three.
    assert trimmed.next_page is None
    assert trimmed.total == 3


def test_a_limit_wide_enough_returns_the_same_page() -> None:
    results = SearchResults(term="t", hits=[], total=0, next_page=None)
    assert _trim_hits(results, 20) is results


def test_the_default_limit_is_the_upstream_page_size() -> None:
    # A smaller default would trim every page, withdraw next_page, and leave a
    # caller unable to page without already knowing to raise the limit.
    default = inspect.signature(server.search).parameters["limit"].default
    assert default == search_mod.SEARCH_PAGE_SIZE


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
