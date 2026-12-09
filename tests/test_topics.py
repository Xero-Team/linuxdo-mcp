from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from linuxdo_mcp.discourse import topics
from linuxdo_mcp.discourse.html import (
    resolve_uploads,
    strip_image_size_hints,
    to_text,
    unquote,
)
from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.http import Http
from linuxdo_mcp.models import ListingPage, PostImage, Topic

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


def latest_fixture_name() -> str:
    return "latest.json"


def topic_fixture_path() -> Path:
    matches = sorted(FIXTURES.glob("topic_*.json"))
    assert matches, "no captured topic fixture; run scripts/capture_fixtures.py"
    return matches[0]


@pytest.mark.anyio
async def test_latest_listing_maps_to_models() -> None:
    raw = fixture(latest_fixture_name())
    page = await topics.latest(http_for(raw))
    assert isinstance(page, ListingPage)
    assert len(page.topics) == len(raw["topic_list"]["topics"])
    first = page.topics[0]
    assert first.id > 0
    assert first.title
    assert first.posts_count >= 1
    assert first.created_at.endswith("Z") or "+" in first.created_at


@pytest.mark.anyio
async def test_listing_keeps_the_upstream_cursor() -> None:
    raw = fixture(latest_fixture_name())
    page = await topics.latest(http_for(raw))
    expected = raw["topic_list"].get("more_topics_url")
    assert page.more_topics_url == expected


@pytest.mark.anyio
async def test_listing_marks_pinned_topics() -> None:
    raw = fixture(latest_fixture_name())
    upstream = raw["topic_list"]["topics"]
    assert any(item.get("pinned") for item in upstream), "fixture has no pinned row"
    page = await topics.latest(http_for(raw))
    # Pinned topics keep their slot regardless of order, so a caller ranking by
    # likes has to be able to tell them apart from an ordinary row.
    assert [topic.pinned for topic in page.topics] == [
        bool(item.get("pinned")) for item in upstream
    ]


@pytest.mark.anyio
async def test_listing_exposes_the_next_page_as_a_number() -> None:
    raw = fixture(latest_fixture_name())
    page = await topics.latest(http_for(raw))
    # The upstream cursor is an HTML path; callers need the page index it names.
    assert page.more_topics_url is not None
    assert page.next_page is not None
    assert f"page={page.next_page}" in page.more_topics_url


@pytest.mark.anyio
async def test_last_page_has_no_next_page() -> None:
    payload = {"topic_list": {"topics": [], "per_page": 30}}
    page = await topics.latest(http_for(payload))
    assert page.next_page is None
    assert page.more_topics_url is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cursor",
    ["/latest?no_definitions=true", "/latest?page=not-a-number", "/latest?page=", 42],
)
async def test_unusable_cursors_do_not_become_a_page(cursor: object) -> None:
    payload = {"topic_list": {"topics": [], "more_topics_url": cursor}}
    page = await topics.latest(http_for(payload))
    assert page.next_page is None


@pytest.mark.anyio
async def test_topic_maps_posts_and_stream() -> None:
    raw = fixture(topic_fixture_path().name)
    topic = await topics.topic(http_for(raw), raw["id"])
    assert isinstance(topic, Topic)
    assert topic.id == raw["id"]
    assert len(topic.posts) == len(raw["post_stream"]["posts"])
    assert topic.stream_length == len(raw["post_stream"]["stream"])
    assert topic.stream_length >= len(topic.posts)
    assert topic.chunk_size >= 1


@pytest.mark.anyio
async def test_topic_exposes_the_highest_post_number() -> None:
    raw = fixture(topic_fixture_path().name)
    topic = await topics.topic(http_for(raw), raw["id"])
    # Deleted posts leave holes, so the real end is highest_post_number, not posts_count.
    assert topic.highest_post_number == raw["highest_post_number"]
    assert topic.highest_post_number >= topic.posts_count


