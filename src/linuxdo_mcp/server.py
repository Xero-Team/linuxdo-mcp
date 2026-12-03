"""MCP surface for one Discourse forum: tools, CLI, lifespan, and error mapping.

The process serves a single site, chosen from ``LINUXDO_SITE`` before any tool is
described. Tool descriptions quote that site's name and only mention the features
it actually has, so the schema a model reads and the requests the tool sends can
never disagree about which forum is in play.
"""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypeVar

import httpx
from mcp.server import MCPServer
from mcp.server.mcpserver import Context, Image
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import TextContent, ToolAnnotations
from pydantic import Field

from linuxdo_mcp import sites
from linuxdo_mcp.discourse import (
    categories as categories_mod,
    media as media_mod,
    posts as posts_mod,
    search as search_mod,
    topics as topics_mod,
    users as users_mod,
)
from linuxdo_mcp.errors import NotFoundError, UpstreamError, describe_error, describe_tool_error
from linuxdo_mcp.http import DEFAULT_HEADERS, Http
from linuxdo_mcp.models import (
    CategoryCatalog,
    ListingPage,
    Post,
    SearchResults,
    SessionStatus,
    TagCatalog,
    Topic,
    User,
)
from linuxdo_mcp.session import Session
from linuxdo_mcp.sites import Site
from linuxdo_mcp.transport import (
    CurlCffiTransport,
    HttpxTransport,
    TransportError,
    TransportLike,
    open_curl_cffi,
)
from linuxdo_mcp.version import __version__

logger = logging.getLogger(__name__)

# One site per process, resolved before anything reads a tool description.
SITE: Site = sites.resolve()

_F = TypeVar("_F", bound=Callable[..., Any])


def _instructions(site: Site) -> str:
    """The server-level brief for the one site this process serves.

    Both paragraphs that differ between forums are chosen here, so a caller never
    reads about a searching tool that was not registered or a tag band that does
    not exist on this site.
    """
    if site.search:
        discovery = (
            "Keyword search is available here: `search` takes a term and returns matched "
            "posts, each with its topic id, post number, excerpt, and author. Use it first "
            "when the request names something; list_categories and list_tags are how you "
            "enumerate a board or a tag when the term is too vague to match."
        )
        bootstrap = (
            "The site answers anonymous JSON requests directly, so this server holds no "
            "credential for it."
        )
        opening = "1. search for a keyword, or browse_topics (sort=latest) for what is new, "
    else:
        discovery = (
            f"{site.name} requires a login for full-text search, so there is no keyword "
            f"search tool. Discovery runs through list_categories and list_tags (its `query` "
            f"and `min_count` narrow a band of about {site.tag_scale} tags), then "
            f"browse_topics; its `filter` sort reorders by likes, views, or replies and "
            f"narrows by state and tag. Pass a tag's `name` to browse_topics: a Chinese tag's "
            f"upstream slug (31-tag) does not route."
        )
        bootstrap = (
            "The server keeps a Cloudflare clearance obtained by a real browser, so reads "
            "work without the caller doing anything special."
        )
        opening = "1. browse_topics (sort=latest) for what is new, "
    return f"""\
You read {site.name}, a Discourse forum. Every call is anonymous: no account, no API key.
{bootstrap}

{discovery}

Typical flow:
{opening}sort=hot for today's score, sort=top for a
   longer window, sort=filter for order/status/tag combinations, or sort=category with
   order= to rank one category. `limit` (default 50, max 50) trims the page; keep it at 50
   while paging. A trimmed page reports `trimmed` and withholds `next_page`, because the
   cursor cannot resume mid-page: raise `limit` instead of paging past it. Page by passing
   the previous page's next_page back as page, and stop when it is null. Pinned topics keep
   their slot regardless of order.
2. get_topic(topic_id) for the first window of posts as text. Bodies are Discourse's own
   Markdown by default and each post carries its images. A post with an empty body and an
   `action_code` is a small action (the topic was pinned or closed), not missing text.
   To read further, pass next_post_number back as post_number; null means the last
   window. Windows overlap, so a few posts may repeat.
3. get_post(topic_id, post_id) when only one post matters, or
   get_topic(topic_id, post_ids=[...]) for exact posts.
4. get_post_image(topic_id, post_id, index) when a picture itself has to be seen: it returns
   the file as an image block, one per call, with index taken from that post's images.
5. A post whose body hit max_post_chars reports truncated=true; read that post again with
   a larger cap rather than treating the cut text as the whole post.
6. get_user(username) for who wrote something; add include_summary=true for
   activity totals and their recent topics.

{_recovery_note(site)}
"""


