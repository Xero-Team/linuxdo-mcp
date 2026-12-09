# Verified Discourse payload shapes

Captured 2026-12-01 against `https://try.discourse.org` with
`Accept: application/json`. The sandbox runs the same Discourse code as
linux.do, so keys transfer; linux.do's values, categories, and visibility rules
do not. Re-probe rather than extend by analogy.

Probe commands:

```bash
curl -sS 'https://try.discourse.org/latest.json' -H 'Accept: application/json' | jq 'keys'
curl -sS 'https://try.discourse.org/t/57.json' -H 'Accept: application/json' | jq 'keys'
curl -sS 'https://try.discourse.org/search.json?q=welcome' -H 'Accept: application/json' | jq 'keys'
```

## `/latest.json`

```text
top keys: flair_groups, primary_groups, topic_list, users
topic_list keys: can_create_topic, filter, more_topics_url, per_page, top_tags, topics
more_topics_url: "/latest?no_definitions=true&page=1"
```

Topic summary keys (verified):

```text
archetype, archived, bookmarked, bumped, bumped_at, can_vote, category_id,
closed, created_at, excerpt, fancy_title, featured_link, has_accepted_answer,
has_summary, highest_post_number, id, image_url, is_hot, last_posted_at,
last_poster_username, like_count, liked, op_like_count, pinned, pinned_globally,
posters, posts_count, reply_count, slug, tags, tags_descriptions, title,
unpinned, unseen, views, visible
```

Sample values, useful for fixtures:

```json
{"id": 57, "title": "Welcome to our demo!", "slug": "welcome-to-our-demo",
 "posts_count": 1, "reply_count": 9, "views": 661, "like_count": 2,
 "category_id": 1, "created_at": "2024-04-11T20:26:25.977Z",
 "last_posted_at": "2024-04-11T20:26:26.278Z", "pinned": true, "closed": false,
 "tags": [], "excerpt": "Welcome to our demonstration sandbox! …"}
```

`users[]` is a side table of participants (`id`, `username`, `name`,
`avatar_template`, `admin`, `trust_level`). Do not merge it into topics; emit
`username` only.

### Paging any listing route

Verified 2026-12-01 on all four listing shapes:

```text
/latest.json?page=0              -> 30 topics, more_topics_url=/latest?no_definitions=true&page=1
/latest.json?page=1              -> 30 topics, next cursor page=2, zero overlap with page 0
/c/develop/4.json?page=0         -> 30 topics, more_topics_url=/c/develop/4?page=1
/top.json?period=weekly&page=0   -> 50 topics, more_topics_url=/top?page=1&per_page=50&period=weekly
/tag/ssl.json?page=0             -> 23 topics, more_topics_url=null (fits on one page)
/latest.json?page=9999           -> 400 {"errors":["您为请求提供了无效参数：page"],
                                          "error_type":"invalid_parameters"}
```

`page` is the one cursor every route accepts; `page=0` and omitting it are the
same page. A caller must read the cursor rather than assume a fixed offset,
because the page width differs by route. The cursor `more_topics_url` is an HTML
path (`/latest?no_definitions=true&page=1`), not a JSON path: extract its `page`
value instead of requesting it. Discourse answers 200 with an empty `topics` list
past the end of a short listing, but rejects a very large page with 400
`invalid_parameters`.

Page width, verified 2026-12-09 on linux.do with `per_page=50`:

```text
/latest.json?per_page=50            -> 50 topics, per_page 50
/latest.json?page=2&per_page=50     -> 50 topics, cursor still present
/c/develop/4.json?per_page=50       -> 50 topics
/top.json?period=weekly&per_page=50 -> 50 topics
/hot.json?per_page=50               -> 50 topics
/filter.json?q=order:latest&per_page=50 -> 30 topics (IGNORED)
/tag/chatgpt.json?per_page=50           -> 30 topics (IGNORED)
```

So `latest`, `/c/`, `top` and `hot` honour the parameter and `filter` and `tag`
do not — the difference the server's `limit` description quotes. Without it the
default is 30 on every route (`top` was measured at 50 on the same day, but 30 is
what the others send, so always read `topic_list.per_page` instead of assuming).