def topic_payload(
    *post_numbers: int, highest: int | None = None, posts_count: int = 100
) -> dict[str, Any]:
    posts = [
        {
            "id": 1000 + number,
            "post_number": number,
            "username": "user1",
            "created_at": "2026-12-01T00:00:00.000Z",
            "cooked": f"<p>第 {number} 楼</p>",
        }
        for number in post_numbers
    ]
    payload = {
        "id": 7,
        "title": "一个长帖",
        "slug": "long-topic",
        "posts_count": posts_count,
        "chunk_size": len(posts),
        "post_stream": {"stream": [post["id"] for post in posts], "posts": posts},
    }
    if highest is not None:
        payload["highest_post_number"] = highest
    return payload


@pytest.mark.anyio
async def test_topic_exposes_the_next_window_as_a_post_number() -> None:
    raw = fixture(topic_fixture_path().name)
    topic = await topics.topic(http_for(raw), raw["id"])
    last = max(post.post_number for post in topic.posts)
    # The cursor is one past what the caller already has, so a walk never skips.
    assert topic.next_post_number == last + 1
    assert topic.next_post_number < raw["highest_post_number"]


@pytest.mark.anyio
async def test_last_window_has_no_next_post_number() -> None:
    payload = topic_payload(8, 9, 10, highest=10, posts_count=10)
    topic = await topics.topic(http_for(payload), 7)
    assert topic.next_post_number is None


@pytest.mark.anyio
async def test_next_post_number_falls_back_to_posts_count() -> None:
    # Some payloads omit highest_post_number; posts_count is the next best end.
    payload = topic_payload(1, 2, 3, posts_count=5)
    topic = await topics.topic(http_for(payload), 7)
    assert topic.next_post_number == 4


@pytest.mark.anyio
async def test_deleted_posts_do_not_end_the_topic_early() -> None:
    # 413 visible posts but numbering runs to 422 because posts were deleted;
    # treating posts_count as the end would stop the walk eight posts early.
    payload = topic_payload(410, 411, 415, highest=422, posts_count=413)
    topic = await topics.topic(http_for(payload), 7)
    assert topic.next_post_number == 416


@pytest.mark.anyio
async def test_post_number_is_sent_as_a_window_parameter() -> None:
    raw = fixture(topic_fixture_path().name)
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=raw, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await topics.topic(
        Http(client, StubSession()),  # type: ignore[arg-type]
        raw["id"],
        post_number=21,
        include_raw=False,
    )
    assert seen == [{"post_number": "21"}]


@pytest.mark.anyio
async def test_raw_markdown_is_requested_by_default() -> None:
    raw = fixture(topic_fixture_path().name)
    seen: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=raw, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await topics.topic(Http(client, StubSession()), raw["id"])  # type: ignore[arg-type]
    # linux.do answers with the author's own Markdown only when asked (verified
    # 2026-12-01); the parameter is what makes the smaller body possible at all.
    assert seen == [{"include_raw": "true"}]


@pytest.mark.anyio
async def test_the_post_window_also_asks_for_raw() -> None:
    _, _, header, window_payload = routed_topic()
    seen_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_params.append(dict(request.url.params))
        payload = window_payload if request.url.path.endswith("/posts.json") else header
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    wanted = [post["id"] for post in window_payload["post_stream"]["posts"]]
    await topics.topic(Http(client, StubSession()), header["id"], post_ids=wanted)  # type: ignore[arg-type]
    # Only /posts.json carries the flag: the header's own posts are discarded, so
    # asking it for raw Markdown would inflate a response nothing reads.
    assert [params.get("include_raw") for params in seen_params] == [None, "true"]


@pytest.mark.anyio
async def test_a_post_without_a_post_number_stays_null() -> None:
    payload = topic_payload(1)
    del payload["post_stream"]["posts"][0]["post_number"]
    topic = await topics.topic(http_for(payload), 7)
    # 0 is not a post number; the boundary model must not invent one.
    assert topic.posts[0].post_number is None
    assert topic.next_post_number is None


