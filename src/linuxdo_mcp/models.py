"""Every model that crosses the MCP boundary, plus the field each one promises.

A field is present here only when upstream actually sends it; an absent upstream
value is ``None`` (or an empty list) with a description saying so, never a derived
number that a caller could mistake for data.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class SessionStatus(BaseModel):
    """What this process currently is to the configured forum, never the credential."""

    site: str = Field(description="Site key this process was started for (linuxdo, idcflare).")
    base_url: str = Field(description="Origin every request is built from.")
    transport: str = Field(
        description=(
            "How requests are sent: 'httpx' plus a Cloudflare clearance for a site that "
            "challenges anonymous callers, or 'curl_cffi' reproducing a browser TLS "
            "fingerprint for a site that judges it."
        )
    )
    mode: Literal["missing", "anonymous", "cleared"] = Field(
        description=(
            "cleared when a clearance cookie is loaded and usable, anonymous when the site "
            "needs no credential at all, missing when it needs one and none is stored."
        )
    )
    cookie_fingerprint: str = Field(
        description="First 4 characters and length of the clearance cookie, never its value."
    )
    acquired_at: str | None = Field(
        default=None, description="ISO 8601 timestamp of the browser run that obtained it."
    )
    age_seconds: float | None = Field(
        default=None, description="Whole seconds since that run; null when no cookie is stored."
    )
    age: str | None = Field(
        default=None,
        description="The same age as a short duration (3h32m); null when no cookie is stored.",
    )
    stale: bool = Field(
        default=False,
        description=(
            "True when the stored clearance is older than 30 days, or was stored without a "
            "timestamp. Reads may still work; the transport keeps replaying it until the "
            "forum actually challenges, then refreshes."
        ),
    )
    browser_available: bool = Field(
        description=(
            "Whether a browser refresh can run in this process right now. False is normal "
            "under an MCP host that spawns the server with a filtered environment, and it is "
            "meaningless for a site that needs no clearance."
        )
    )
    browser_unavailable_reason: str | None = Field(
        default=None,
        description=(
            "Why the refresh cannot run: no Chromium binary, the optional Playwright extra "
            "is missing, or this process has no DISPLAY/WAYLAND_DISPLAY because an MCP host "
            "stripped it. Null when browser_available is true."
        ),
    )
    profile_dir: str | None = Field(
        default=None,
        description=(
            "Persistent browser profile the clearance came from, home-relative "
            "(~/.cache/...); null when the site needs no browser at all."
        ),
    )
    last_challenge: str | None = Field(
        default=None, description="Last challenge timestamp, when the forum blocked a call."
    )


class TopicSummary(BaseModel):
    """One row from a Discourse topic listing."""

    id: int = Field(description="Topic id; pass it to get_topic.")
    title: str = Field(description="Topic title, as Discourse stores it.")
    slug: str = Field(
        description=(
            "URL slug. Forum titles are almost always Chinese, so Discourse falls back "
            "to the literal 'topic'; build links from id instead of slug."
        )
    )
    category_id: int | None = Field(default=None, description="Discourse category id.")
    posts_count: int | None = Field(
        default=None,
        description=(
            "Reply count including the original post; null when Discourse omitted it. A "
            "summary card can be sparser than a listing row."
        ),
    )
    reply_count: int | None = Field(
        default=None,
        description=(
            "Posts written as a direct reply to another post. A post that answers the topic "
            "as a whole is not counted, so this is not posts_count minus one. Null means "
            "Discourse did not send it for this listing; it is not zero."
        ),
    )
    pinned: bool = Field(
        default=False,
        description=(
            "True when Discourse pins the topic to the top of a listing. Pinned topics "
            "keep their slot regardless of the requested order, so skip them when ranking "
            "by likes, views, or replies."
        ),
    )
    views: int | None = Field(
        default=None,
        description=(
            "View counter reported by Discourse. Null means the field was absent, not that "
            "nobody has read the topic."
        ),
    )
    like_count: int | None = Field(
        default=None,
        description="Likes on the original post; null when Discourse omitted it.",
    )
    created_at: str = Field(description="ISO 8601 creation timestamp, unchanged from Discourse.")
    last_posted_at: str | None = Field(
        default=None, description="ISO 8601 last activity; null when Discourse omitted it."
    )
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "Tag names, in upstream order; pass one to browse_topics(tag=...) or "
            "sort=filter. Empty means the topic carries no tags."
        ),
    )


class ListingPage(BaseModel):
    """A page of topics plus the cursor for the next one."""

    topics: list[TopicSummary] = Field(description="Topics on this page, in upstream order.")
    more_topics_url: str | None = Field(
        default=None,
        description="Upstream cursor path as Discourse sends it; null on the last page.",
    )
    next_page: int | None = Field(
        default=None,
        description=(
            "The page index to pass back as `page` for the next window; null on the last page."
        ),
    )
    per_page: int | None = Field(
        default=None,
        description=(
            "How many topics Discourse puts on a page for this sort. A `limit` you passed "
            "trims `topics` below this and withdraws `next_page`; see `trimmed`."
        ),
    )
    trimmed: int = Field(
        default=0,
        description=(
            "Topics `limit` cut from this page. Non-zero means the page held more and "
            "`next_page` was withheld, because a page cursor cannot resume mid-page: raise "
            "`limit` to read them. Zero on an untrimmed page."
        ),
    )


class Category(BaseModel):
    """One Discourse category: the id and slug every other call needs."""

    id: int = Field(description="Category id; pass it to browse_topics(category_id=).")
    name: str = Field(description="Display name, usually Chinese on this forum (开发调优).")
    slug: str = Field(description="URL slug; may not match the display name.")
    description: str = Field(default="", description="Plain-text category description.")
    color: str | None = Field(default=None, description="Accent colour as #rrggbb.")
    text_color: str | None = Field(default=None, description="Text colour as #rrggbb.")
    topic_count: int = Field(default=0, description="Topics visible in this category.")
    post_count: int | None = Field(default=None, description="Posts visible in this category.")
    position: int | None = Field(default=None, description="Upstream display order.")
    read_restricted: bool = Field(
        default=False, description="True when reading needs a logged-in account."
    )
    parent_category_id: int | None = Field(
        default=None,
        description=(
            "Parent category id for a subcategory; null for a top-level category. The catalog "
            "lists both levels, so a topic's category_id always resolves here."
        ),
    )


class CategoryCatalog(BaseModel):
    """Every category visible to an anonymous reader."""

    categories: list[Category] = Field(
        description="Top-level categories and their subcategories, in upstream display order."
    )
    total: int = Field(description="How many categories the upstream listing held, both levels.")


class TagInfo(BaseModel):
    """One tag, usable as browse_topics(tag=...)."""

    name: str = Field(
        description="Tag name as written (ChatGPT, 开源). Pass this to browse_topics."
    )
    slug: str = Field(
        description=(
            "Upstream slug for display only. ASCII tags route by slug, but a Chinese tag's "
            "slug is {id}-tag and 404s; pass name instead."
        )
    )
    count: int = Field(default=0, description="Topics carrying this tag.")
    description: str = Field(default="", description="Plain-text tag description.")


class TagCatalog(BaseModel):
    """Tags narrowed to what the caller asked for, most-used first."""

    tags: list[TagInfo] = Field(
        description="Tags sorted by descending topic count, then slug; trimmed to `limit`."
    )
    total: int = Field(
        description=(
            "Every tag `/tags.json` published before `query` and `min_count` were applied. "
            "That list is not every routable tag, so a tag missing here may still work with "
            "browse_topics(tag=...)."
        )
    )
    matched: int = Field(
        description=(
            "Tags that survived `query` and `min_count`; larger than len(tags) means `limit` "
            "cut the list and you can raise it."
        )
    )


class PostImage(BaseModel):
    """One image a post embeds, with the two URLs Discourse serves for it."""

    url: str = Field(
        description=(
            "Full-size image URL: the lightbox target when the post wraps the image in one, "
            "otherwise the image itself."
        )
    )
    thumb_url: str | None = Field(
        default=None,
        description=(
            "The smaller file Discourse rendered inline; null when the forum served no render, "
            "in which case get_post_image(size='thumb') returns the original and says so."
        ),
    )
    alt: str = Field(
        default="", description="Alt text as written; Discourse rarely sets a useful one."
    )


class Post(BaseModel):
    """One post inside a topic, as text a caller can read and quote."""

    id: int = Field(description="Post id; pass it to get_post.")
    post_number: int | None = Field(
        default=None,
        description=(
            "1-based position in the topic; null when Discourse omitted it. Deleted posts "
            "leave gaps, so a window's numbers need not be contiguous."
        ),
    )
    username: str = Field(description="Author username.")
    created_at: str = Field(description="ISO 8601 creation timestamp.")
    action_code: str | None = Field(
        default=None,
        description=(
            "Discourse's code for a small action post, e.g. pinned_globally.enabled or "
            "closed.enabled. Such a post records what the system did and has an empty body; "
            "null on a post a person wrote."
        ),
    )
    body: str = Field(
        description=(
            "Post body as Markdown. Discourse's own raw text when requested and returned, "
            "otherwise cooked HTML reduced to text. Empty for a small action post, which "
            "carries its meaning in `action_code`. BBCode quotes are rewritten as "
            "Markdown blockquotes, upload:// image short links are replaced with the "
            "CDN URLs in `images` when the counts line up, and Discourse's |WxH image "
            "size suffix is dropped from alt text."
        )
    )
    truncated: bool = Field(
        default=False,
        description=(
            "True when body was cut at max_post_chars. Read it again with a larger cap "
            "to see the rest; nothing else reports the cut."
        ),
    )
    images: list[PostImage] = Field(
        default_factory=list,
        description=(
            "Images in document order, indexed 0..n-1 as get_post_image takes them; emoji "
            "and avatars are excluded because they are decoration."
        ),
    )


class UserSummary(BaseModel):
    """Aggregate activity from ``/u/{username}/summary.json``."""

    topic_count: int | None = Field(default=None, description="Topics the user created.")
    post_count: int | None = Field(default=None, description="Posts the user wrote.")
    likes_given: int | None = Field(default=None, description="Likes the user handed out.")
    likes_received: int | None = Field(default=None, description="Likes the user received.")
    days_visited: int | None = Field(default=None, description="Distinct days with a visit.")
    time_read_seconds: int | None = Field(
        default=None, description="Total reading time in seconds, as Discourse counts it."
    )
    posts_read_count: int | None = Field(default=None, description="Posts the user read.")
    topics_entered: int | None = Field(default=None, description="Topics the user opened.")
    solved_count: int | None = Field(
        default=None, description="Accepted answers, when the forum has that plugin."
    )


class User(BaseModel):
    """A forum profile, plus its activity bucket when the caller asked for it."""

    id: int = Field(description="User id.")
    username: str = Field(description="Login name; the key for every user route.")
    name: str = Field(default="", description="Display name, often Chinese on this forum.")
    title: str | None = Field(default=None, description="Profile title, when the user set one.")
    trust_level: int | None = Field(default=None, description="Discourse trust level, 0 to 4.")
    created_at: str = Field(description="ISO 8601 account creation timestamp.")
    last_seen_at: str | None = Field(default=None, description="ISO 8601 last visit.")
    badge_count: int | None = Field(default=None, description="Badges the user earned.")
    profile_view_count: int | None = Field(default=None, description="Profile page views.")
    bio_excerpt: str = Field(default="", description="Short bio, plain text.")
    time_read_seconds: int | None = Field(
        default=None, description="Reading time in seconds, as Discourse counts it."
    )
    summary: UserSummary | None = Field(
        default=None, description="Activity totals; null unless include_summary was requested."
    )
    recent_topics: list[TopicSummary] | None = Field(
        default=None,
        description=(
            "Topics the user created, newest first; summary call only. These cards are "
            "sparser than a browse_topics row: views, reply_count, and last_posted_at are "
            "normally absent (null), not zero."
        ),
    )


class Topic(BaseModel):
    """A topic header plus the posts embedded in this response."""

    id: int = Field(description="Topic id.")
    title: str = Field(description="Topic title.")
    slug: str = Field(
        description=(
            "URL slug. Forum titles are almost always Chinese, so Discourse falls back "
            "to the literal 'topic'; build links from id instead of slug."
        )
    )
    category_id: int | None = Field(default=None, description="Discourse category id.")
    tags: list[str] = Field(
        default_factory=list,
        description=(
            "Tag names, in upstream order; pass one to browse_topics(tag=...) or "
            "sort=filter. Empty means the topic carries no tags."
        ),
    )
    posts_count: int | None = Field(
        default=None,
        description=(
            "Total posts in the topic; null when the payload omitted it. Deleted posts leave "
            "holes, so this can be lower than highest_post_number."
        ),
    )
    highest_post_number: int | None = Field(
        default=None,
        description=(
            "Highest post number (楼号) in the topic. Deleted posts leave holes, so this "
            "exceeds the visible post count; it is the real end of the walk, while "
            "next_post_number is the cursor short of it."
        ),
    )
    created_at: str = Field(description="ISO 8601 creation timestamp.")
    chunk_size: int = Field(description="How many posts this response embedded.")
    stream_length: int | None = Field(
        default=None,
        description=(
            "Post ids in the topic's full stream, including slots for deleted posts; it can "
            "differ from posts_count by a few. Compare with highest_post_number, not this, "
            "to tell whether more calls remain. For a summary or author read this is the "
            "length of that view's stream, not of the whole topic. Null when the response "
            "carried no stream."
        ),
    )
    view: Literal["all", "summary", "author"] = Field(
        default="all",
        description=(
            "Which part of the topic this response is: the whole topic, Discourse's summary "
            "(the original post plus its most notable replies), or one author's posts. It "
            "explains the counts above and why next_post_number is null."
        ),
    )
    posts: list[Post] = Field(description="Embedded posts, in topic order.")
    next_post_number: int | None = Field(
        default=None,
        description=(
            "Pass back as `post_number` to read the window after these posts; null when "
            "this window reaches the last post. For a `post_ids` read it is derived from "
            "the highest requested post number, so it continues by position, not by id. "
            "A summary read stops at the end of the summary, not of the topic, and an "
            "author read is always null: that view answers with the author's posts in "
            "one response and ignores the cursor."
        ),
    )


class SearchHit(BaseModel):
    """One post a keyword search matched, with where it lives."""

    post_id: int = Field(description="Post id; pass it to get_post together with topic_id.")
    topic_id: int | None = Field(
        default=None,
        description=(
            "Topic the post belongs to; pass it to get_topic. Null when the payload omitted "
            "it, which also means there is no title to join and the hit cannot be read."
        ),
    )
    post_number: int | None = Field(
        default=None, description="Position in that topic, when the result carried it."
    )
    topic_title: str | None = Field(
        default=None,
        description=(
            "Title of the topic the post belongs to, joined from the same response; null when "
            "the payload listed a post whose topic is not readable anonymously."
        ),
    )
    blurb: str = Field(
        description=(
            "The excerpt Discourse matched, as plain text: search highlighting and any other "
            "inline markup are stripped, so it is safe to quote as-is. An image at the start "
            "of the matched post contributes its alt text (usually 'image') to the blurb."
        )
    )
    username: str = Field(description="Author username.")
    created_at: str | None = Field(default=None, description="ISO 8601 creation timestamp.")
    like_count: int | None = Field(
        default=None, description="Likes on the post; null when Discourse omitted it."
    )


class SearchResults(BaseModel):
    """One page of keyword results, plus the cursor for the next one."""

    term: str = Field(description="The query as it was sent upstream.")
    hits: list[SearchHit] = Field(description="Matched posts, in upstream relevance order.")
    total: int = Field(
        description="How many posts this page carried before `limit` trimmed it. Larger than "
        "len(hits) means a limit cut the page, not that the search ended."
    )
    next_page: int | None = Field(
        default=None,
        description=(
            "Pass back as `page` to read the next window. Null when the page was not "
            "full or held no hits, which is how the results end; an exactly-full last "
            "page costs one empty request rather than a cursor that never ends."
        ),
    )
