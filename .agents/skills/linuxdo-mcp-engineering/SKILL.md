---
name: linuxdo-mcp-engineering
description: >-
  Use for any change to linuxdo-mcp, the Python MCP server that reads and
  searches linux.do for AI hosts: adding or reshaping an MCP tool (tools are the
  only surface today; resources and prompts are not used yet), deciding where
  new code belongs, defining the JSON contract for a Discourse payload, wiring
  httpx transport and error mapping, and running the repository gates (ruff,
  pytest). Skip for one-off scraping scripts and for transport or Cloudflare
  questions, which belong to linuxdo-transport.
license: MIT
compatibility: opencode
metadata:
  prompt-language: English
  user-language: Simplified Chinese
  output-target: src/linuxdo_mcp
  stack: "Python 3.14, uv, mcp[cli] 2.x, httpx, pydantic 2, selectolax"
---

# Maintain the linuxdo-mcp server

This repository is one thing: an MCP server over linux.do. Every change either
moves a Discourse fact closer to a caller as clean JSON, or makes that path
cheaper and more honest. Anything that does neither is out of scope.

linux.do is a Discourse forum behind Cloudflare. Two consequences shape all
design here: the data model is Discourse's, not ours; and every request can be
challenged before it reaches Discourse at all. Read
[linuxdo-transport](../linuxdo-transport/SKILL.md) before touching the HTTP
layer, and [discourse-forum-api](../discourse-forum-api/SKILL.md) before
guessing a field name.

## Locked

- Python 3.14+, uv for environments, `src/linuxdo_mcp/` layout, `hatchling`,
  console script `linuxdo-mcp = linuxdo_mcp.cli:main`.
- `mcp[cli]>=2.2,<3` and the `MCPServer` class (`from mcp.server import MCPServer`).
  Not the legacy low-level `Server`, not a hand-rolled JSON-RPC loop. The CLI is
  Typer (`linuxdo_mcp/cli.py`), and typer is a declared dependency because the CLI
  imports it directly.
- `httpx.AsyncClient` created once in the lifespan; no per-call clients, no
  `requests`, no blocking I/O inside a tool.
- Read-only, anonymous. The current surface is `browse_topics`, `list_categories`,
  `list_tags`, `get_topic`, `get_post`, `get_post_image`, `get_user`,
  `session_status`. No login, no API key, no write tool. Adding a credential or a
  mutation is a product decision that starts in `linuxdo-transport`, not a flag
  smuggled into `cli.py`.
- Never invent an upstream field. If Discourse does not return it, derive it in
  one named helper and say so in the field description.
- Cursors are derived, not assumed: listings carry `next_page` from
  `more_topics_url`, topics carry `next_post_number` from `highest_post_number`.
  A caller never parses an upstream HTML path and never computes an offset.
- Tests never touch linux.do. `httpx.MockTransport` with captured payloads, and
  a `Session` subclass so no browser can start.

## Route the change first

| The question | Where it belongs |
| --- | --- |
| How do I get JSON out of linux.do at all, or through Cloudflare? | `linuxdo-transport` |
| Which endpoint, parameter, or field does Discourse expose? | `discourse-forum-api` |
| Where does this code go, what shape is the tool, what does the error say? | here |
| Why does production see a 403 with a challenge title? | `linuxdo-transport` |

## Layering

One direction only: `cli.py` → `server.py` → `discourse/*` → `http.py` →
`session.py` / `browser.py`, with `errors.py` and `models.py` shared.

- `cli.py` owns the command line: the Typer app, `--site`, `serve`, `doctor`,
  `status`, `version`, the probe those last two share, and `_transport_security`.
  It never builds a request or parses a payload. Two ordering facts live there:
  `--site` is written to `LINUXDO_SITE` before `server.py` is imported, because
  that module resolves the site at import time; and command bodies are synchronous
  (Typer does not await coroutines), so async work goes through `asyncio.run`.