@pytest.mark.anyio
async def test_the_post_window_only_keeps_the_requested_ids() -> None:
    header = fixture(topic_fixture_path().name)
    window_payload = fixture(window_fixture_path().name)
    posts = window_payload["post_stream"]["posts"]
    assert len(posts) >= 2, "post window fixture is too small"
    wanted = [posts[0]["id"]]

    def handler(request: httpx.Request) -> httpx.Response:
        payload = window_payload if request.url.path.endswith("/posts.json") else header
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    topic = await topics.topic(
        Http(client, StubSession()),  # type: ignore[arg-type]
        header["id"],
        post_ids=wanted,
    )
    # A route that answers with more than was asked for must not leak the extras
    # into a read the caller described as exact.
    assert [post.id for post in topic.posts] == wanted


@pytest.mark.anyio
async def test_a_non_numeric_per_page_does_not_fail_the_listing() -> None:
    payload = {"topic_list": {"topics": [], "per_page": {"unexpected": 1}}}
    page = await topics.latest(http_for(payload))
    # Same rule as more_topics_url: a corrupt hint degrades to "unknown".
    assert page.per_page is None


@pytest.mark.anyio
async def test_a_category_page_is_as_fresh_as_a_latest_page() -> None:
    raw = fixture(latest_fixture_name())
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(200, json=raw, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    # A zero default ttl makes the live-listing rule visible: a category page that
    # pinned its own ten-minute ttl would answer the second call from cache.
    http = Http(client, StubSession(), cache_ttl=0.0)  # type: ignore[arg-type]
    await topics.category(http, path="develop", category_id=4)
    await topics.category(http, path="develop", category_id=4)
    assert paths == ["/c/develop/4.json", "/c/develop/4.json"]


@pytest.mark.anyio
async def test_a_payload_without_counts_reports_null_not_zero() -> None:
    payload = {
        "id": 7,
        "title": "t",
        "slug": "s",
        "post_stream": {
            "posts": [
                {
                    "id": 1,
                    "post_number": 1,
                    "username": "user1",
                    "created_at": "2026-12-01T00:00:00.000Z",
                    "cooked": "<p>a</p>",
                }
            ]
        },
    }
    topic = await topics.topic(http_for(payload), 7)
    assert topic.posts_count is None
    assert topic.stream_length is None
    # chunk_size is what this response embedded, so it is always knowable.
    assert topic.chunk_size == 1


@pytest.mark.anyio
async def test_chunk_size_counts_the_embedded_posts_not_an_upstream_hint() -> None:
    payload = topic_payload(1, 2)
    payload["chunk_size"] = 99
    topic = await topics.topic(http_for(payload), 7)
    assert topic.chunk_size == 2


def window_fixture_path() -> Path:
    matches = sorted(FIXTURES.glob("posts_*.json"))
    assert matches, "no captured post window; run scripts/capture_fixtures.py"
    return matches[0]


def routed_topic() -> tuple[Http, list[str], dict[str, Any], dict[str, Any]]:
    """Serve the header from the topic route and the requested posts from /posts.json."""
    header = fixture(topic_fixture_path().name)
    window_payload = fixture(window_fixture_path().name)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        payload = window_payload if request.url.path.endswith("/posts.json") else header
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Http(client, StubSession()), seen, header, window_payload  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_post_ids_go_through_the_route_that_honours_them() -> None:
    http, seen, header, window_payload = routed_topic()
    wanted = [post["id"] for post in window_payload["post_stream"]["posts"]]
    topic = await topics.topic(http, header["id"], post_ids=wanted)
    # linux.do ignores post_ids[] on /t/{id}.json, so exact ids need the second route.
    assert seen == [f"/t/{header['id']}.json", f"/t/{header['id']}/posts.json"]
    assert [post.id for post in topic.posts] == wanted
    # The header still comes from the topic route, not from the post window.
    assert topic.title == header["title"]
    assert topic.stream_length == len(header["post_stream"]["stream"])
    # chunk_size describes this response, not the header's head window it borrowed.
    assert topic.chunk_size == len(wanted)


@pytest.mark.anyio
async def test_post_ids_window_reports_the_next_post_number() -> None:
    http, _, header, window_payload = routed_topic()
    wanted = [post["id"] for post in window_payload["post_stream"]["posts"]]
    topic = await topics.topic(http, header["id"], post_ids=wanted)
    numbers = [post["post_number"] for post in window_payload["post_stream"]["posts"]]
    assert topic.next_post_number == max(numbers) + 1
    assert max(numbers) < header["highest_post_number"]


@pytest.mark.anyio
async def test_an_empty_post_window_is_an_error_not_an_empty_topic() -> None:
    header = fixture(topic_fixture_path().name)

    def handler(request: httpx.Request) -> httpx.Response:
        payload = (
            {"post_stream": {"posts": []}} if request.url.path.endswith("/posts.json") else header
        )
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(NotFoundError) as excinfo:
        await topics.topic(
            Http(client, StubSession()),  # type: ignore[arg-type]
            header["id"],
            post_ids=[1, 2],
        )
    # get_post already refuses this; an empty window must not look like a topic
    # that simply has no posts.
    assert "1, 2" in str(excinfo.value)
    assert "another topic" in str(excinfo.value)


@pytest.mark.anyio
async def test_a_small_action_post_says_what_the_system_did() -> None:
    raw = fixture(topic_fixture_path().name)
    upstream = raw["post_stream"]["posts"]
    action = next((post for post in upstream if post.get("action_code")), None)
    assert action is not None, "fixture has no action post; recapture it"
    topic = await topics.topic(http_for(raw), raw["id"])
    found = next(post for post in topic.posts if post.id == action["id"])
    # These posts carry no body upstream, so the code is the only content there is.
    assert found.action_code == action["action_code"]
    assert found.body == ""
    others = [post for post in topic.posts if post.id != action["id"]]
    assert all(post.action_code is None for post in others)


@pytest.mark.anyio
async def test_post_bodies_are_text_not_html() -> None:
    raw = fixture(topic_fixture_path().name)
    topic = await topics.topic(http_for(raw), raw["id"])
    for post in topic.posts:
        assert "<p>" not in post.body
        assert "<aside" not in post.body
    # Discourse returns an empty cooked for some posts (deleted or media-only),
    # so text presence is asserted on the topic, not on every single post.
    assert any(post.body.strip() for post in topic.posts)
    assert topic.posts[0].post_number == 1
    assert topic.posts[0].username


def test_to_text_unwraps_lightbox_and_quote() -> None:
    cooked = (
        "<p>看这里</p>"
        '<aside class="quote"><div class="title">某佬:</div><blockquote><p>原话</p></blockquote></aside>'
        '<div class="lightbox-wrapper"><a href="https://linux.do/x.png">图</a></div>'
    )
    text = to_text(cooked)
    assert "看这里" in text
    assert "> 某佬: 原话" in text
    assert "https://linux.do/x.png" in text
    assert "<" not in text


def test_to_text_keeps_links_and_images() -> None:
    cooked = (
        '<p><a href="https://example.com/a">标题</a><img src="https://e.com/i.png" alt="图"></p>'
    )
    text = to_text(cooked)
    assert "[标题](https://example.com/a)" in text
    assert "![图](https://e.com/i.png)" in text


def test_to_text_keeps_code_indentation_and_language() -> None:
    cooked = '<p>改这里</p><pre><code class="lang-python">def f():\n    return 1\n</code></pre>'
    text = to_text(cooked)
    # The indentation is the code; the generic line passes would strip it.
    assert "```python" in text
    assert "    return 1" in text


def test_to_text_lengthens_the_fence_around_a_code_sample_that_has_one() -> None:
    # A post explaining Markdown embeds fences of its own; a three-backtick fence
    # would end at the sample's first line and split one code block in two.
    text = to_text("<pre><code>```\ninner\n```</code></pre>")
    assert text == "````\n```\ninner\n```\n````"


def test_to_text_prefixes_every_line_of_a_multi_paragraph_quote() -> None:
    cooked = (
        '<aside class="quote"><div class="title">某佬:</div>'
        "<blockquote><p>第一段</p><p>第二段</p></blockquote></aside>"
    )
    text = to_text(cooked)
    assert "> 某佬: 第一段" in text
    # Without a marker on the second line, the quotation reads as the quoting
    # author's own prose.
    assert "> 第二段" in text


def test_to_text_keeps_table_cells_apart() -> None:
    cooked = "<table><tr><th>a</th><th>b</th></tr><tr><td>1</td><td>2</td></tr></table>"
    # Text nodes concatenate without a separator, so without cell boundaries a
    # comparison table would arrive as "ab12" and carry no information.
    assert to_text(cooked) == "a | b\n1 | 2"


def test_to_text_marks_list_items_and_nesting() -> None:
    text = to_text("<ul><li>one</li><li>two<ul><li>deep</li></ul></li></ul>")
    assert "- one" in text
    assert "  - deep" in text
    assert "1. first" in to_text("<ol><li>first</li></ol>")


def test_to_text_marks_a_plain_blockquote() -> None:
    # A Markdown quote renders as a bare blockquote; unmarked, the quoted words
    # read as the post author's own.
    text = to_text("<p>before</p><blockquote><p>q1</p><p>q2</p></blockquote>")
    assert "> q1\n> q2" in text


def test_to_text_on_empty_input() -> None:
    assert to_text(None) == ""
    assert to_text("") == ""


def recording(payload: dict[str, Any]) -> tuple[Http, list[str], list[dict[str, str]]]:
    """Serve one payload and remember every route and query a tool actually sent."""
    paths: list[str] = []
    params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        params.append(dict(request.url.params))
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Http(client, StubSession()), paths, params  # type: ignore[arg-type]


@pytest.mark.anyio
async def test_hot_reads_the_daily_top_listing() -> None:
    raw = fixture(latest_fixture_name())
    http, paths, params = recording(raw)
    page = await topics.hot(http)
    # Discourse's "hot" is the daily top score; there is no separate endpoint.
    assert paths == ["/top.json"]
    assert params == [{"period": "daily", "page": "0", "per_page": "50"}]
    assert len(page.topics) == len(raw["topic_list"]["topics"])


@pytest.mark.anyio
@pytest.mark.parametrize(
    "call",
    [
        topics.latest,
        lambda http: topics.top(http, period="weekly"),
        lambda http: topics.category(http, path="develop", category_id=4),
    ],
)
async def test_the_wide_listings_ask_for_fifty(call: object) -> None:
    raw = fixture(latest_fixture_name())
    http, _, params = recording(raw)
    await call(http)  # type: ignore[operator]
    # Verified 2026-12-09: these routes answer with 50 topics when asked, which
    # halves the pages a caller walks.
    assert params[0]["per_page"] == "50"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "call",
    [
        lambda http: topics.by_tag(http, tag="ChatGPT"),
        lambda http: topics.filter_topics(http, order="latest"),
    ],
)
async def test_the_routes_that_ignore_per_page_do_not_send_it(call: object) -> None:
    raw = fixture(latest_fixture_name())
    http, _, params = recording(raw)
    await call(http)  # type: ignore[operator]
    # /tag/{tag}.json and /filter.json stay at 30 whatever they are asked
    # (verified 2026-12-09), so asking would only be a claim the page cannot keep.
    assert "per_page" not in params[0]