def _recovery_note(site: Site) -> str:
    """Say what a challenge means here, because only one site can solve it locally."""
    if site.requires_clearance:
        return (
            "If a read fails with a Cloudflare challenge, the clearance expired: run\n"
            "`linuxdo-mcp doctor --refresh` in a desktop session once."
        )
    return (
        "This site needs no credential, so a Cloudflare challenge here means the edge stopped\n"
        "accepting the TLS fingerprint this transport impersonates. That is a server-side fix\n"
        "(raise curl_cffi, or change `impersonate` in sites.py); retrying will not clear it."
    )


def _session_note(site: Site) -> str:
    """Describe what this server holds for the site, which differs by transport."""
    if site.requires_clearance:
        return (
            "Shows whether a Cloudflare clearance is loaded, its fingerprint and age, and "
            "whether a browser refresh can run in this process. When it cannot, "
            "`browser_unavailable_reason` says why: no Chromium, no Playwright, or no "
            "DISPLAY — an MCP host may have stripped the display from the child environment, "
            "in which case run 'linuxdo-mcp doctor --refresh' from a desktop shell. It never "
            "returns the cookie."
        )
    return (
        f"{site.name} needs no credential: it answers anonymous JSON requests directly, and "
        "the transport only reproduces a browser TLS fingerprint. So mode is 'anonymous', "
        "there is no cookie to fingerprint, and there is no browser profile to refresh — "
        "browser_available describes this host, not a requirement. It never returns a secret."
    )


def _search_note(site: Site) -> str:
    """The half-sentence every listing tool uses to say where discovery starts."""
    if site.search:
        return (
            "Keyword search is available through the `search` tool; reach for it when the "
            "request names something, and for this tool when a filter is what you mean. "
        )
    return (
        f"{site.name} needs a login for full-text search, so this filter surface is the way "
        "in: `filter` reorders by likes, views, or replies and narrows by state and tag, "
        "with no keyword matching. "
    )


def _tag_note(site: Site) -> str:
    """The one paragraph about tag scale that differs between a huge and a tiny site."""
    if site.search:
        return (
            f"The site publishes about {site.tag_scale} tags, few enough to read in one page. "
            "`total` is what the forum sent, `matched` is what survived `query` and "
            "`min_count`, and `tags` is the first `limit` of that, most used first."
        )
    return (
        f"Tags are the closest anonymous substitute for search here. The band holds about "
        f"{site.tag_scale} of them and upstream order is not by popularity, so this sorts by "
        "count and trims: `total` is what the forum sent, `matched` is what survived `query` "
        "and `min_count`, and `tags` is the first `limit` of that."
    )


def _render(template: str, site: Site) -> str:
    """Fill a description template with the one site this process serves."""
    replacements = {
        "{site}": site.name,
        "{search_note}": _search_note(site),
        "{tag_note}": _tag_note(site),
        "{session_note}": _session_note(site),
        "{media_hosts}": ", ".join(site.media_hosts),
    }
    text = template
    for placeholder, value in replacements.items():
        text = text.replace(placeholder, value)
    return text


def _tool(
    mcp: MCPServer,
    site: Site,
    *,
    title: str,
    enabled: bool = True,
    **options: Any,
) -> Callable[[_F], _F]:
    """Register a tool whose description is its docstring, written for ``site``.

    The docstring stays the single source of the wording: it may say ``{site}``,
    ``{search_note}``, ``{tag_note}``, and ``{media_hosts}``, which are filled in
    here so the description and the request the tool builds cannot drift apart.
    A tool the site does not support is left unregistered and still importable.
    """

    def register(tool: _F) -> _F:
        if not enabled:
            return tool
        return mcp.tool(
            title=_render(title, site),
            description=_render(inspect.getdoc(tool) or "", site),
            **options,
        )(tool)

    return register