## `/top.json?period=…`

Same envelope as `latest`. `period` accepts `daily`, `weekly`, `monthly`,
`quarterly`, `yearly`, `all`. Verified 200 for `weekly` and `daily` on linux.do
(2026-12-01); this route pages 50 at a time by default. Discourse calls the daily
window "hot", and it is a score over the last day, not a velocity or controversy
measure.

`/hot.json` also exists on linux.do (verified 2026-12-09: 200, `per_page` 30 by
default, 50 when asked) and is a different list from `top?period=daily`. The
server keeps reading the daily top, because that is what its tool descriptions
promise callers.

## `/filter.json?q=…`

An anonymous, keyword-free listing filter. Same `topic_list` envelope as
`latest`, plus a `filter` echo inside `topic_list`. Verified on linux.do
2026-12-01:

```text
/filter.json?q=order:likes                     -> 200, 30 topics, likes descending
/filter.json?q=order:views                     -> 200, ordered by views
/filter.json?q=order:posts                     -> 200, ordered by reply count
/filter.json?q=order:latest&created-after:3    -> 200, newest first
/filter.json?q=status:open                     -> 200
/filter.json?q=status:closed                   -> 200, closed topics
/filter.json?q=status:archived                 -> 200, archived topics
/filter.json?q=likes-min:100                   -> 200, only topics above the threshold
/filter.json?q=tag:ChatGPT&order:likes         -> 200, likes descending inside the tag
/filter.json?order=likes                       -> 200, but order IGNORED (default order)
/filter.json?tag=ChatGPT                       -> 200, but tag IGNORED (default order)
/filter.json?q=压缩算法                         -> 429 on every attempt
```

Two consequences:

1. **Terms only work inside `q`.** A bare `order=` or `tag=` query parameter is
   accepted and ignored, so a caller that sends them thinks it filtered and got
   the default listing back.
2. **Free-text terms are not usable anonymously.** `/filter.json` answers 429 for
   a keyword query while the same route serves `order:`/`status:`/`tag:` terms,
   which matches the login requirement on `/search.json`. Do not offer keyword
   filtering through this route.

Paging: `more_topics_url` is `/filter?no_definitions=true&page=N&q=…`, so the
`page` cursor derivation in `_next_page` works unchanged. `per_page` is 30.

Pinned topics sort first regardless of `order:` — the same behaviour as the
other listings, not a bug in the filter.

## `/categories.json`

```text
top keys: category_list
category_list keys: can_create_category, can_create_topic, categories
category keys (observed): id, name, color, text_color, style_type, icon, emoji,
                          slug, topic_count, …
```

`/c/{slug}/{id}.json` returns 200 and an envelope with `topic_list`; the numeric
id is always valid, the slug is decorative for routing.

## `/t/{id}.json`

```text
topic keys: actions_summary, archetype, archived, bookmarked, bookmarks,
  can_create_shared_issue, can_vote, category_id, chunk_size, closed, created_at,
  current_post_number, deleted_at, deleted_by, details, draft, draft_key,
  draft_sequence, fancy_title, featured_link, has_accepted_answer,
  has_cached_summary, has_livestream, has_summary, highest_post_number, id,
  image_url, last_posted_at, like_count, message_bus_last_id, participant_count,
  pinned, pinned_at, pinned_globally, pinned_until, post_stream, posts_count,
  related_topics, reply_count, show_read_indicator, slow_mode_seconds, slug,
  suggested_topics, summarizable, tags, tags_descriptions, thumbnails,
  timeline_lookup, title, topic_timer, unpinned, user_id, user_voted,
  valid_reactions, views, visible, vote_count, word_count

post_stream keys: posts, stream
details keys: can_edit, created_by, last_poster, links, notification_level, participants
```

Post keys (verified):

