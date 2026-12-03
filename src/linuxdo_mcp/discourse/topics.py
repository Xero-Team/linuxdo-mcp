"""Topic listings and topic reads: the only module that knows these path shapes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlparse

from linuxdo_mcp.discourse.posts import DEFAULT_MAX_POST_CHARS, as_post, window
from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.models import ListingPage, Post, Topic, TopicSummary

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

# Discourse's "hot" is the daily top score, not a velocity or controversy metric.
HOT_PERIOD = "daily"


async def latest(http: Http, *, page: int = 0) -> ListingPage:
    """Read ``/latest.json``: the newest topics, one page at a time."""
    payload = await http.get_json("/latest.json", params={"page": page})
    return _listing(payload)


async def top(http: Http, *, period: str = "weekly", page: int = 0) -> ListingPage:
    """Read ``/top.json`` for a time window."""
    payload = await http.get_json("/top.json", params={"period": period, "page": page})
    return _listing(payload)


async def hot(http: Http, *, page: int = 0) -> ListingPage:
    """Read ``/top.json?period=daily``: what Discourse scores highest today."""
    payload = await http.get_json("/top.json", params={"period": HOT_PERIOD, "page": page})
    return _listing(payload)


async def filter_topics(
    http: Http,
    *,
    order: str = "latest",
    status: str | None = None,
    tag: str | None = None,
    page: int = 0,
) -> ListingPage:
    """Read ``/filter.json`` with Discourse's filter query in ``q``.

    The filter grammar only takes effect inside ``q``: bare ``order=`` or
    ``tag=`` query parameters are ignored by linux.do (verified 2026-12-01),
    which is why the terms are composed into one string here.
    """
    payload = await http.get_json(
        "/filter.json",
        params={"q": filter_query(order=order, status=status, tag=tag), "page": page},
    )
    return _listing(payload)


def filter_query(*, order: str, status: str | None = None, tag: str | None = None) -> str:
    """Compose the ``q`` value: ``tag:x status:open order:likes``."""
    terms = ([f"tag:{tag}"] if tag else []) + ([f"status:{status}"] if status else [])
    return " ".join([*terms, f"order:{order}"])


async def by_tag(http: Http, *, tag: str, page: int = 0) -> ListingPage:
    """Read ``/tag/{tag}.json``: topics carrying one tag."""
    payload = await http.get_json(f"/tag/{tag}.json", params={"page": page})
    return _listing(payload)


async def category(
    http: Http,
    *,
    path: str,
    category_id: int,
    page: int = 0,
    order: str | None = None,
) -> ListingPage:
    """Read one category listing; the id is required, the slug path is cosmetic.

    ``path`` is ``slug`` for a top-level category and ``parent_slug/slug`` for a
    subcategory, because linux.do only routes the nested form
    (``/c/feedback/announcement/49.json``); a bare ``/c/announcement/49.json``
    answers 301.

    ``order`` is the only ranking this route honours (verified: ``order=likes``
    reorders the page); a ``period`` is ignored there, so an ordered category
    listing spans all time rather than a window.
    """
    params: dict[str, Any] = {"page": page}
    if order:
        params["order"] = order
    # A category page is a live listing, not the catalog: it must refresh like
    # /latest.json does, or a new topic stays invisible for ten minutes.
    payload = await http.get_json(f"/c/{path}/{category_id}.json", params=params)
    return _listing(payload)


async def topic(
    http: Http,
    topic_id: int,
    *,
    post_ids: list[int] | None = None,
    post_number: int | None = None,
    include_raw: bool = True,
    max_chars: int = DEFAULT_MAX_POST_CHARS,
) -> Topic:
    """Read one topic, optionally asking for a specific window of its posts.

    ``post_ids`` and ``post_number`` are two ways to name the same thing; ids are
    exact, a post number gets the window that contains it (verified: asking for
    post 21 of a 20-per-window topic returns 16-35, so windows overlap rather
    than skip).

    linux.do ignores ``post_ids[]`` on ``/t/{id}.json`` and answers with the head
    window anyway (verified 2026-12-01), so exact ids go through
    ``/t/{id}/posts.json``, which does honour them. That costs a second call:
    the header still comes from the topic route.
    """
    if post_ids:
        # The header's own posts are discarded, so asking it for raw Markdown
        # would only add bytes to a response nothing reads.
        header = await http.get_json(f"/t/{topic_id}.json", ttl=0.0)
        posts = await window(http, topic_id, post_ids, include_raw=include_raw, max_chars=max_chars)
        if not posts:
            raise NotFoundError(
                f"None of the requested posts are readable in topic {topic_id} "
                f"({', '.join(str(post_id) for post_id in post_ids)}: deleted, private, "
                "or belonging to another topic)."
            )
        return _topic(header, posts=posts)
    params = _raw_param(include_raw)
    if post_number is not None:
        params["post_number"] = post_number
    payload = await http.get_json(f"/t/{topic_id}.json", params=params, ttl=0.0)
    return _topic(payload, include_raw=include_raw, max_chars=max_chars)


def _raw_param(include_raw: bool) -> dict[str, Any]:
    """Ask for the author's Markdown only when the caller wants it."""
    return {"include_raw": "true"} if include_raw else {}