HTTP_LIMITS = httpx.Limits(max_connections=4, max_keepalive_connections=2)
HTTP_TIMEOUT = httpx.Timeout(30.0, connect=15.0)
# The curl_cffi transport takes one budget, so it mirrors the read timeout.
REQUEST_TIMEOUT = 30.0

READONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=True)

# A tag has to survive two carriers: `/tag/{tag}.json` in a path and `tag:{tag}`
# inside a filter query. Anything that could end a path segment, start another
# filter term, or smuggle one in percent-encoded is refused before a request is
# built.
_TAG_SLUG = re.compile(r"[^\s:/?#%]+")


@dataclass
class AppContext:
    http: Http
    session: Session


@asynccontextmanager
async def _open_transport(site: Site) -> AsyncIterator[TransportLike]:
    """Open the client this site needs, and nothing else.

    A site whose edge judges the TLS fingerprint gets ``curl_cffi`` because
    ``httpx`` cannot reproduce one; every other site keeps ``httpx``, which is
    what the Cloudflare clearance was obtained against.
    """
    if site.transport == "curl_cffi":
        async with open_curl_cffi() as session:
            yield CurlCffiTransport(session, impersonate=site.impersonate, timeout=REQUEST_TIMEOUT)
        return
    async with httpx.AsyncClient(
        headers=dict(DEFAULT_HEADERS),
        follow_redirects=False,
        timeout=HTTP_TIMEOUT,
        limits=HTTP_LIMITS,
    ) as client:
        yield HttpxTransport(client)


@asynccontextmanager
async def app_lifespan(server: MCPServer) -> AsyncIterator[AppContext]:
    session = Session(site=SITE)
    async with _open_transport(SITE) as transport:
        yield AppContext(http=Http(transport, session, site=SITE), session=session)


mcp = MCPServer(
    SITE.key,
    title=f"{SITE.name} Forum",
    description=f"Search and read {SITE.name} topics, posts, users, and categories.",
    version=__version__,
    instructions=_instructions(SITE),
    lifespan=app_lifespan,
)


def _app(ctx: Context[AppContext]) -> AppContext:
    return ctx.request_context.lifespan_context


def _as_tool_error(exc: BaseException) -> ToolError:
    return ToolError(describe_tool_error(exc))