```text
accepted_answer, actions_summary, admin, avatar_template, badges_granted,
bookmarked, can_accept_answer, can_delete, can_edit, can_recover,
can_see_hidden_post, can_unaccept_answer, can_view_edit_history, can_vote,
can_wiki, cooked, created_at, current_user_reaction, deleted_at,
display_username, edit_reason, flair_*, hidden, id, incoming_link_count,
link_counts, mentioned_users, moderator, name, post_number, post_type,
post_url, posts_count, primary_group_name, quote_count, reaction_users_count,
reactions, read, readers_count, reads, reply_count, reply_to_post_number, score,
staff, topic_accepted_answer, topic_id, topic_slug, trust_level, updated_at,
user_deleted, user_id, user_title, username, version, wiki, yours
```

Post sample for a fixture:

```json
{"id": 83, "post_number": 1, "username": "samsaffron",
 "created_at": "2024-04-11T20:26:26.278Z",
 "cooked": "<p>Welcome to our <strong>demonstration sandbox!</strong></p>"}
```

`stream` carries every post id in order; `posts` carries at most `chunk_size`
of them (20 on linux.do).

### Reading a window of a long topic

Verified 2026-12-01 on linux.do (topic 3208166, 413 visible posts, `chunk_size`
20, `stream` 414 ids):

```text
/t/{id}.json                      -> posts 1-20,  stream 414, highest_post_number 422
/t/{id}.json?page=0               -> posts 1-20    (page 0 and page 1 are the head)
/t/{id}.json?page=1               -> posts 1-20
/t/{id}.json?page=2               -> posts 21-40
/t/{id}.json?page=20              -> posts 388-407
/t/{id}.json?post_number=21       -> posts 16-35   (window containing 21, overlaps)
/t/{id}.json?post_number=413      -> posts 402-422
/t/{id}.json?post_number=0        -> posts 1-20    (clamped, no error)
/t/{id}.json?post_number=99999    -> posts 402-422 (clamped, no error)
/t/{id}.json?post_ids[]=<20 ids>  -> posts 1-20    (IGNORED: head window anyway)
/t/{id}/posts.json?post_ids[]=…   -> exactly the requested posts (1, 2, or 20 ids)
```

Three consequences the server depends on:

1. **`post_ids[]` must go to `/t/{id}/posts.json`.** On the topic route linux.do
   ignores it and silently answers with the head window, even for a single id.
   A custom window therefore costs two calls: the header from `/t/{id}.json`,
   the posts from `/t/{id}/posts.json`.
2. **`post_number` is a position cursor, not an offset.** It returns the window
   containing that post number and overlaps the previous one, so paging by
   `last_post_number + 1` never skips a post. `page` also works but is not
   linear in post numbers (deleted posts shift it: page 2 starts at 21, page 20
   at 388 — 18 pages apart but 367 numbers apart).
3. **The end of a topic is `highest_post_number`, not `posts_count`.** Deleted
   posts leave holes: 413 visible posts but numbering runs to 422, so comparing
   against `posts_count` would end the walk nine posts early.

### Narrower views of one topic

Verified 2026-12-09 on linux.do (topic 482293, 8453 visible posts,
`highest_post_number` 10077):

```text
/t/{id}.json                       -> 20 posts,  stream 8455
/t/{id}.json?filter=summary        -> 20 posts,  stream 99    (window 1)
/t/{id}.json?filter=summary&post_number=21  -> 20 posts (window 16-35)
/t/{id}.json?filter=summary&post_number=81  -> 20 posts (window 76-95)
/t/{id}.json?filter=summary&include_raw=true -> raw Markdown, same windows
/t/{id}.json?username_filters=neo  -> all 13 of that user's posts, stream 13
/t/{id}.json?username_filters=neo&post_number=61 -> same 13 posts (IGNORED)
/t/{id}.json?chunk_size=100        -> 20 posts (IGNORED)
/t/{id}.json?print=true            -> 422 {"errors":["您执行此操作的次数过多，请稍后再试。"]}
```

Two consequences:

1. **`filter=summary` is a view with its own stream.** It carries the original post
   plus the replies Discourse scores highest — about a hundred ids — while
   `highest_post_number` still describes the whole topic. `post_number` pages
   inside it normally, so a walk ends at the end of *the stream*, which the
   number cannot tell you.