def _listing(payload: dict[str, Any]) -> ListingPage:
    topic_list = payload.get("topic_list") or {}
    raw = topic_list.get("topics") or []
    # Upstream is not guaranteed to send a string here; a bad cursor must degrade
    # to "no next page" rather than fail model validation.
    more_topics_url = topic_list.get("more_topics_url")
    if not isinstance(more_topics_url, str):
        more_topics_url = None
    per_page = topic_list.get("per_page")
    return ListingPage(
        topics=[_summary(item) for item in raw],
        more_topics_url=more_topics_url,
        next_page=_next_page(more_topics_url),
        per_page=per_page if isinstance(per_page, int) else None,
    )


def _next_page(more_topics_url: str | None) -> int | None:
    """Turn Discourse's HTML cursor (``/latest?page=2``) into the ``page`` this tool takes."""
    values = parse_qs(urlparse(more_topics_url).query).get("page")
    if not values:
        return None
    try:
        return int(values[0])
    except ValueError:
        return None


def _tag_names(raw_tags: Any) -> list[str]:
    """Keep the tag name: it is what ``browse_topics(tag=...)`` can route.

    Discourse answers with tag objects (``id``, ``name``, ``slug``), and a Chinese
    tag's slug is ``{id}-tag``, which ``/tag/{slug}.json`` does not resolve. The
    name works for both scripts, so that is the value this server hands back.
    """
    names: list[str] = []
    for tag in raw_tags or []:
        if isinstance(tag, str):
            names.append(tag)
        elif isinstance(tag, dict):
            name = tag.get("name") or tag.get("slug")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def _summary(raw: dict[str, Any]) -> TopicSummary:
    posts_count = raw.get("posts_count")
    return TopicSummary(
        id=raw["id"],
        title=raw.get("title") or raw.get("fancy_title") or "",
        slug=raw.get("slug") or "",
        category_id=raw.get("category_id"),
        posts_count=posts_count if isinstance(posts_count, int) else None,
        reply_count=raw.get("reply_count"),
        pinned=bool(raw.get("pinned")),
        views=raw.get("views"),
        like_count=raw.get("like_count"),
        created_at=raw.get("created_at") or "",
        last_posted_at=raw.get("last_posted_at"),
        tags=_tag_names(raw.get("tags")),
    )


def _topic(
    payload: dict[str, Any],
    *,
    posts: list[Post] | None = None,
    include_raw: bool = True,
    max_chars: int = DEFAULT_MAX_POST_CHARS,
) -> Topic:
    stream = payload.get("post_stream") or {}
    raw_posts = stream.get("posts") or []
    mapped = (
        [as_post(item, include_raw=include_raw, max_chars=max_chars) for item in raw_posts]
        if posts is None
        else posts
    )
    posts_count = payload.get("posts_count")
    stream_ids = stream.get("stream")
    return Topic(
        id=payload["id"],
        title=payload.get("title") or "",
        slug=payload.get("slug") or "",
        category_id=payload.get("category_id"),
        tags=_tag_names(payload.get("tags")),
        posts_count=posts_count if isinstance(posts_count, int) else None,
        highest_post_number=payload.get("highest_post_number"),
        created_at=payload.get("created_at") or "",
        # This is what the response actually carries, which for a post_ids read is
        # only the requested posts, not the header's head window.
        chunk_size=len(mapped),
        stream_length=len(stream_ids) if isinstance(stream_ids, list) else None,
        posts=mapped,
        next_post_number=_next_post_number(
            payload,
            [post.post_number for post in mapped if post.post_number is not None],
        ),
    )


def _next_post_number(payload: dict[str, Any], numbers: list[int]) -> int | None:
    """The cursor for the next window: one past the highest post number returned.

    Deleted posts leave holes in the numbering, so the end of a topic is
    ``highest_post_number``, not ``posts_count`` (verified 2026-12-01: 413
    visible posts, highest post number 422).
    """
    numbers = [number for number in numbers if number > 0]
    if not numbers:
        return None
    highest = payload.get("highest_post_number")
    if not isinstance(highest, int):
        highest = payload.get("posts_count")
    last = max(numbers)
    if isinstance(highest, int) and last >= highest:
        return None
    return last + 1