@_tool(mcp, SITE, title="Browse {site} topics", annotations=READONLY)
async def browse_topics(
    ctx: Context[AppContext],
    sort: Annotated[
        Literal["latest", "top", "hot", "category", "tag", "filter"],
        Field(
            description=(
                "latest (newest), top (ranked inside period), hot (today's top score; same "
                "route and result as sort=top with period=daily), category (needs "
                "category_id), tag (needs tag), filter (needs order and optionally "
                "status/tag)."
            )
        ),
    ] = "latest",
    period: Annotated[
        Literal["daily", "weekly", "monthly", "quarterly", "yearly", "all"],
        Field(
            description=(
                "Ranking window for sort=top. Ignored by every other sort, including hot, "
                "which is pinned to daily."
            )
        ),
    ] = "weekly",
    category_id: Annotated[
        int | None,
        Field(ge=1, description="Category id from list_categories; required when sort=category."),
    ] = None,
    tag: Annotated[
        str | None,
        Field(
            max_length=100,
            description=(
                "Tag name from list_tags (ChatGPT, 公告); required when sort=tag, optional "
                "when sort=filter. ASCII slugs work too, but a Chinese tag's upstream slug "
                "(31-tag) does not route — pass the name."
            ),
        ),
    ] = None,
    order: Annotated[
        Literal["latest", "likes", "views", "posts"],
        Field(
            description=(
                "How sort=filter ranks its topics: newest, most liked, most viewed, or "
                "most replies. Also read by sort=category, where it ranks the whole "
                "category (that route ignores period). Ignored by the other sorts. Pinned "
                "topics keep their slots whatever this is, so skip them when ranking."
            )
        ),
    ] = "latest",
    status: Annotated[
        Literal["open", "closed", "archived"] | None,
        Field(description="Only read when sort=filter: restrict to one topic state."),
    ] = None,
    page: Annotated[
        int,
        Field(
            ge=0,
            description=("0-based page index. No upper bound: keep going until next_page is null."),
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=50,
            description=(
                "Keep only this many topics from the page. A page holds per_page topics "
                "upstream (30, or 50 for top/hot). Trimming reports `trimmed` and withdraws "
                "`next_page`, because a page cursor cannot resume mid-page; keep 50 when you "
                "plan to page."
            ),
        ),
    ] = 50,
) -> ListingPage:
    """List topics on {site} by recency, rank, category, tag, or filter.

    Use this to discover topic ids; pass one to get_topic for the actual posts.
    {search_note}`hot` is Discourse's daily score, not velocity, and is the same
    call as `top` with period=daily.

    To page, pass the previous page's `next_page` back as `page`; it is null on
    the last page. A page holds per_page topics (30, or 50 for top/hot), so leave
    `limit` at 50 while paging: a smaller `limit` trims the reply, reports how
    many it withheld in `trimmed`, and withholds `next_page`, because a page
    cursor cannot resume mid-page. Raise `limit` to read the withheld tail.
    """
    app = _app(ctx)
    _check_browse_args(sort, category_id, tag)
    # A tag passed to any other sort is ignored by the request that gets built, so
    # a 404 must not blame it.
    requested_tag = tag if sort in {"tag", "filter"} else None
    try:
        listing = await _browse(
            app,
            sort=sort,
            period=period,
            category_id=category_id,
            tag=tag,
            order=order,
            status=status,
            page=page,
        )
    except NotFoundError as exc:
        raise ToolError(_tag_not_found(requested_tag, exc)) from exc
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc
    return _trim(listing, limit)


def _tag_not_found(tag: str | None, exc: UpstreamError) -> str:
    """A 404 on a tag route is usually a display slug; point the caller at the name."""
    message = describe_tool_error(exc)
    if not tag:
        return message
    return (
        f"{message} If {tag!r} is a non-ASCII tag, its slug is display-only: "
        "pass the `name` from list_tags instead."
    )


async def _browse(
    app: AppContext,
    *,
    sort: str,
    period: str,
    category_id: int | None,
    tag: str | None,
    order: str,
    status: str | None,
    page: int,
) -> ListingPage:
    """Route one browse_topics call to the listing route that implements its sort."""
    if sort == "category" and category_id is not None:
        return await topics_mod.category(
            app.http,
            path=await _category_path(app, category_id),
            category_id=category_id,
            page=page,
            order=order,
        )
    if sort == "tag" and tag:
        return await topics_mod.by_tag(app.http, tag=tag, page=page)
    if sort == "filter":
        return await topics_mod.filter_topics(
            app.http, order=order, status=status, tag=tag, page=page
        )
    if sort == "hot":
        return await topics_mod.hot(app.http, page=page)
    if sort == "top":
        return await topics_mod.top(app.http, period=period, page=page)
    return await topics_mod.latest(app.http, page=page)


def _trim(listing: ListingPage, limit: int) -> ListingPage:
    """Cut the page to the caller's limit, or say how much was withheld.

    A Discourse cursor addresses whole pages, so the tail this trims has no
    cursor of its own. Handing back the upstream `next_page` anyway would page
    past that tail and lose it silently, so the cursor is withdrawn and the
    withheld count reported instead.
    """
    if len(listing.topics) <= limit:
        return listing
    return listing.model_copy(
        update={
            "topics": listing.topics[:limit],
            "more_topics_url": None,
            "next_page": None,
            "trimmed": len(listing.topics) - limit,
        }
    )


def _check_tag(tag: str) -> None:
    """A tag is one token: separators or whitespace would reach another route or term."""
    if not _TAG_SLUG.fullmatch(tag):
        raise ToolError(
            f"{tag!r} is not a tag slug: use the name from list_tags, without spaces, "
            "colons, slashes, or percent-encoding."
        )


