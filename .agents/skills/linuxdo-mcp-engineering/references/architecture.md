# Repository architecture for linuxdo-mcp

This is the layout as implemented on 2026-12-01. Keep it; do not invent parallel
modules. It mirrors the sibling `cosplaytele-mcp` conventions (Python 3.14, uv,
`mcp[cli]` 2.x, hatchling, pytest, ruff).

## Layout

```text
linuxdo-mcp/
├── pyproject.toml            # deps, browser extra, ruff, pytest, console script
├── README.md                 # why the browser exists, install, use, tool table
├── scripts/capture_fixtures.py
├── src/linuxdo_mcp/
│   ├── __init__.py
│   ├── version.py
│   ├── sites.py              # Site registry: base URL, media hosts, transport, features
│   ├── transport.py          # HttpxTransport / CurlCffiTransport behind one interface
│   ├── cli.py                # Typer app: --site, serve, doctor, status, version
│   ├── server.py             # MCPServer, tools, open_transport, lifespan
│   ├── models.py             # SessionStatus, TopicSummary, ListingPage, Post, Topic, SearchResults
│   ├── errors.py             # typed failures + redact/fingerprint/describe_error
│   ├── http.py               # Http: allowlist, retry, cache, challenge handshake
│   ├── session.py            # Session: clearance storage, staleness, refresh
│   ├── browser.py            # headful Chromium acquisition, Clearance
│   └── discourse/
│       ├── __init__.py
│       ├── topics.py         # latest, top, category, topic
│       ├── search.py         # /search.json, joined posts+topics (idcflare only)
│       └── html.py           # to_text(cooked)
└── tests/
    ├── fixtures/{latest.json,topic_<id>.json}
    └── test_http.py
```

## One process, one site

`sites.py` is the only place that knows a forum's facts: base URL, media hosts,
transport, whether it needs a clearance, whether `/search.json` answers
anonymously, and its tag scale. `LINUXDO_SITE` selects one at import, before any
tool is described; `server.py` builds titles and descriptions from it, so the
schema a model reads always matches the requests the process sends. Adding a
forum is a `Site` entry plus a fixture, not a second code path.

The command line offers `--site KEY`, which wins over `LINUXDO_SITE`. `cli.py`
writes it back to the environment inside the callback, before anything imports
`server.py`; that is why `linuxdo_mcp/__init__.py` exports `mcp` lazily and why
`cli.py` imports the MCP module inside the command body. A site chosen after
`server.py` is imported cannot change the surface it already registered.

Two sites exist today:

| key | transport | clearance | `search` tool |
| --- | --- | --- | --- |
| `linuxdo` | `httpx` | required | absent |
| `idcflare` | `curl_cffi` | none | present |

## Layer direction

`cli.py` → `server.py` → `discourse/*` → `http.py` → `transport.py` → `sites.py`;
`session.py` / `browser.py` sit behind `http.py` for the clearance handshake.
`errors.py` and `models.py` are shared by all of them. Nothing calls upward:
`server.py` never imports `cli.py`.

- `cli.py` owns the command line: the Typer app, `--site`, `serve`, `doctor`,
  `status`, `version`, the probe `doctor` runs, and the allowlist defaults
  `_transport_security` builds. Command bodies are synchronous because Typer does
  not await coroutines; async work goes through `asyncio.run`.
- `server.py` owns the MCP surface: `@_tool(...)` (a thin wrapper over
  `mcp.tool` that renders the docstring for the selected site),
  `Annotated[..., Field(...)]`, `ToolAnnotations`, lifespan, `open_transport`,
  and `_as_tool_error`. It builds no URL and parses no HTML.
- `sites.py` owns the registry and `media_host_allowed`; no other module hardcodes
  a hostname, and error messages interpolate `site.name`.
- `transport.py` owns the two HTTP clients and translates each library's failures
  into `TransportError(kind, detail, timeout)`, so `http.py` handles no library
  exception type. Both are configured not to follow redirects: a hop would leave
  the site's allowlist, and the two clients disagree on the default.
- `discourse/topics.py` owns the listing and topic routes: `/latest.json`,
  `/top.json`, `/filter.json`, `/c/{slug}/{id}.json`, `/tag/{slug}.json` and
  `/t/{id}.json`. It maps raw payloads to models in private `_listing` and
  `_topic` helpers.
- `discourse/posts.py` owns the single-post read (`/t/{id}/posts.json` with
  `post_ids[]`) and the body policy shared with `topics.py`: raw-first with a
  `to_text` fallback, then truncation at `max_chars`. The window keeps only the
  ids the caller asked for, so a route that answers with extras cannot leak them
  into an exact read.
- `discourse/search.py` owns `/search.json`: it joins the parallel `posts` and
  `topics` arrays by topic id, strips highlight markup from `blurb`, and turns a
  200-with-`error_type` refusal into `AuthRequiredError`.
- `discourse/media.py` owns image bytes. It resolves `Post.images[index]` and
  asks `http.get_image` for one file, degrading an oversize original to its
  render. It never caches bytes.
