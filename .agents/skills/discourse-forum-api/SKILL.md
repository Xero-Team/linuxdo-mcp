---
name: discourse-forum-api
description: >-
  Use when you need a specific Discourse endpoint or JSON field for
  linuxdo-mcp: listing topics (/latest.json, /top.json, /c/, /tag/), reading a
  topic and its post windows (/t/{id}.json, post_ids[], post_stream.stream),
  search (/search.json), users (/u/{username}.json, /summary.json), categories
  and site config, pagination via more_topics_url, or the shape of a captured
  payload for a test fixture. Skip when the question is about Cloudflare,
  credentials, or MCP tool design.
license: MIT
compatibility: opencode
metadata:
  prompt-language: English
  user-language: Simplified Chinese
  verified-against: try.discourse.org on 2026-12-01
---

# Discourse data model for linux.do

linux.do runs Discourse, so its JSON is Discourse's JSON. Read this reference
instead of guessing a field name, and when a field is missing, probe the public
sandbox first, then linux.do.

Measured on linux.do 2026-12-01 (recorded in `README.md`): `GET /latest.json`
returns `403`, `cf-mitigated: challenge`, and an interstitial body titled
`Just a moment...`. That is the transport's problem, not a missing endpoint —
see [linuxdo-transport](../linuxdo-transport/SKILL.md).

## Locked

- Endpoints are read over `/…json` paths, not the HTML routes.
- Public sandbox for shape discovery: `https://try.discourse.org` (resets daily,
  serves the same code paths). linux.do for behavior that the sandbox cannot show
  (its real categories, trust levels, and rate limits).
- Only the fields listed in [references/endpoints.md](references/endpoints.md)
  have been verified. Anything else is unverified and must be probed before use.
- Discourse HTML (`cooked`), never trust it: convert through one helper.
- Do not derive engagement numbers. `like_count`, `views`, `posts_count`,
  `reply_count` come from upstream; if absent, the answer is "not returned",
  not a computation.

## Endpoint map

| Need | Route | Auth | Notes |
| --- | --- | --- | --- |
| newest topics | `GET /latest.json?page=N` | no | also `?no_definitions=true` |
| top topics | `GET /top.json?period=weekly` | no | `daily\|weekly\|monthly\|quarterly\|yearly\|all` |
| category topics | `GET /c/{slug}/{id}.json` | no | gives `topic_list` |
| tag topics | `GET /tag/{tag}.json` | no | 404 when the tag does not exist |
| categories | `GET /categories.json` | no | `category_list.categories[]` |
| topic site config | `GET /site.json` | no | large; cache and trim |
| about / staff | `GET /about.json` | no | |
| topic | `GET /t/{id}.json` | maybe | private topics need a session |
| post window | `GET /t/{id}/posts.json?post_ids[]=…` | maybe | the reliable way to fetch older posts |
| search | `GET /search.json?q=…` | no | `q` supports `#category`, `@user`, `tag:`, `order:` |
| user profile | `GET /u/{username}.json` | no | |
| user summary | `GET /u/{username}/summary.json` | no | |
| notifications | `GET /notifications.json` | yes | 403 without a session |
| bookmarks | `GET /u/{username}/bookmarks.json` | yes | own user only |
| CSRF for writes | `GET /session/csrf.json` | yes | send as `X-CSRF-Token` |

## Payload families

Four shapes cover almost everything:

1. **Listing** — `{users, topic_list: {topics[], more_topics_url, per_page, top_tags}}`.
   Shared by `latest`, `top`, `c`, `tag`.
2. **Topic** — `{id, title, slug, category_id, tags, posts_count, details{…},
   post_stream: {posts[], stream[]}, chunk_size}`.
3. **Search** — `{posts[], topics[], users[], categories[], tags[], groups[],
   grouped_search_result{…}}`. `posts` are post hits with a `blurb`; `topics`
   are topic hits.
4. **User** — flat profile fields; `summary.json` adds activity buckets.

Pagination differs by family and that is the trap:

- Listing: follow `more_topics_url` (e.g. `/latest?no_definitions=true&page=1`) or
  send `page`. `page=0` is the first page.
- Topic: `post_stream.stream` holds **every** post id in order; the response
  only embeds the first `chunk_size`. Fetch the rest with
  `?post_ids[]=<id>&post_ids[]=<id>` on `/t/{id}.json` or `/t/{id}/posts.json`.
  Do **not** use `?page=` on the topic route — it redirects, and the server
  refuses redirects instead of following them.
- Search: `page` is 1-based and `0` aliases `1` (verified 2026-12-03 on
  idcflare, discuss.python.org, and meta.discourse.org: `page=0` and `page=1`
  return the same first 50 rows, `page=2` the next 50). `more_posts` is null on
  current Discourse; `more_full_page_results` is what says a page may continue.
  The server shifts its 0-based cursor and derives `next_page` from a full page.

## Category and tag reality on linux.do

linux.do's categories are Chinese-named, and the slug is not the display name
(`开发调优`, `资源荟萃`, `前沿快讯`, `搞七捻三`, `运营反馈`, and others). Never
hardcode either the id or the slug: resolve a user's Chinese name against the
catalog `list_categories` returns (`/categories.json`, flattened across both
levels and cached ten minutes) rather than reading the fixture.

Trust levels gate visibility and rate limits, so a route that works for a
logged-in user can `403`/`404` for this anonymous server. Report that as "this
route needs a login" (`AuthRequiredError`) rather than "not found" when the id is
well-formed.

## Text extraction

`cooked` is HTML with Discourse-specific markup: `div.lightbox-wrapper`,
`img` with `data-src`, `aside.quote` for quotes, oneboxes for links,
`span.hashtag` for categories. `discourse/html.py::to_text` already implements
the order below; extend that helper rather than parsing `cooked` anywhere else.

1. remove scripts/styles/svg/`noscript`/`button`;
2. convert `aside.quote` to a blockquote block with the quoted author;
3. unwrap `div.lightbox-wrapper` to its `<a href>`;
4. keep images as `![alt](url)` with `src` or `data-src`;
5. keep links as `[label](href)` and turn `<br>` into a newline;
6. collapse runs of blank lines.

Mention graph, reactions, and polls are separate structures (`mentioned_users`,
`reactions`, `polls`); do not flatten them into body text.

## Rate limits and cacheability

Implemented today: listings cached 60 s (`CACHE_TTL`, 64 entries), topic reads
`ttl=0`, the category catalog and the tag band 600 s (`CATEGORIES_TTL` /
`TAGS_TTL` in `discourse/categories.py`), search 60 s. A category *listing* is a
live page and keeps the 60 s listing cache, not the catalog's 600 s: a new topic
must not stay invisible for ten minutes. There is no authenticated route, so no
per-credential cache question exists yet.
Discourse returns 429 on overrun; `http.py` turns it into `RateLimitedError`
carrying `Retry-After` (default 20 s) and never retries it inline.

## References

- [references/endpoints.md](references/endpoints.md) — verified keys per
  endpoint, captured with dates, plus the probe commands used to capture them.