def _check_browse_args(sort: str, category_id: int | None, tag: str | None) -> None:
    """Fail on a sort that is missing its argument, before any request is built."""
    if sort == "category" and category_id is None:
        raise ToolError(
            "browse_topics(sort='category') needs category_id; call list_categories first."
        )
    if sort == "tag" and not tag:
        raise ToolError("browse_topics(sort='tag') needs tag; call list_tags first.")
    if tag and sort in {"tag", "filter"}:
        _check_tag(tag)


async def _category_path(app: AppContext, category_id: int) -> str:
    """Resolve the slug path Discourse expects in the category route.

    A subcategory's route carries its parent's slug too
    (``/c/feedback/announcement/49.json``); a bare ``/c/announcement/49.json``
    only 301s. The catalog flattens both levels, so the parent is one lookup away.
    """
    catalog = await categories_mod.list_categories(app.http)
    by_id = {category.id: category for category in catalog.categories}
    category = by_id.get(category_id)
    if category is None:
        raise ToolError(f"Category {category_id} is not in /categories.json; call list_categories.")
    parent = by_id.get(category.parent_category_id) if category.parent_category_id else None
    return f"{parent.slug}/{category.slug}" if parent else category.slug


@_tool(mcp, SITE, title="Search {site} posts", annotations=READONLY, enabled=SITE.search)
async def search(
    ctx: Context[AppContext],
    term: Annotated[
        str,
        Field(
            min_length=1,
            max_length=200,
            description=(
                "Words to match, in the forum's own language. Discourse matches all of them; "
                "narrow with its operators when needed (in:title, after:2026-01-01, order:latest)."
            ),
        ),
    ],
    page: Annotated[
        int,
        Field(
            ge=0,
            description=(
                "0-based result page. Pass the previous response's next_page back as page, and "
                "stop when it is null; there is no upper bound, because only the site knows "
                "how many pages a term has."
            ),
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(
            ge=1,
            le=50,
            description=(
                "Keep only this many hits from the page; a page holds up to 50 upstream. "
                "Trimming withdraws `next_page`, because a page cursor cannot resume mid-page, "
                "and reports how many hits the page held before trimming in `total`. Keep 50 "
                "while paging, which is the default."
            ),
        ),
    ] = 50,
) -> SearchResults:
    """Search {site} posts by keyword and return where each hit lives.

    Each hit carries the post id, its topic id and post number, the matched
    excerpt as plain text, the author, and the topic title joined from the same
    response. Read the post with get_post(topic_id, post_id) or its topic with
    get_topic(topic_id); this tool never returns a whole thread on its own.

    Results are relevance-ordered upstream and a page holds up to 50. To page,
    pass the previous response's `next_page` back as `page`; it is null once a
    page comes back short or empty, which is where the results end.
    """
    app = _app(ctx)
    try:
        results = await search_mod.search(app.http, term, page=page)
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc
    return _trim_hits(results, limit)


def _trim_hits(results: SearchResults, limit: int) -> SearchResults:
    """Cut a search page to the caller's limit, or say how much was withheld.

    Same rule as :func:`_trim`: a Discourse page cursor addresses whole pages, so
    keeping it after cutting the tail would silently skip the withheld hits.
    """
    if len(results.hits) <= limit:
        return results
    return results.model_copy(
        update={
            "hits": results.hits[:limit],
            "next_page": None,
        }
    )


@_tool(mcp, SITE, title="List {site} categories", annotations=READONLY)
async def list_categories(ctx: Context[AppContext]) -> CategoryCatalog:
    """Return the forum's categories with ids and slugs.

    Call this first when a request names a Chinese category (开发调优): the slug
    cannot be derived from the display name. Cached for ten minutes.
    """
    app = _app(ctx)
    try:
        return await categories_mod.list_categories(app.http)
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc


@_tool(mcp, SITE, title="List {site} tags", annotations=READONLY)
async def list_tags(
    ctx: Context[AppContext],
    query: Annotated[
        str | None,
        Field(
            max_length=100,
            description=(
                "Case-insensitive substring of a tag's name or slug (chat, ai). Omit it "
                "to rank every tag by topic count."
            ),
        ),
    ] = None,
    min_count: Annotated[
        int,
        Field(
            ge=0,
            description=(
                "Drop tags that fewer than this many topics carry. Leave it at 0 on a small "
                "vocabulary; 10 is a reasonable floor when a site sends thousands of tags."
            ),
        ),
    ] = 0,
    limit: Annotated[
        int,
        Field(ge=1, le=1000, description="Return at most this many tags, most used first."),
    ] = 100,
) -> TagCatalog:
    """Return the tags ``/tags.json`` publishes, with topic counts.

    {tag_note}

    This band is what the forum lists, not every routable tag: a tag absent here
    can still work with browse_topics(tag=...), so treat a missing tag as
    unknown, not nonexistent. Pass a tag's `name` to browse_topics. Its `slug` is
    for display: an ASCII tag routes by either, but a Chinese tag's slug
    (31-tag) returns 404.
    """
    app = _app(ctx)
    try:
        return await categories_mod.list_tags(
            app.http, query=query, min_count=min_count, limit=limit
        )
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc


@_tool(mcp, SITE, title="Read one {site} post", annotations=READONLY)
async def get_post(
    ctx: Context[AppContext],
    topic_id: Annotated[int, Field(ge=1, description="Topic the post belongs to.")],
    post_id: Annotated[int, Field(ge=1, description="Post id from a topic read.")],
    include_raw: Annotated[
        bool,
        Field(
            description=(
                "Return Discourse's own Markdown instead of cooked HTML reduced to text. "
                "About half the characters and keeps tables and link targets; turn it off "
                "only if you want the simplified text."
            )
        ),
    ] = True,
    max_post_chars: Annotated[
        int,
        Field(
            ge=500,
            le=50_000,
            description=(
                "Cut the body at this many characters and set truncated when it was cut; "
                "raise it for one long post instead of reading a silently partial body."
            ),
        ),
    ] = posts_mod.DEFAULT_MAX_POST_CHARS,
) -> Post:
    """Read a single post as text.

    Prefer this over get_topic when the caller already knows the post id: it
    fetches one post instead of the topic's default window.

    `body` holds the author's Markdown, `images` the pictures the post embeds,
    and `truncated` says whether max_post_chars cut it.
    """
    app = _app(ctx)
    try:
        return await posts_mod.one(
            app.http, topic_id, post_id, include_raw=include_raw, max_chars=max_post_chars
        )
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc


@_tool(
    mcp,
    SITE,
    title="Fetch one image from a post on {site}",
    annotations=READONLY,
    structured_output=False,
)
async def get_post_image(
    ctx: Context[AppContext],
    topic_id: Annotated[int, Field(ge=1, description="Topic the post belongs to.")],
    post_id: Annotated[int, Field(ge=1, description="Post whose image you want.")],
    index: Annotated[
        int,
        Field(
            ge=0,
            le=50,
            description=(
                "0-based position in that post's `images` list, which get_post and get_topic "
                "already returned; the default is the first picture."
            ),
        ),
    ] = 0,
    size: Annotated[
        Literal["full", "thumb"],
        Field(
            description=(
                "full (the original file) or thumb (the downscaled render Discourse shows "
                "inline). A tall image has an unreadable thumb, so full is the default. When "
                "Discourse has no render, thumb returns the original and the note says so."
            )
        ),
    ] = "full",
    max_bytes: Annotated[
        int,
        Field(
            ge=32_000,
            le=8_000_000,
            description=(
                "Refuse an image larger than this and fall back to the render; lower it when "
                "the conversation has to stay small."
            ),
        ),
    ] = media_mod.DEFAULT_MAX_IMAGE_BYTES,
) -> list[TextContent | Image]:
    """Return one post image as an MCP image block, so it can be viewed directly.

    Read the post first: `images` there lists what this tool can fetch, in
    document order, emoji and avatars excluded. One image per call keeps a long
    topic from arriving as megabytes; ask again with another `index` for the rest.

    Only files on {media_hosts} are fetched, so nothing else a post links to is
    ever requested. An original larger than `max_bytes` comes back as its
    downscaled render, and the text line says so.
    """
    app = _app(ctx)
    try:
        found = await media_mod.fetch(
            app.http,
            topic_id,
            post_id,
            index=index,
            size=size,
            max_bytes=max_bytes,
        )
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc
    return [
        TextContent(type="text", text=found.note()),
        Image(data=found.data, format=found.mime_type.removeprefix("image/")),
    ]


@_tool(mcp, SITE, title="Read a {site} topic", annotations=READONLY)
async def get_topic(
    ctx: Context[AppContext],
    topic_id: Annotated[int, Field(ge=1, description="Topic id from browse_topics.")],
    post_ids: Annotated[
        list[int] | None,
        Field(
            description=(
                "Specific post ids to read instead of the default first window. "
                "Take them from a previous get_topic stream or a post URL."
            )
        ),
    ] = None,
    post_number: Annotated[
        int | None,
        Field(
            ge=1,
            description=(
                "Read the window containing this post number (楼号). Pass the previous "
                "read's next_post_number to walk a long topic forward."
            ),
        ),
    ] = None,
    include_raw: Annotated[
        bool,
        Field(
            description=(
                "Return Discourse's own Markdown instead of cooked HTML reduced to text. "
                "About half the characters and keeps tables and link targets; turn it off "
                "only if you want the simplified text."
            )
        ),
    ] = True,
    max_post_chars: Annotated[
        int,
        Field(
            ge=500,
            le=50_000,
            description=(
                "Cut each body at this many characters and set that post's truncated when "
                "it was cut. The cap is per post, not per window."
            ),
        ),
    ] = posts_mod.DEFAULT_MAX_POST_CHARS,
) -> Topic:
    """Read one topic with its posts as text.

    Returns the header plus one window of posts. To read the rest of a long
    topic, pass next_post_number back as post_number; it is null once the window
    reaches the last post. Windows overlap rather than skip, so a caller may see
    a few posts twice.

    post_ids and post_number are two ways to name the same window: ids are exact,
    a post number gets whichever window contains it. For a single known post,
    prefer get_post: it makes one request instead of a header plus a window.

    Each post carries `images` in document order, and `truncated` when its body
    hit max_post_chars.
    """
    _check_topic_window(post_ids, post_number)
    app = _app(ctx)
    try:
        return await topics_mod.topic(
            app.http,
            topic_id,
            post_ids=post_ids,
            post_number=post_number,
            include_raw=include_raw,
            max_chars=max_post_chars,
        )
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc


def _check_topic_window(post_ids: list[int] | None, post_number: int | None) -> None:
    """get_topic takes exact ids or a position, never both."""
    if post_ids and post_number is not None:
        raise ToolError(
            "get_topic takes post_ids or post_number, not both: use post_ids for exact "
            "posts, or post_number to read a window by position."
        )


@_tool(mcp, SITE, title="Read a {site} user", annotations=READONLY)
async def get_user(
    ctx: Context[AppContext],
    username: Annotated[
        str,
        Field(min_length=1, max_length=64, description="Login name, not the display name."),
    ],
    include_summary: Annotated[
        bool,
        Field(
            description=(
                "Also fetch activity totals and the user's recent topics. Costs a second "
                "upstream call; skip it when only the profile matters."
            )
        ),
    ] = False,
) -> User:
    """Read one user's profile, optionally with their activity totals.

    Use this to judge who wrote a post; use get_topic for the posts themselves.
    Anonymous reads see public profiles only, and trust-level gated fields can be
    absent — an absent number means "not returned", never zero.
    """
    app = _app(ctx)
    try:
        return await users_mod.get(app.http, username, include_summary=include_summary)
    except UpstreamError as exc:
        raise _as_tool_error(exc) from exc


@_tool(mcp, SITE, title="Report the {site} session", annotations=READONLY)
def session_status(ctx: Context[AppContext]) -> SessionStatus:
    """Report how this server currently reaches {site}.

    {session_note}
    """
    return _app(ctx).session.status()


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(prog="linuxdo-mcp")
    parser.add_argument(
        "--transport",
        choices=("stdio", "streamable-http"),
        default="stdio",
        help="MCP transport. stdio for local hosts; streamable-http for remote deploy.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for HTTP transports.")
    parser.add_argument("--port", type=int, default=8000, help="Bind port for HTTP transports.")
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        metavar="HOST[:PORT]",
        help="Allowed incoming Host header for Streamable HTTP. Repeat for each trusted host.",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        metavar="ORIGIN",
        help="Allowed browser Origin for streamable HTTP. Repeat for each trusted origin.",
    )
    sub = parser.add_subparsers(dest="command")
    doctor = sub.add_parser("doctor", help=f"Inspect the {SITE.name} connection.")
    doctor.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Open the browser once and replace the stored clearance."
            if SITE.requires_clearance
            else f"{SITE.name} needs no clearance; this flag does nothing here."
        ),
    )
    args = parser.parse_args(argv)

    if args.command == "doctor":
        # A doctor that printed FAILED but exited 0 would pass silently in a script.
        if not asyncio.run(_doctor(refresh=args.refresh)):
            raise SystemExit(1)
        return

    if args.transport == "stdio":
        mcp.run()
    elif args.transport == "streamable-http":
        local_bind = args.host in {"127.0.0.1", "localhost", "::1"}
        if not local_bind and not args.allowed_host:
            parser.error("--allowed-host is required when --host is not a loopback address")
        if not local_bind and not args.allowed_origin:
            parser.error("--allowed-origin is required when --host is not a loopback address")
        default_hosts = {
            "127.0.0.1": [f"127.0.0.1:{args.port}", f"localhost:{args.port}"],
            "localhost": [f"localhost:{args.port}", f"127.0.0.1:{args.port}"],
            "::1": [f"[::1]:{args.port}"],
        }
        default_origins = {
            "127.0.0.1": [f"http://127.0.0.1:{args.port}", f"http://localhost:{args.port}"],
            "localhost": [f"http://localhost:{args.port}", f"http://127.0.0.1:{args.port}"],
            "::1": [f"http://[::1]:{args.port}"],
        }
        mcp.run(
            transport=args.transport,
            host=args.host,
            port=args.port,
            transport_security=TransportSecuritySettings(
                allowed_hosts=args.allowed_host or default_hosts[args.host],
                allowed_origins=args.allowed_origin or default_origins[args.host],
            ),
        )


