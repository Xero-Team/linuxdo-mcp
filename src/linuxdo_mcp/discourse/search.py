"""Keyword search: the one route linux.do gates and idcflare does not.

Verified 2026-12-02: ``/search.json`` answers with an ``error_type`` for
anonymous callers on linux.do, and with 50 posts plus their 50 topics for the
same query on idcflare. Only a site whose :attr:`Site.search` is true registers
the tool, so this module is never reached for a forum that would refuse it.

The response carries two parallel arrays — ``posts`` and ``topics`` — and a post
row has no title, so the title is joined in by topic id rather than guessed.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from linuxdo_mcp.discourse.html import to_text
from linuxdo_mcp.errors import AuthRequiredError
from linuxdo_mcp.models import SearchHit, SearchResults

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

# A search page holds 50 posts upstream; the cursor is "was this page full".
SEARCH_PAGE_SIZE = 50
# A search result is cheap to re-read but expensive to re-derive, and Discourse
# treats repeat queries as load worth avoiding; one minute of sharing is enough.
SEARCH_TTL = 60.0


async def search(
    http: Http,
    term: str,
    *,
    page: int = 0,
) -> SearchResults:
    """Read one page of ``/search.json`` for ``term``.

    This tool's ``page`` is 0-based, but Discourse's is 1-based and treats 0 as
    1 (verified 2026-12-03: page 0 and page 1 returned the same 50 hits on
    idcflare, discuss.python.org, and meta.discourse.org, while page 2 returned
    the next 50). The shift lives here so both sides of the tool keep one
    definition of a page.
    """
    payload = await http.get_json(
        "/search.json",
        params={"q": term, "page": page + 1},
        ttl=SEARCH_TTL,
    )
    _reject_refusal(payload, http.site.name)
    return _results(payload, term=term, page=page)


def _reject_refusal(payload: dict[str, Any], site_name: str) -> None:
    """Turn Discourse's error envelope into a typed failure.

    A refusal arrives as HTTP 200 with ``error_type`` set, so the status code in
    the transport layer cannot see it. Discourse puts the explanatory sentence in
    ``errors`` as a list, which must not reach the caller as a Python repr.
    """
    error_type = payload.get("error_type")
    if not error_type:
        return
    reason: Any = payload.get("error") or payload.get("errors") or error_type
    if isinstance(reason, list):
        reason = "; ".join(str(part) for part in reason) or error_type
    raise AuthRequiredError(
        f"{site_name} refused this search: {reason}. Keyword search needs a signed-in "
        "account on this site; discovery has to run through categories and tags."
    )


def _results(
    payload: dict[str, Any],
    *,
    term: str,
    page: int,
) -> SearchResults:
    titles = {
        topic.get("id"): topic.get("title") or topic.get("fancy_title") or ""
        for topic in payload.get("topics") or []
        if isinstance(topic, dict)
    }
    hits = [_hit(post, titles) for post in payload.get("posts") or [] if isinstance(post, dict)]
    return SearchResults(
        term=term,
        hits=hits,
        total=len(hits),
        next_page=_next_page(payload, page),
    )


def _next_page(payload: dict[str, Any], page: int) -> int | None:
    """Decide whether another page exists from what Discourse actually sends.

    ``grouped_search_result.more_posts`` is empty on current Discourse (verified
    2026-12-03 on idcflare, discuss.python.org, and meta.discourse.org); the
    signal is ``more_full_page_results``, which is true exactly while the page
    holds its 50 posts. A page with no posts always ends the walk, so an
    exactly-full last page costs one empty request instead of paging forever.
    """
    hits = payload.get("posts") or []
    if not hits:
        return None
    grouped = payload.get("grouped_search_result") or {}
    full = grouped.get("more_full_page_results")
    if full is None:
        full = len(hits) >= SEARCH_PAGE_SIZE
    return page + 1 if grouped.get("more_posts") or full else None


def _hit(post: dict[str, Any], titles: dict[Any, str]) -> SearchHit:
    topic_id = post.get("topic_id")
    return SearchHit(
        post_id=post["id"],
        topic_id=topic_id if isinstance(topic_id, int) else None,
        post_number=post.get("post_number"),
        topic_title=titles.get(topic_id) or None,
        # The highlight span is markup, not content; `to_text` drops it and keeps
        # the words, so a quoted blurb never carries stray tags.
        blurb=to_text(post.get("blurb")),
        username=post.get("username") or "",
        created_at=post.get("created_at"),
        like_count=post.get("like_count"),
    )