@pytest.mark.anyio
async def test_filter_composes_the_query_discourse_actually_reads() -> None:
    raw = fixture(latest_fixture_name())
    http, paths, params = recording(raw)
    await topics.filter_topics(http, order="likes", status="open", tag="ChatGPT")
    # Bare `order=` and `tag=` are ignored by linux.do (verified 2026-12-01):
    # the terms only take effect inside `q`.
    assert paths == ["/filter.json"]
    assert params == [{"q": "tag:ChatGPT status:open order:likes", "page": "0"}]


def test_filter_query_keeps_only_the_terms_it_was_given() -> None:
    assert topics.filter_query(order="latest") == "order:latest"
    assert topics.filter_query(order="views", tag="ChatGPT") == "tag:ChatGPT order:views"
    assert topics.filter_query(order="posts", status="closed") == "status:closed order:posts"


@pytest.mark.anyio
async def test_the_summary_view_asks_for_the_summary() -> None:
    raw = fixture(topic_fixture_path().name)
    http, paths, params = recording(raw)
    await topics.topic(http, raw["id"], summary=True)
    assert paths == [f"/t/{raw['id']}.json"]
    assert params[0]["filter"] == "summary"
    # The summary is still a read of the author's own Markdown.
    assert params[0]["include_raw"] == "true"
    assert "username_filters" not in params[0]


