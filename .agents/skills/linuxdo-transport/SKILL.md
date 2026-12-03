---
name: linuxdo-transport
description: >-
  Use when a linux.do request must actually get through: Cloudflare challenge
  pages (403 "Just a moment...", cf-mitigated header), acquiring and refreshing
  cf_clearance with the headful Chromium fallback, the two-phase acquire/read
  transport, session.json and chrome-profile persistence, credential and
  diagnostics code (linuxdo-mcp doctor), or secret redaction in
  linuxdo-mcp's http.py, session.py, and browser.py. Skip for pure JSON shape
  questions (discourse-forum-api) and for tool-surface or layering questions
  (linuxdo-mcp-engineering).
license: MIT
compatibility: opencode
metadata:
  prompt-language: English
  user-language: Simplified Chinese
  output-target: src/linuxdo_mcp/{http,session,browser,errors}.py
---

# Get a request through linux.do

linux.do sits behind Cloudflare, and that fact, not Discourse, decides whether
the server works. The current design answers it in two phases: a **headful
Chromium** solves the managed challenge once and leaves `cf_clearance` on a
persistent profile; after that plain `httpx` replays the cookie and the browser
never runs again.

Read the code before changing it: `src/linuxdo_mcp/http.py` (detection, retry,
cache, allowlist), `session.py` (where the cookie lives and when it is stale),
`browser.py` (acquisition), `errors.py` (typed failures and redaction).

## Evidence baseline

Measured on 2026-12-01, recorded in `README.md` and `browser.py`:

```console
$ curl https://linux.do/latest.json
HTTP/2 403
cf-mitigated: challenge
<html><head><title>Just a moment...</title></head>…
```

All three anonymous routes (`/latest.json`, `/api/latest.json`,
`/u/system.json`) answer with the interstitial instead of Discourse data.
The following were tried and **fail**:

- browser-like request headers on plain `httpx`,
- `curl_cffi` TLS impersonation,
- **headless** Chromium, including with a valid `cf_clearance` already on disk.

A **headful** Chromium with a real GPU passes in a few seconds and leaves a
cookie the edge accepts. `https://try.discourse.org/latest.json` returns JSON,
which proves the client code path is fine and the block is at the linux.do edge.

Do not re-litigate this ladder without a probe. If a probe contradicts these
results, update this skill together with the code and state the date.

## Locked

- One HTTP client per process, built in the lifespan: `httpx.AsyncClient` with
  `follow_redirects=False`, `HTTP_TIMEOUT`, `HTTP_LIMITS` and `DEFAULT_HEADERS`
  for a site that only needs the clearance, or a `curl_cffi` session with
  `allow_redirects=False` for one whose edge judges the TLS fingerprint.
- Every forum request goes through `Http.get_json`, and `Http._url` refuses any
  scheme but https and any host but `site.host`. `Http.get_image` is the single
  exception and is pinned to that site's `media_hosts` over https; nothing else
  may open a socket.
- The credential is a cookie string plus the exact User-Agent that solved the
  challenge. Sending the cookie with a different UA is the classic silent 403.
- The session file is written atomically, mode `0600`, under
  `${XDG_CACHE_HOME:-~/.cache}/linuxdo-mcp/`, never inside the repository.
- Typed failures only: `UpstreamError`, `NotFoundError`, `RateLimitedError`,
  `ChallengeError`, `BrowserUnavailableError`, `AuthRequiredError`,
  `OutboundUrlError`, `ImageTooLargeError`. Anything else escaping the layer is a
  bug.
- This server is read-anonymous. There is no login, no user API key, no write
  path. A route that needs a login raises `AuthRequiredError` and says so.

## Detection

`http.is_challenge(response)` is the single predicate, with two independent
signals:

1. any `cf-mitigated` header, regardless of value;
2. status 401/403, `content-type` starting with `text/html`, and a body
   containing `Just a moment...`, `cf_chl_opt`, or `cf-challenge`.

Check it before status handling. A challenge is not a 403 in the ordinary
sense: retrying it blindly hammers the edge, and the correct response is one
serialized refresh, then a `ChallengeError` naming `doctor --refresh`.

