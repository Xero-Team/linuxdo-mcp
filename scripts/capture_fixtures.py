"""Capture linux.do payloads into tests/fixtures, with identity fields stripped.

Run this by hand when the Discourse shape changes; it is never part of the test
suite. Requires a usable clearance (`linuxdo-mcp doctor --refresh` first).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx

from linuxdo_mcp.discourse import topics
from linuxdo_mcp.http import DEFAULT_HEADERS, Http
from linuxdo_mcp.server import HTTP_LIMITS, HTTP_TIMEOUT
from linuxdo_mcp.session import Session

FIXTURES = Path(__file__).resolve().parent.parent / "tests" / "fixtures"
# Fields that always identify a person.
SCRUBBED = ("username", "avatar_template", "email", "ip_address", "display_username")
# Fields that identify a person only on a record that also carries `username`.
# `name` alone is not one: on a category it is the display name (开发调优).
PERSONAL = ("name", "title", "bio_excerpt", "bio_raw", "location", "website", "website_name")


def scrub(node: Any) -> Any:
    if isinstance(node, dict):
        personal = PERSONAL if "username" in node else ()
        return {
            key: (
                "user1" if (key in SCRUBBED or key in personal) and node.get(key) else scrub(value)
            )
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [scrub(item) for item in node]
    return node


async def main() -> None:
    FIXTURES.mkdir(parents=True, exist_ok=True)
    session = Session()
    async with httpx.AsyncClient(
        headers=dict(DEFAULT_HEADERS), timeout=HTTP_TIMEOUT, limits=HTTP_LIMITS
    ) as client:
        http = Http(client, session)
        listing = await topics.latest(http)
        latest_raw = await http.get_json("/latest.json", ttl=0)
        (FIXTURES / "latest.json").write_text(
            json.dumps(scrub(latest_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        # A one-post topic would make the window-cursor tests vacuous, so take the
        # first row that actually has a second page of posts.
        topic_id = next(
            (topic.id for topic in listing.topics if (topic.posts_count or 0) > 20),
            listing.topics[0].id,
        )
        # The topic pair is captured together and replaced together: two pairs would
        # leave the glob-based fixture helpers guessing which one belongs where.
        for stale in (*FIXTURES.glob("topic_*.json"), *FIXTURES.glob("posts_*.json")):
            stale.unlink()
        topic_raw = await http.get_json(
            f"/t/{topic_id}.json", params={"include_raw": "true"}, ttl=0
        )
        (FIXTURES / f"topic_{topic_id}.json").write_text(
            json.dumps(scrub(topic_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        stream = (topic_raw.get("post_stream") or {}).get("stream") or []
        post_ids = list(stream[3:5]) or stream[-2:]
        window_raw = await http.get_json(
            f"/t/{topic_id}/posts.json",
            params={"post_ids[]": post_ids, "include_raw": "true"},
            ttl=0,
        )
        (FIXTURES / f"posts_{topic_id}.json").write_text(
            json.dumps(scrub(window_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        categories_raw = await http.get_json(
            "/categories.json", params={"include_subcategories": "true"}, ttl=0
        )
        (FIXTURES / "categories.json").write_text(
            json.dumps(scrub(categories_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        tags_raw = await http.get_json("/tags.json", ttl=0)
        (FIXTURES / "tags.json").write_text(
            json.dumps(scrub(tags_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        # The first listing row carries a user id but not a name; pick an author
        # from the topic window instead, which does.
        posts_raw = (topic_raw.get("post_stream") or {}).get("posts") or []
        author = next((p.get("username") for p in posts_raw if p.get("username")), "system")
        profile_raw = await http.get_json(f"/u/{author}.json", ttl=0)
        (FIXTURES / "user.json").write_text(
            json.dumps(scrub(profile_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        summary_raw = await http.get_json(f"/u/{author}/summary.json", ttl=0)
        (FIXTURES / "user_summary.json").write_text(
            json.dumps(scrub(summary_raw), ensure_ascii=False, indent=1), encoding="utf-8"
        )
    print(
        f"wrote latest, topic_{topic_id}, posts_{topic_id}, categories, tags, "
        f"user, user_summary to {FIXTURES}"
    )


if __name__ == "__main__":
    asyncio.run(main())