@pytest.mark.anyio
async def test_the_author_view_asks_for_one_username() -> None:
    raw = fixture(topic_fixture_path().name)
    http, _, params = recording(raw)
    await topics.topic(http, raw["id"], author="neo")
    assert params[0]["username_filters"] == "neo"
    # linux.do drops the summary when a username filter is present, so the two
    # are never sent together.
    assert "filter" not in params[0]


@pytest.mark.anyio
async def test_the_view_says_which_read_arrived() -> None:
    raw = fixture(topic_fixture_path().name)
    assert (await topics.topic(http_for(raw), raw["id"])).view == "all"
    assert (await topics.topic(http_for(raw), raw["id"], summary=True)).view == "summary"
    assert (await topics.topic(http_for(raw), raw["id"], author="neo")).view == "author"


def summary_payload(*post_numbers: int, stream: list[int], highest: int) -> dict[str, Any]:
    """A summary response: the topic's numbering, but the summary's own stream."""
    payload = topic_payload(*post_numbers, highest=highest)
    payload["post_stream"]["stream"] = stream
    return payload


@pytest.mark.anyio
async def test_a_summary_walk_is_bounded_by_the_summary_not_the_topic() -> None:
    # largest_post_number describes the whole topic; the summary holds 40 posts.
    payload = summary_payload(1, 2, 3, stream=[1000 + n for n in range(1, 41)], highest=9000)
    topic = await topics.topic(http_for(payload), 7, summary=True)
    assert topic.next_post_number == 4
    assert topic.stream_length == 40
    assert topic.highest_post_number == 9000


