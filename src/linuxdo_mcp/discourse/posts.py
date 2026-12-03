"""Single-post reads: the ``post_ids`` window, not the whole topic."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from linuxdo_mcp.discourse.html import (
    images,
    resolve_uploads,
    strip_image_size_hints,
    to_text,
    unquote,
)
from linuxdo_mcp.errors import NotFoundError

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

from linuxdo_mcp.models import Post

# One post is a tool result of its own, so the cap is per post, not per window.
# 8000 characters is roughly a long forum post at 2-3k tokens; a caller that needs
# the whole text asks for a bigger cap instead of receiving a silent cut.
DEFAULT_MAX_POST_CHARS = 8_000


async def window(
    http: Http,
    topic_id: int,
    post_ids: list[int],
    *,
    include_raw: bool = True,
    max_chars: int = DEFAULT_MAX_POST_CHARS,
) -> list[Post]:
    """Read specific posts of a topic through ``/t/{id}/posts.json``."""
    params: dict[str, Any] = {"post_ids[]": post_ids}
    if include_raw:
        params["include_raw"] = "true"
    payload = await http.get_json(f"/t/{topic_id}/posts.json", params=params, ttl=0.0)
    raw_posts = (payload.get("post_stream") or {}).get("posts") or []
    # The route is documented to honour post_ids[], but this window is the only
    # place that assumption is visible to a caller: anything else upstream sends
    # is not one of the posts they asked to read.
    wanted = set(post_ids)
    return [
        as_post(item, include_raw=include_raw, max_chars=max_chars)
        for item in raw_posts
        if isinstance(item, dict) and item.get("id") in wanted
    ]


async def one(
    http: Http,
    topic_id: int,
    post_id: int,
    *,
    include_raw: bool = True,
    max_chars: int = DEFAULT_MAX_POST_CHARS,
) -> Post:
    """Read one post, or report that Discourse did not return it."""
    posts = await window(http, topic_id, [post_id], include_raw=include_raw, max_chars=max_chars)
    for post in posts:
        if post.id == post_id:
            return post
    raise NotFoundError(
        f"Post {post_id} is not readable in topic {topic_id} "
        "(deleted, private, or belonging to another topic)."
    )


def as_post(
    raw: dict[str, Any],
    *,
    include_raw: bool = True,
    max_chars: int = DEFAULT_MAX_POST_CHARS,
) -> Post:
    """Map one upstream post document onto the model every tool returns."""
    cooked = raw.get("cooked")
    found = images(cooked)
    body, truncated = _body(raw, cooked, include_raw=include_raw, max_chars=max_chars)
    action_code = raw.get("action_code")
    return Post(
        id=raw["id"],
        post_number=raw.get("post_number"),
        username=raw.get("username") or "",
        created_at=raw.get("created_at") or "",
        action_code=action_code if isinstance(action_code, str) and action_code else None,
        body=resolve_uploads(body, found),
        truncated=truncated,
        images=found,
    )


def _body(
    raw: dict[str, Any],
    cooked: str | None,
    *,
    include_raw: bool,
    max_chars: int,
) -> tuple[str, bool]:
    """Pick the cheapest faithful source for the body, then apply the caller's cap.

    ``raw`` is the author's own Markdown and about half the size of ``cooked``
    (verified 2026-12-01: 7,085 vs 15,149 characters on one linux.do post), but
    Discourse omits it for some posts, so absence falls back to the HTML path.
    Quoted replies arrive as BBCode even inside raw, so that form is rewritten
    before the cap is applied.
    """
    source = raw.get("raw") if include_raw else None
    has_raw = isinstance(source, str) and source.strip()
    text = strip_image_size_hints(unquote(source)) if has_raw else to_text(cooked)
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars].rstrip(), True