2. **`username_filters` is a set, not a window.** It is honoured (unlike
   `post_ids[]`) and answers with the user's posts across the whole topic,
   ignoring `post_number`; `stream` is the same set, so a complete view has
   `len(stream) == len(posts)`. Handing back a `post_number` cursor there would
   re-read the same posts forever.

`print=true` — Discourse's whole-topic print view, which returns 1000 posts in one
request on idcflare — is throttled by linux.do into a 422 for anonymous callers,
so it is not a route this server can use.

`/t/{id}/posts.json` keys: `id`, `post_stream`, `related_topics`, `user_badges`;
it carries no topic header (`title`, `tags`, `highest_post_number`), which is why
the header call cannot be skipped.

## `/search.json?q=…`

```text
top keys: categories, grouped_search_result, groups, posts, tags, topics, users
post hit keys: avatar_template, blurb, created_at, id, like_count, name,
               post_number, topic_id, username
grouped_search_result keys: can_create_topic, category_ids, error, extra,
  group_ids, more_categories, more_full_page_results, more_posts, more_users,
  post_ids, search_log_id, tag_ids, term, user_ids
```

`posts[]` are post hits with HTML `blurb` (escape it before display);
`topics[]` are topic hits. `grouped_search_result.term` echoes the query; the
`more_*` fields are the pagination hints.

Verified 2026-12-03 on idcflare, discuss.python.org, and meta.discourse.org:
`grouped_search_result.more_posts` is `null` on all three, so it is not a usable
cursor. `more_full_page_results` is `true` exactly while the page holds 50
posts. `page` is 1-based and `0` aliases `1`: `page=0` and `page=1` return the
same first 50 rows, `page=2` the next 50. A cursor is therefore "the page was
full", shifted by one so `next_page=1` requests upstream page 2.

## `/u/{username}.json` and `/u/{username}/summary.json`

Both 200 anonymously. Profile is flat; summary adds activity buckets. Neither
includes private fields without a session.

Verified 2026-12-01 against `/u/neo.json`:

```text
top keys: user, users, badges, badge_types, user_badges
user keys: id, username, name, title, trust_level, created_at, last_seen_at,
           badge_count, profile_view_count, bio_excerpt, time_read,
           (post_count / topic_count are absent here — they live in the summary)
summary top keys: user_summary, topics, users, badges, badge_types
user_summary keys: topic_count, post_count, likes_given, likes_received,
  days_visited, time_read, posts_read_count, topics_entered, solved_count,
  recent_time_read, replies, links, topic_ids, top_categories,
  can_see_summary_stats, can_see_user_actions, most_liked_by_users,
  most_liked_users, most_replied_to_users, badges
topics[] keys: id, title, fancy_title, fancy_title_localized, slug,
               category_id, posts_count, like_count, created_at, locale,
               has_accepted_answer
unknown user: 404 {"errors":["找不到请求的 URL 或资源。"],"error_type":"not_found"}
```

Absent numeric fields mean "not returned to an anonymous caller", never zero:
`user_summary.can_see_summary_stats` is the upstream flag that says so.

## Auth-required routes

`/notifications.json` returned **403** anonymously — the correct behavior to
assert in tests, and the reason `get_notifications` must be registered only with
credentials present.

## Status-code observations

| Request | Result |
| --- | --- |
| `/t/57.json?page=2` | 301 (topic route rejects `page`) |
| `/t/57.json?page=1` | 200 |
| `/t/57.json?print=true` | 200 (HTML print view; not needed for JSON work) |
| `/tag/hello.json` (unknown tag) | 404, 89-byte JSON error |
| `/latest.json?page=2` | 200, empty topics when past the end |
| `/latest.json?no_definitions=true&page=0` | 200, same as page 0 |

linuxdo-mcp refuses a 3xx rather than following it: a redirect would leave the
site's allowlist, so the error names the `Location` instead of hopping.

## linux.do-only facts, verified 2026-12-01