@pytest.mark.anyio
async def test_the_last_summary_window_has_no_cursor() -> None:
    payload = summary_payload(1, 2, 3, stream=[1001, 1002, 1003], highest=9000)
    topic = await topics.topic(http_for(payload), 7, summary=True)
    # Verified on linux.do: a 99-post summary of a topic whose numbering runs to
    # 10077. Treating highest_post_number as the end would walk a hundred empty
    # windows after the summary ran out.
    assert topic.next_post_number is None


@pytest.mark.anyio
async def test_a_summary_post_outside_the_stream_ends_the_walk() -> None:
    payload = summary_payload(1, 2, stream=[9999], highest=9000)
    topic = await topics.topic(http_for(payload), 7, summary=True)
    # A post the view does not list cannot be placed in it, and a cursor guessed
    # from it would land the caller back in this same window.
    assert topic.next_post_number is None


@pytest.mark.anyio
async def test_the_author_view_has_no_cursor_even_with_posts_left() -> None:
    payload = topic_payload(1, 108, 471, highest=1903)
    topic = await topics.topic(http_for(payload), 7, author="neo")
    # linux.do answers this view with the same posts whatever post_number says,
    # so handing a cursor back would loop the caller forever.
    assert topic.next_post_number is None
    assert topic.highest_post_number == 1903