## Acquire, then read

| Phase | Mechanism | Frequency |
| --- | --- | --- |
| Acquire | headful Chromium on a persistent profile, poll `fetch('/latest.json')` until 200, extract `cf_clearance` and cookies | once, then when the cookie stops working |
| Read | `httpx` + stored cookie + stored User-Agent | every tool call |

`session.refresh()` is the only path that starts a browser, and `http.py` calls
it at most once per request, under one `asyncio.Lock`, then retries once. A
second challenge in the same request raises; it does not loop.

Requests challenged in the same burst share one browser run: `Http` records
`Session.generation` before waiting on the lock and refreshes only if it is
unchanged afterwards, so the others retry with the cookie the first one stored.
Without that check the lock still serializes them and the edge sees N solves.

`Session.is_stale()` treats a clearance older than 30 days as a hint, not a
promise, because the forum can revoke it at any time. The transport does not
refresh on staleness — it replays the cookie until linux.do challenges, which
keeps a headless host working past 30 days off a copied cache. `session_status`
reports `stale`, the fingerprint and the age, and whether the browser can run on
this host — never the cookie.

## Auth modes

| Mode | State | Use |
| --- | --- | --- |
| Anonymous + clearance | implemented | every read tool |
| Session cookie for a logged-in account | not implemented | would unlock notifications, bookmarks, private messages |
| Discourse user API key (`User-Api-Key` + `User-Api-Client-Id`) | not implemented | per-user scoped access without a browser jar |
| Admin `Api-Key` + `Api-Username` | out of scope | staff keys; never ask a user for one |

Adding a credential mode is a product decision, not a transport tweak: it needs
its own evidence that the edge accepts that credential, its own
`AuthRequiredError` messages, and its own tests. Do not add one as a fallback
for a failed challenge.

## Failure handling

| Signal | Action |
| --- | --- |
| `cf-mitigated` / interstitial | record the challenge, refresh once, retry once, else `ChallengeError` |
| refresh impossible (no display, no Chromium, no Playwright) | `BrowserUnavailableError` naming the exact install command |
| 401/403 JSON | `AuthRequiredError`; the route wants a login this server does not have |
| 404/410 | `NotFoundError` quoting the path and "deleted, private, or never existed" |
| 3xx | `UpstreamError` naming the `Location`; redirects are never followed |
| 429 / `Retry-After` | `RateLimitedError.retry_after`, default 20s when the header is absent |
| 502/503/504 | three attempts, `0.5 * 2**n` backoff, then `UpstreamError` with status and path |
| non-JSON 2xx | `UpstreamError` quoting the content type |
| body over 8 MiB | `UpstreamError`; check `content-length` before reading |
| host not `linux.do` | `OutboundUrlError` before any request is sent |
| image host not `*.ldstatic.com` over https | `OutboundUrlError`; post images are the one exception, see below |
| image over the byte cap | `ImageTooLargeError`; stream and stop at the cap, never buffer first |
| image body not `image/*` | `UpstreamError` quoting the content type |

Request discipline: `HTTP_LIMITS` is 4 connections, writes do not exist, and
listing responses are cached for 60 s while topic reads are never cached.

Post images (`Http.get_image`) are the only request that leaves `linux.do`. It is
pinned to `*.ldstatic.com` over https because the URL comes from forum content,
and it deliberately does **not** send the clearance cookie: the CDN serves those
files publicly, so sending the credential there would be a leak with no benefit.
Do not route that call through `_url()` or `_headers()`.

## Secret hygiene

`errors.redact()` strips cookie pairs and API-key header values from free text;
`errors.describe_error()` renders an exception chain through it;
`errors.fingerprint()` reports `first4…(len chars)`. Any new log line, error
message, or tool field that could carry a credential must go through those
three functions, and a test must prove a real header string comes out redacted.

## References

Read [references/cf-and-auth.md](references/cf-and-auth.md) for the probe
commands, the acquisition sequence and its failure modes, the Turnstile IPv6
workaround, the cookie-replay contract, and the extension path for a
logged-in credential.