- `server.py` owns the MCP surface: tool decorators, argument `Annotated[...,
  Field(...)]` metadata, annotations, lifespan, `open_transport`, and
  `_as_tool_error`. It never builds URLs, never parses HTML, and never imports
  `cli.py`.
- `discourse/*.py` owns one upstream area each: `topics` (listings and topic
  windows), `posts` (the `post_ids[]` window and single-post reads), `users`,
  `categories` (categories and tags). Each function takes ids/options and returns
  a `models.py` object. This is the only layer that knows path shapes and which
  route honours `post_ids[]`.
- `http.py` owns retry, cache, allowlist, size cap, challenge detection, and the
  mapping from an httpx failure to a typed exception. It does not know about
  Discourse.
- `session.py` owns the clearance cookie, its User-Agent, staleness, and the
  atomic write; `browser.py` owns acquisition. Neither is imported by tools.
- `errors.py` owns the exception set and redaction; `models.py` owns every
  pydantic model crossing the MCP boundary. No dict literals with field names
  scattered in tools.

If a change needs a second entry point into an existing layer, fix the layer
instead of adding the entry point.

## Tool contract

- Names are `snake_case` verbs scoped to forum nouns: `browse_topics`,
  `get_topic`, `get_post`, `get_post_image`, `get_user`, `list_categories`,
  `list_tags`, `session_status`. No site name in the tool name; the server is
  the site.
- Arguments carry description, unit, and range in `Field(...)`, e.g.
  `page: Annotated[int, Field(ge=0, le=100, description="0-based page index.")]`,
  and constraint enums as `Field(pattern="^(latest|top)$")`. A caller that reads
  only the schema should not need to guess.
- Docstrings are the caller's manual: what it returns, when to prefer another
  tool, what the limits are. `get_topic` must keep saying that a window has more
  posts when `next_post_number` is not null, and that `post_ids` is for exact
  posts, not for paging. Keep them under 12 lines, no marketing.
- Annotations state the truth: `read_only_hint=True`, `idempotent_hint=True`,
  `open_world_hint=True` for anything that reaches linux.do. There is no write
  tool to annotate yet.
- Return pydantic models, not `dict`/`Any`. Trim the payload at the source: drop
  Discourse fields nobody reads instead of shipping `site.json`.
- One tool per user intention. If two tools would always be called together in
  the same order, that is one tool.

## Errors

Every tool wraps its upstream call in `try/except UpstreamError` and raises
`ToolError(describe_error(exc)) from exc`. `describe_error` renders the chain
through `redact`, so a credential cannot leak by accident. The messages callers
actually see:

| Condition | Exception and message shape |
| --- | --- |
| Cloudflare challenge survived one refresh | `ChallengeError`: "blocked this request with a Cloudflare challenge that the browser fallback could not clear. Run 'linuxdo-mcp doctor --refresh' …" |
| Challenge without a usable browser | `BrowserUnavailableError`: names `uv pip install linuxdo-mcp[browser]`, `playwright install chromium`, or `LINUXDO_CHROME` |
| Route needs a login | `AuthRequiredError`: "returned HTTP 403 for /notifications.json: this route needs a login" |
| Unknown topic/category | `NotFoundError`: "returned HTTP 404 for /t/12345.json: deleted, private, or never existed" |
| Unknown user | `NotFoundError` re-worded by `users.get`: "No linux.do user named 'x': usernames are login names, not display names, and a profile can also be hidden from anonymous callers." |
| 5xx after retries | `UpstreamError`: "returned HTTP 503 for /t/12345.json after 3 attempts" |
| Rate limited | `RateLimitedError`: "rate limited this call; retry in 37s" |
| Non-JSON 2xx | `UpstreamError`: quotes the content type |

Never surface a cookie, `cf_clearance` value, User-Agent token, or full request
headers in an error, a log line, or a tool result. Use `redact`, `fingerprint`,
and `describe_error`; add no fourth path.

## Tests