@pytest.mark.anyio
async def test_filter_pages_with_the_cursor_discourse_returns() -> None:
    payload = {
        "topic_list": {
            "topics": [],
            "per_page": 30,
            "more_topics_url": "/filter?no_definitions=true&page=2&q=order%3Alikes",
        }
    }
    http, _, _ = recording(payload)
    page = await topics.filter_topics(http, order="likes")
    assert page.next_page == 2


@pytest.mark.anyio
async def test_the_body_is_the_authors_markdown_when_discourse_returns_it() -> None:
    raw = fixture(topic_fixture_path().name)
    upstream = raw["post_stream"]["posts"]
    assert any(post.get("raw") for post in upstream), "fixture carries no raw; recapture it"
    topic = await topics.topic(http_for(raw), raw["id"])
    first = topic.posts[0]
    assert upstream[0]["raw"].startswith(first.body[:200])
    assert "<p>" not in first.body


@pytest.mark.anyio
async def test_a_missing_raw_falls_back_to_the_cooked_html() -> None:
    payload = topic_payload(1, 2)
    payload["post_stream"]["posts"][0]["raw"] = "**原件**"
    topic = await topics.topic(http_for(payload), 7)
    # Discourse omits raw for some posts; the body must not come back empty.
    assert topic.posts[0].body == "**原件**"
    assert topic.posts[1].body == "第 2 楼"


@pytest.mark.anyio
async def test_include_raw_false_reads_the_simplified_text() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["raw"] = "**原件**"
    topic = await topics.topic(http_for(payload), 7, include_raw=False)
    assert topic.posts[0].body == "第 1 楼"


@pytest.mark.anyio
async def test_a_long_body_is_cut_and_marked_truncated() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["raw"] = "字" * 200
    topic = await topics.topic(http_for(payload), 7, max_chars=60)
    post = topic.posts[0]
    assert post.truncated is True
    assert len(post.body) == 60


@pytest.mark.anyio
async def test_a_body_inside_the_cap_is_not_marked() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["raw"] = "短"
    topic = await topics.topic(http_for(payload), 7)
    assert topic.posts[0].truncated is False
    assert topic.posts[0].body == "短"


@pytest.mark.anyio
async def test_images_point_at_the_lightbox_target() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["cooked"] = (
        '<p>图</p><div class="lightbox-wrapper">'
        '<a class="lightbox" href="https://cdn.ldstatic.com/original/a.jpeg">'
        '<img src="https://cdn.ldstatic.com/optimized/a_2_512x499.jpeg" alt="image">'
        "</a></div>"
    )
    topic = await topics.topic(http_for(payload), 7)
    image = topic.posts[0].images[0]
    # The anchor href is the original file; the img src is a downscaled render.
    assert image.url == "https://cdn.ldstatic.com/original/a.jpeg"
    assert image.thumb_url == "https://cdn.ldstatic.com/optimized/a_2_512x499.jpeg"
    assert image.alt == "image"


@pytest.mark.anyio
async def test_plain_images_are_collected_once_and_emoji_are_skipped() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["cooked"] = (
        '<p><img src="https://cdn.ldstatic.com/original/b.png" alt="image-1">'
        '<img src="https://cdn.ldstatic.com/original/b.png" alt="image-1">'
        '<img src="https://cdn.ldstatic.com/images/emoji/twemoji/upside_down_face.png" alt=":upside_down_face:">'
        "</p>"
    )
    topic = await topics.topic(http_for(payload), 7)
    found = topic.posts[0].images
    assert [image.url for image in found] == ["https://cdn.ldstatic.com/original/b.png"]
    assert found[0].thumb_url is None


@pytest.mark.anyio
async def test_lazy_images_keep_their_data_src() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["cooked"] = (
        '<p><img data-src="https://cdn.ldstatic.com/original/lazy.png" alt="image"></p>'
    )
    topic = await topics.topic(http_for(payload), 7)
    assert topic.posts[0].images[0].url == "https://cdn.ldstatic.com/original/lazy.png"