```text
GET /search.json?q=MCP   -> 403 application/json
   {"errors":["您需要登录才能执行此操作。"],"error_type":"not_logged_in"}
GET /tags.json           -> 200 {"tags":[{"id","text","name","slug","description",
                                 "count","pm_only","target_tag"}],"extras":{…}}
GET /tag/chatgpt.json    -> 200 topic_list envelope (same shape as /latest.json)
GET /c/develop/4.json    -> 200 topic_list envelope
GET /top.json?period=weekly -> 200 topic_list envelope
```

**Search is unavailable to anonymous callers on linux.do.** This is a site
setting, not Cloudflare: the body is a Discourse JSON error, and clearing the
challenge does not change it. Any search-shaped feature needs a logged-in
credential; category and tag browsing are the anonymous substitutes.

## idcflare-only facts, verified 2026-12-02

```text
GET /search.json?q=vps   -> 200 {"posts":[50],"topics":[50],"grouped_search_result":{…}}
                           each post: {id, topic_id, post_number, blurb, username,
                                       created_at, like_count}
                           no title on a post row; join topics[].title by topic_id
                           blurb is plain text (highlight spans already stripped)
GET /t/{id}.json         -> 200, 20-post window; first post may have no `raw`,
                           so the to_text(cooked) fallback is what renders it
```

So on idcflare the same `/search.json` route that linux.do gates is usable
without a credential. Its `page` is 1-based (`0` aliases `1`), and a full
50-post page is the only signal that another page may exist.

`/categories.json` on linux.do returns 12 top-level categories with Chinese
`name` values (`开发调优`, slug `develop`) and no `subcategory_list` in the
captured payload; the id is what routes need, the slug is cosmetic.

## How the server uses these today

`src/linuxdo_mcp/discourse/topics.py` implements `latest`, `top`, `category`,
`by_tag`, and `topic`. `topic` reads a plain window with `ttl=0`; when it is
given `post_ids` it fetches the header from `/t/{id}.json` and the posts from
`/t/{id}/posts.json`, because linux.do ignores `post_ids[]` on the topic route.
Listings keep the default 60 s cache, including a category page; only the
category catalog and the tag band are cached 600 s. `stream_length` is
`len(post_stream.stream)` and is null when the payload carries no stream;
`chunk_size` is `len(posts)` — what this response actually embedded — because a
`post_ids` read borrows a header whose own chunk size describes a different
window.

Every listing goes through one `_listing` helper that keeps `more_topics_url`
verbatim and derives `next_page` from its `page` query value, so the MCP caller
pages with `browse_topics(page=page.next_page)` and never has to parse an HTML
path. A non-string or page-less cursor degrades to `next_page=None` instead of
failing model validation.

Every topic read derives `next_post_number` from the highest post number it
returned, compared against `highest_post_number`, so the caller walks a long
topic with `get_topic(post_number=topic.next_post_number)` and stops when that
cursor is null. A window that carries no posts yields null rather than a
guess.

`discourse/posts.py` implements the `post_ids[]` window on
`/t/{id}/posts.json` and the single-post read used by `get_post`.
`discourse/categories.py` implements `/categories.json` and `/tags.json`.
`discourse/users.py` implements `/u/{handle}.json` and the optional
`/summary.json` bucket; the handle is percent-escaped so a name cannot climb
out of `/u/`, and a 404 there is re-worded as an unknown user rather than as a
deleted post. `discourse/html.py` converts every `cooked` body through one
helper: `<pre>` becomes a fenced block before the line passes (indentation is the
code), table rows keep a ` | ` between cells, `<li>` gets `- ` / `1. ` with
nesting as indentation, and a bare `<blockquote>` gets a `>` marker. Text nodes
otherwise concatenate with no separator, which is why each of those boundaries is
inserted explicitly.

`discourse/search.py` implements `/search.json` with the joined `posts`/`topics`
arrays. The `search` tool is registered only when `Site.search` is true (today
idcflare), because linux.do answers `not_logged_in` to anonymous callers.

## linux.do-specific facts still unverified

Probe these on linux.do once and record the date; until then keep them out of
code paths that assume an answer:

- Category ids and slugs for the Chinese categories.
- Whether `top.json?period=all` is served to anonymous callers.
- Whether `X-RateLimit-*` headers appear on linux.do responses.
- Whether `/search.json` result ordering differs from the sandbox.