- `tests/test_http.py`: challenge from header, challenge from body, plain
  JSON 403 is *not* a challenge, refresh-once-then-succeed, second challenge
  raises, one browser run for requests challenged together, not-found path,
  rate-limit wait, retry count on 503, timeout and dropped connection mapped to
  `UpstreamError`, 401 handling, cache hit, `ttl=0` bypass, foreign host refusal,
  oversized body, non-JSON body.
- `tests/test_session.py`: staleness reporting, `0600` state file, generation
  advance, serialized refresh, missing-browser error. It stubs
  `browser.find_chrome`/`browser.acquire`, so no window opens.
- `tests/test_browser.py`: teardown escalation against a fake process (no signal
  when it already exited, `SIGTERM` then `SIGKILL`, bounded even when kill is
  ignored), binary discovery order, display requirement. No real Chromium.
- `tests/test_<area>.py` per Discourse area: `test_topics.py` (listings,
  cursors, topic windows), `test_categories.py` (categories, tags, post window),
  `test_users.py` (profile and summary), `test_images.py` (byte cap, MIME check,
  CDN allowlist, render fallback), `test_errors.py` (redaction, chain
  rendering). Feed a scrubbed fixture from `tests/fixtures/` through
  `MockTransport` and assert the model, not the raw dict.
- `tests/test_server.py`: the tool surface through `mcp.Client` — tool names,
  annotations, argument schema, cursor promises in the docstrings, and the
  `ToolError` text a caller sees. Listing tools does not touch linux.do, and the
  error cases are chosen so they fail before any request is built.
- `tests/test_cli.py`: the command tree through `typer.testing.CliRunner` — a bare
  invocation still serves stdio, an exposed bind without allowlists exits `2`, a
  failed `doctor` exits `1`, `--json` emits one document, and `--site` reaches the
  environment. Serving and probing are patched, so no socket opens. Only a fresh
  process can prove that `--site` reaches `server.SITE`; `tests/test_sites.py`
  runs one.
- `FakeSession` subclasses `Session` and fakes `refresh`, so the suite never
  opens a browser. Keep `anyio_backend` pinned to asyncio.
- Capture fixtures with `scripts/capture_fixtures.py`; it always scrubs
  `username`, `avatar_template`, `email`, `ip_address`, `display_username`, and
  scrubs `name`/`title`/`bio_excerpt`/`location`/`website` only on records that
  also carry a `username` (a category's `name` is a display name such as
  `开发调优`). Never hand-edit a fixture to make a test pass.
- No network in tests, no `pytest.mark.skip("needs linux.do")` placeholders. If a
  behavior cannot be tested offline, say so and name the manual check.

## Gates

```bash
uv run ruff format --check .
uv run ruff check .
uv run pytest -q
```

A change is done when all three pass and at least one of them would have failed
before the change. Do not weaken a rule, skip a test, or widen a type to get
green.

## Procedure

1. Identify the caller's intention and the smallest tool surface that serves it.
2. Find the endpoint and payload in `discourse-forum-api`; if the field is not
   there, probe the endpoint once and add the verified shape to that reference.
3. Fix the model in `models.py` first, then the `discourse/*` function, then the
   tool. Naming settles before logic.
4. Write the error cases before the happy path; they are the ones the caller
   sees when the forum is slow, private, or behind a challenge.
5. Capture the fixture with `scripts/capture_fixtures.py`, add the test, run the
   three gates, and state which check proves the change.

## Review checklist

- [ ] New field exists in a captured payload, not in memory.
- [ ] Tool docstring tells the caller which sibling tool to prefer.
- [ ] Challenge, auth, rate-limit, and not-found paths each have a message.
- [ ] No secret can reach a log, an error string, or a tool result.
- [ ] No new module duplicates what `http.py`, `session.py`, or `browser.py`
      already owns.
- [ ] `uv run ruff format --check .`, `uv run ruff check .`, `uv run pytest -q`
      all pass; the new test fails without the change.