@pytest.mark.anyio
async def test_listing_tags_are_names_not_upstream_objects() -> None:
    raw = fixture(latest_fixture_name())
    first = raw["topic_list"]["topics"][0]
    assert first.get("tags"), "fixture carries no tags; recapture it"
    page = await topics.latest(http_for(raw))
    assert page.topics[0].tags == [tag["name"] for tag in first["tags"]]


@pytest.mark.anyio
async def test_topic_tags_are_names_that_browse_can_route() -> None:
    raw = fixture(topic_fixture_path().name)
    assert raw.get("tags"), "fixture carries no tags; recapture it"
    topic = await topics.topic(http_for(raw), raw["id"])
    # The name routes; a Chinese tag's slug (31-tag) would 404 on /tag/.
    assert topic.tags == [tag["name"] for tag in raw["tags"]]


def test_tag_names_still_accept_the_bare_string_form() -> None:
    assert topics._tag_names(["ChatGPT", "openai"]) == ["ChatGPT", "openai"]
    assert topics._tag_names([{"id": 1, "name": "公告", "slug": "1-tag"}]) == ["公告"]
    assert topics._tag_names([{"id": 1, "slug": "fallback"}]) == ["fallback"]
    assert topics._tag_names(None) == []


def test_unquote_rewrites_a_bbcode_quote_as_markdown() -> None:
    raw = (
        '[quote="ningzimu, post:3, topic:3283571, username:ningzimu"]\n'
        "帮我监督并管理闲鱼订单\n"
        "[/quote]\n\n"
        "好奇问下 咸鱼这块是如何接入的?"
    )
    text = unquote(raw)
    assert "[quote" not in text
    assert "[/quote]" not in text
    assert "> **ningzimu**" in text
    assert "> 帮我监督并管理闲鱼订单" in text
    assert "好奇问下" in text
    assert "> 好奇问下" not in text


def test_unquote_nests_one_level_deeper() -> None:
    raw = '[quote="a"]\nouter\n[quote="b"]\ninner\n[/quote]\n[/quote]'
    text = unquote(raw)
    assert "> **a**" in text
    assert "> outer" in text
    assert "> > **b**" in text
    assert "> > inner" in text


def test_unquote_leaves_a_fenced_example_alone() -> None:
    raw = '```\n[quote="x"]\ncontent\n[/quote]\n```'
    assert unquote(raw) == raw


def test_resolve_uploads_swaps_short_links_for_the_cdn_urls() -> None:
    body = "![a|500x500](upload://abc.jpeg) and ![b](upload://def.png)"
    images = [
        PostImage(url="https://cdn.ldstatic.com/original/abc.jpeg"),
        PostImage(url="https://cdn.ldstatic.com/original/def.png"),
    ]
    text = resolve_uploads(body, images)
    assert "upload://" not in text
    assert "https://cdn.ldstatic.com/original/abc.jpeg" in text
    assert "https://cdn.ldstatic.com/original/def.png" in text


def test_resolve_uploads_keeps_the_body_when_the_counts_differ() -> None:
    body = "![a](upload://abc.jpeg) ![b](upload://def.png)"
    images = [PostImage(url="https://cdn.ldstatic.com/original/x.jpeg")]
    assert resolve_uploads(body, images) == body


def test_strip_image_size_hints_keeps_the_alt_and_url() -> None:
    assert strip_image_size_hints("![截图|690x350](https://e/i.png)") == "![截图](https://e/i.png)"
    assert strip_image_size_hints("![a](u) ![b|100x50](v)") == "![a](u) ![b](v)"


@pytest.mark.anyio
async def test_raw_image_size_hints_are_dropped_from_the_alt() -> None:
    payload = topic_payload(1)
    payload["post_stream"]["posts"][0]["raw"] = "![截图|690x350](https://cdn.ldstatic.com/i.png)"
    topic = await topics.topic(http_for(payload), 7)
    # |WxH is Discourse's extension; standard Markdown would render it as alt text.
    assert topic.posts[0].body == "![截图](https://cdn.ldstatic.com/i.png)"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