- `http.py` owns the per-site allowlist, retry (`{502,503,504}`, `0.5 * 2**n`, 3
  attempts), cache (60 s, 64 entries), body cap (8 MiB), challenge detection and
  the one-refresh handshake (skipped entirely when the site needs no clearance).
  A 3xx is refused with its `Location` named, never followed.
- `session.py` owns the cookie, the User-Agent, staleness (30-day soft TTL) and
  the atomic `0600` write. It loads nothing and refreshes nothing for a site whose
  `requires_clearance` is false, and reports `mode: "anonymous"` there.
- `browser.py` owns Chromium discovery, display check, the Turnstile IPv4 pin,
  the CDP attach, and the clearance probe. Only linux.do reaches it.
- `errors.py` owns the exception set and redaction; `models.py` owns every
  boundary type.

## Current MCP surface

| Tool | Upstream | Notes |
| --- | --- | --- |
| `browse_topics` | `/latest.json`, `/top.json?period=`, `/filter.json?q=` | `sort` (latest/top/hot/category/tag/filter), `period`, `order`, `status`, `page`; `limit` trims and withholds `next_page` |
| `search` | `/search.json?q=&page=` | **idcflare only**; hits carry topic/post ids, excerpt, author; `limit` (default 50) trims like `browse_topics` |
| `get_topic` | `/t/{id}.json`, optional `post_ids[]` | text bodies, `include_raw` + `max_post_chars`, `ttl=0`; `next_post_number` is the cursor and windows overlap |
| `get_post` | `/t/{id}/posts.json?post_ids[]=` | one post, same body controls |
| `get_post_image` | the site's `media_hosts` only | one image per call as an MCP `image` block, byte-capped with a render fallback |
| `get_user` | `/u/{username}.json`, `/summary.json` | profile plus optional activity totals |
| `list_categories` | `/categories.json` | cached 600 s, feeds `browse_topics(sort="category")` |
| `list_tags` | `/tags.json` | cached 600 s, feeds `sort="tag"` and `sort="filter"` |
| `session_status` | local state | site, transport, fingerprint and age, never the cookie |
| `doctor` (CLI, not a tool; `cli.py`) | probe `/latest.json` (and `/search.json` on idcflare) | state lines or `--json`, then `edge probe` / `search probe` |

`/search.json` answers `not_logged_in` for anonymous callers on linux.do, so that
site registers no `search` tool. idcflare answers the same route with 50 posts and
50 topics, so its instance does. The tool set is therefore a function of the
selected `Site`, not a fixed list: `tests/test_sites.py` asserts both surfaces in
separate processes.

Do not add a tool that needs a credential or a write until the transport skill's
extension path has evidence behind it.

## Conventions to preserve

- Read-only annotations everywhere: `ToolAnnotations(read_only_hint=True,
  idempotent_hint=True, open_world_hint=True)`. No write tool exists today.
- Tool wording is per-site. A docstring may contain `{site}`, `{search_note}`,
  `{tag_note}`, `{session_note}` and `{media_hosts}`; `_tool(...)` fills them in
  before `mcp.tool` sees the function. Never hardcode a forum name in a tool
  description, and never describe a tool the site does not register.
- `browse_topics` uses `Literal` types to constrain `sort`, `period`, `order`
  and `status`, so a bad argument fails at validation with a schema-shaped
  message instead of at the forum.
- Errors map through one function: `raise ToolError(describe_tool_error(exc)) from exc`.
  Every new tool gets the same `try/except UpstreamError` shape. The messages
  interpolate `site.name`; only `linuxdo_mcp.errors` may mention a specific forum.
- The transport has exactly two entry points: `Http.get_json(path, params=...,
  ttl=...)` for forum JSON and `Http.get_image(url, max_bytes=...)` for media.
  Nothing else opens a request. Topic reads pass `ttl=0`; listings keep the
  default; the category catalog, the tag band, and search pass their own TTL
  (600 / 600 / 60 s).
- Bodies are `raw` Markdown by default (`include_raw=true`) with `to_text(cooked)`
  as the fallback when a payload has no `raw`, then truncated to
  `max_post_chars`. `Post.truncated` is the only signal that the body was cut.
- Tests subclass `Session` (`FakeSession`) so no browser runs, and drive
  `httpx.MockTransport`. Fixtures come from `scripts/capture_fixtures.py`, which
  scrubs `username`, `avatar_template`, `email`, `ip_address`, `name`.
- `pyproject.toml` keeps `playwright>=1.50` in an optional `browser` extra so the
  package imports and serves without it; `curl_cffi` is a real dependency because
  the idcflare transport cannot work without it.

## Adding a site

1. Add a `Site` entry in `sites.py` with its base URL, media hosts, transport,
   `requires_clearance`, `search`, and tag scale.
2. Describe only the features it has: the instructions and tool descriptions are
   generated from those flags.
3. Add a fixture captured from that site and a test that drives the shared
   `discourse/*` modules with it.
4. If the site needs a new credential model, that belongs in the transport skill,
   not here.

## Gates

```console
$ uv run ruff format --check .
$ uv run ruff check .
$ uv run pytest -q
```

All three are listed in `README.md`; a change is done only when all pass and at
least one would have failed before it.
