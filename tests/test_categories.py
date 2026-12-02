from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from linuxdo_mcp.discourse import categories, posts, topics
from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.http import Http
from linuxdo_mcp.models import Category, Post, TagInfo

FIXTURES = Path(__file__).parent / "fixtures"


class StubSession:
    cookie = "cf_clearance=stub"
    user_agent = "stub/1"

    def record_challenge(self) -> None:
        return None

    async def refresh(self) -> str:
        raise AssertionError("a fixture test must never refresh the session")


def http_for(payload: dict[str, Any]) -> Http:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Http(client, StubSession())  # type: ignore[arg-type]


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def flattened_categories(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """Top-level categories and their nested subcategories, in catalog order."""
    rows: list[dict[str, Any]] = []
    for parent in raw["category_list"]["categories"]:
        rows.append(parent)
        rows.extend(parent.get("subcategory_list") or [])
    return rows


def posts_fixture_path() -> Path:
    matches = sorted(FIXTURES.glob("posts_*.json"))
    assert matches, "no captured post window; run scripts/capture_fixtures.py"
    return matches[0]


@pytest.mark.anyio
async def test_categories_map_ids_and_names() -> None:
    raw = fixture("categories.json")
    result = await categories.list_categories(http_for(raw))
    expected = flattened_categories(raw)
    assert result.total == len(expected)
    assert len(result.categories) == len(expected)
    first = result.categories[0]
    assert isinstance(first, Category)
    assert first.id == expected[0]["id"]
    assert first.name == expected[0]["name"]
    assert first.slug == expected[0]["slug"]
    assert first.topic_count == expected[0]["topic_count"]


@pytest.mark.anyio
async def test_subcategories_are_listed_with_their_parent() -> None:
    raw = fixture("categories.json")
    result = await categories.list_categories(http_for(raw))
    by_id = {category.id: category for category in result.categories}
    pairs = [
        (parent, sub)
        for parent in raw["category_list"]["categories"]
        for sub in parent.get("subcategory_list") or []
    ]
    assert pairs, "fixture has no subcategories"
    for parent, sub in pairs:
        assert by_id[sub["id"]].parent_category_id == parent["id"]
        assert by_id[sub["id"]].slug == sub["slug"]
        assert by_id[parent["id"]].parent_category_id is None


@pytest.mark.anyio
async def test_the_catalog_asks_for_subcategories() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=fixture("categories.json"), request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await categories.list_categories(Http(client, StubSession()))  # type: ignore[arg-type]
    assert seen[0].url.params.get("include_subcategories") == "true"


@pytest.mark.anyio
async def test_category_colours_are_normalised() -> None:
    result = await categories.list_categories(http_for(fixture("categories.json")))
    coloured = [c for c in result.categories if c.color]
    assert coloured, "fixture has no coloured category"
    for category in coloured:
        assert category.color is not None
        assert category.color.startswith("#")


@pytest.mark.anyio
async def test_tags_map_name_and_count() -> None:
    raw = fixture("tags.json")
    expected = raw["tags"]
    # The band is larger than the default limit, so ask for all of it here.
    catalog = await categories.list_tags(http_for(raw), limit=len(expected))
    assert catalog.total == len(expected)
    assert catalog.matched == len(expected)
    assert len(catalog.tags) == len(expected)
    by_slug = {tag.slug: tag for tag in catalog.tags}
    first = expected[0]
    assert isinstance(by_slug[first["slug"]], TagInfo)
    assert by_slug[first["slug"]].name == first["name"]
    assert by_slug[first["slug"]].count == first["count"]
    assert by_slug[first["slug"]].description == ""


@pytest.mark.anyio
async def test_tags_are_sorted_by_count_not_upstream_order() -> None:
    raw = fixture("tags.json")
    catalog = await categories.list_tags(http_for(raw), limit=5)
    counts = [tag.count for tag in catalog.tags]
    assert counts == sorted(counts, reverse=True)
    assert len(catalog.tags) == 5
    assert catalog.matched == catalog.total
    # Upstream order is not by popularity, which is why sorting is the tool's job.
    upstream_first = raw["tags"][0]["count"]
    assert catalog.tags[0].count >= upstream_first


@pytest.mark.anyio
async def test_tag_query_and_min_count_narrow_the_band() -> None:
    raw = fixture("tags.json")
    needle = "chat"
    catalog = await categories.list_tags(http_for(raw), query=needle, min_count=100, limit=1000)
    assert catalog.total == len(raw["tags"])
    assert catalog.matched < catalog.total
    assert catalog.tags, "no tag matched the fixture needle"
    for tag in catalog.tags:
        assert needle in tag.slug.casefold() or needle in tag.name.casefold()
        assert tag.count >= 100


@pytest.mark.anyio
async def test_post_window_maps_requested_ids() -> None:
    raw = fixture(posts_fixture_path().name)
    upstream = raw["post_stream"]["posts"]
    result = await posts.window(http_for(raw), raw["id"], [p["id"] for p in upstream])
    assert len(result) == len(upstream)
    assert all(isinstance(post, Post) for post in result)
    assert [post.id for post in result] == [p["id"] for p in upstream]
    assert result[0].post_number == upstream[0]["post_number"]
    assert "<p>" not in result[0].body


@pytest.mark.anyio
async def test_single_post_reports_a_missing_id() -> None:
    raw = fixture(posts_fixture_path().name)
    with pytest.raises(NotFoundError) as excinfo:
        await posts.one(http_for(raw), raw["id"], 1)
    assert "not readable in topic" in str(excinfo.value)


@pytest.mark.anyio
async def test_tag_listing_uses_the_tag_route() -> None:
    raw = fixture("latest.json")
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, json=raw, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    page = await topics.by_tag(Http(client, StubSession()), tag="chatgpt")  # type: ignore[arg-type]
    assert seen == ["/tag/chatgpt.json"]
    assert page.topics


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