async def _doctor(*, refresh: bool) -> bool:
    """Report how this process reaches the site; False means it could not verify it."""
    session = Session(site=SITE)
    if refresh and SITE.requires_clearance:
        print("opening a browser to solve the Cloudflare challenge…")
        try:
            await session.refresh()
        except UpstreamError as exc:
            print(f"refresh: FAILED — {describe_error(exc)}")
            return False
    elif refresh:
        print(f"{SITE.name} needs no clearance; nothing to refresh.")
    status = session.status()
    print(json.dumps(status.model_dump(), indent=2, ensure_ascii=False))
    if SITE.requires_clearance and status.mode != "cleared":
        return False
    return await _probe(session)


async def _probe(session: Session) -> bool:
    """Request one page and, where the site has search, one search; report each."""
    try:
        async with _open_transport(SITE) as transport:
            http = Http(transport, session, site=SITE)
            try:
                page = await topics_mod.latest(http)
            except UpstreamError as exc:
                print(f"edge probe: FAILED — {describe_error(exc)}")
                if SITE.requires_clearance:
                    print("Run 'linuxdo-mcp doctor --refresh' to solve the challenge again.")
                return False
            print(f"edge probe: OK — /latest.json returned {len(page.topics)} topics")
            if not SITE.search:
                return True
            try:
                results = await search_mod.search(http, "test")
            except UpstreamError as exc:
                print(f"search probe: FAILED — {describe_error(exc)}")
                return False
    except TransportError as exc:
        # A client that cannot even be created (curl_cffi absent) is exactly what
        # this command exists to report, so it must not escape as a traceback.
        print(f"transport: FAILED — {describe_error(exc)}")
        return False
    print(f"search probe: OK — /search.json returned {len(results.hits)} posts")
    return True
