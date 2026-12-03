"""User profiles: ``/u/{username}.json`` plus the optional ``/summary.json`` bucket."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.models import TopicSummary, User, UserSummary

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

PROFILE_TTL = 300.0


async def get(http: Http, username: str, *, include_summary: bool = False) -> User:
    """Read one profile, and its activity totals when the caller wants them."""
    handle = quote(username, safe="")
    try:
        payload = await http.get_json(f"/u/{handle}.json", ttl=PROFILE_TTL)
    except NotFoundError:
        # The transport's 404 text is worded for posts; a handle typo needs its own.
        # `from None` keeps that original text out of the rendered tool error.
        raise NotFoundError(
            f"No {http.site.name} user named {username!r}: usernames are login names, not "
            "display names, and a profile can also be hidden from anonymous callers."
        ) from None
    user = _user(payload.get("user") or {})
    if not include_summary:
        return user
    summary_payload = await http.get_json(f"/u/{handle}/summary.json", ttl=0.0)
    return user.model_copy(
        update={
            "summary": _summary(summary_payload.get("user_summary") or {}),
            "recent_topics": [_topic(item) for item in summary_payload.get("topics") or []],
        }
    )


def _user(raw: dict[str, Any]) -> User:
    return User(
        id=raw["id"],
        username=raw.get("username") or "",
        name=raw.get("name") or "",
        title=raw.get("title") or None,
        trust_level=raw.get("trust_level"),
        created_at=raw.get("created_at") or "",
        last_seen_at=raw.get("last_seen_at"),
        badge_count=raw.get("badge_count"),
        profile_view_count=raw.get("profile_view_count"),
        bio_excerpt=(raw.get("bio_excerpt") or "").strip(),
        time_read_seconds=raw.get("time_read"),
    )


def _summary(raw: dict[str, Any]) -> UserSummary:
    return UserSummary(
        topic_count=raw.get("topic_count"),
        post_count=raw.get("post_count"),
        likes_given=raw.get("likes_given"),
        likes_received=raw.get("likes_received"),
        days_visited=raw.get("days_visited"),
        time_read_seconds=raw.get("time_read"),
        posts_read_count=raw.get("posts_read_count"),
        topics_entered=raw.get("topics_entered"),
        solved_count=raw.get("solved_count"),
    )


def _topic(raw: dict[str, Any]) -> TopicSummary:
    """Summary topic cards carry fewer fields than a listing row."""
    posts_count = raw.get("posts_count")
    return TopicSummary(
        id=raw["id"],
        title=raw.get("title") or raw.get("fancy_title") or "",
        slug=raw.get("slug") or "",
        category_id=raw.get("category_id"),
        posts_count=posts_count if isinstance(posts_count, int) else None,
        like_count=raw.get("like_count"),
        created_at=raw.get("created_at") or "",
    )
