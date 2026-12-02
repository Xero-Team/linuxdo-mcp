# Cloudflare, clearance, and the browser fallback

Facts here come from `README.md`, `browser.py`, and `session.py` as implemented on
2026-12-01, plus the probes listed below. Re-probe before contradicting them.

## Probe before changing the transport

```bash
# 1. Is the edge challenging right now? Look at status and headers, not the body.
curl -sS -o /dev/null -D - 'https://linux.do/latest.json' \
  -H 'Accept: application/json' -H 'Accept-Language: zh-CN,zh;q=0.9' | head -20

# 2. Does the stored clearance still pass?
curl -sS -o /dev/null -w '%{http_code}\n' 'https://linux.do/latest.json' \
  -H "Cookie: $(jq -r .cookie ~/.cache/linuxdo-mcp/session.json)" \
  -H "User-Agent: $(jq -r .user_agent ~/.cache/linuxdo-mcp/session.json)"

# 3. Is the JSON path alive at all? Same code path, public Discourse.
curl -sS 'https://try.discourse.org/latest.json' | head -c 200

# 4. What does this process think its state is?
uv run linuxdo-mcp doctor
```

Observed 2026-12-01: step 1 returns `403` with `cf-mitigated: challenge` and an
HTML body titled `Just a moment...`; step 2 with a valid clearance returns `200`;
step 3 returns JSON. Browser headers alone, `curl_cffi` impersonation, and
headless Chromium all still return 403.

## Detection contract

```python
_CHALLENGE_MARKERS = (b"Just a moment...", b"cf_chl_opt", b"cf-challenge")


def is_challenge(response: httpx.Response) -> bool:
    if response.headers.get("cf-mitigated"):
        return True
    if response.status_code not in {401, 403}:
        return False
    if not response.headers.get("content-type", "").startswith("text/html"):
        return False
    return any(marker in response.content[:4096] for marker in _CHALLENGE_MARKERS)
```

Two properties matter and both have tests in `tests/test_http.py`: a challenge
can arrive as `200` with `cf-mitigated`, and a plain JSON 403 must **not** be
treated as a challenge (it is `AuthRequiredError`).

## Acquisition sequence

1. `Session.refresh()` holds an `asyncio.Lock`, and `http.py` additionally
   compares `Session.generation` before and after taking its own lock: callers
   that were challenged together produce one browser run, not four. The others
   retry with the cookie the first one just stored.
2. `browser.find_chrome()` resolves an explicit path, then `LINUXDO_CHROME`, then
   known installs (Playwright's `chromium-*`, `/opt/google/chrome/chrome`,
   `/usr/bin/chromium`).
3. `browser.display_available()` requires `DISPLAY` or `WAYLAND_DISPLAY`. Without
   one, acquisition raises `BrowserUnavailableError` telling the user to run
   `doctor --refresh` on a desktop session or copy the cache directory.
4. Chromium is launched **directly** with `--user-data-dir=<profile>` and
   `--remote-debugging-port=<free port>`. Playwright only attaches with
   `connect_over_cdp`; its launcher adds automation flags this site flags.
5. The page loads `https://linux.do`, and `_wait_for_clearance` polls an in-page
   `fetch('/latest.json')` every 2 s until it returns 200, for up to 90 s.
6. Cookies come from the browser context; `cf_clearance` must be present, and the
   whole cookie header plus `navigator.userAgent` are stored.
7. The browser is closed through a CDP `Browser.close` so Chromium flushes its
   jar, then the process is reaped in bounded stages: 20 s to exit on its own, 5 s
   after `SIGTERM`, 5 s after `SIGKILL`. A wedged renderer holds the profile lock
   and would otherwise hang the refresh — and, since this runs inside a tool
   call, every other request with it.

`find_chrome` skips a candidate that is not a file with a warning instead of
giving up, so a stale `LINUXDO_CHROME` still leaves the known installs reachable.

The stored User-Agent is not cosmetic: the edge ties the clearance to it, so
`http._headers()` sends the stored agent, not `DEFAULT_HEADERS`'.

### Turnstile and IPv6

`brunhild.challenges.cloudflare.com` is IPv6-only. On a host without working IPv6
the challenge never completes, so `_turnstile_host_map()` resolves
`challenges.cloudflare.com` over IPv4 and adds
`--host-resolver-rules=MAP brunhild.challenges.cloudflare.com <ipv4>`. Do not
delete this as noise; without it acquisition hangs on IPv4-only networks.

The probe and the lookup are blocking sockets, so `acquire` runs them through
`asyncio.to_thread`: the whole point of the two-phase transport is that reads
never queue behind the browser, and a 1.5 s IPv6 probe on the loop would do
exactly that.

## Credential storage

```text
${XDG_CACHE_HOME:-$HOME/.cache}/linuxdo-mcp/
├── session.json      # {"cookie": "...", "user_agent": "...", "acquired_at": "ISO 8601"}
└── chrome-profile/   # Chromium user-data-dir; makes repeat solves cheap
```

`LINUXDO_CACHE_DIR` overrides the root. `_write()` writes a `.tmp` with mode
`0600` and `replace()`s the target, so a torn write cannot leave a half
credential. `CLEARANCE_SOFT_TTL` is 30 days: past it `is_stale()` returns true,
which `session_status` reports as `"stale": true`.

Staleness is a report, not a trigger. The transport has no proactive refresh: it
keeps replaying a stored cookie until linux.do actually challenges, then takes the
browser once. That matters on a headless host, where the copied cache is the only
credential and it outlives 30 days — refreshing up front would turn a working
cookie into a hard `BrowserUnavailableError`. `doctor --refresh` is the explicit
way to replace it.

## Doctor

```console
$ uv run linuxdo-mcp doctor            # state, fingerprint, age, browser availability
$ uv run linuxdo-mcp doctor --refresh  # open the browser once, replace the clearance
```

`doctor` prints `SessionStatus` as JSON and then probes `/latest.json` when the
mode is `cleared`, printing `edge probe: OK — /latest.json returned N topics` or
the redacted failure. It never prints the cookie.

On a headless server the practical path is: solve once on a desktop, copy
`~/.cache/linuxdo-mcp/` over, keep the same User-Agent. The cache directory is a
credential; do not commit it, sync it to a shared host, or include it in an
issue.

## Extension path: a logged-in credential

Only if the product needs notifications, bookmarks, or replies. Evidence is
required before code: prove that a `User-Api-Key` + `User-Api-Client-Id` pair or
a logged-in cookie jar is accepted by the edge *and* by Discourse on linux.do.
Writes additionally need `X-CSRF-Token` from `GET /session/csrf.json`, and the
route must stay absent from `tools/list` unless the credential is present. Do not
smuggle a credential in as a challenge fallback.

## Known implementations worth reading

| Project | Route taken |
| --- | --- |
| `discourse/discourse-mcp` | official MCP server; user API key or admin key auth pairs; read-only by default |
| `mrsxs/linuxdo-mcp`, `linuxdo` npm CLI | TLS fingerprint → Playwright → real Chrome CDP ladder, guided key minting, `doctor --verify-api` |
| `Sakura-Byte/discourse-mcp` | curl-impersonate for Cloudflare-protected forums |
| `AshDevFr/discourse-mcp-server` | early Discourse MCP server referenced on linux.do |

They inform the ladder; this repository's measured result is that only a headful
browser clears linux.do, so do not port their headless defaults.

## Untested hypotheses

State these as hypotheses until a probe settles them:

- Whether a clearance survives more than a month of inactivity.
- Whether the Turnstile IPv4 pin still holds if Cloudflare moves the host.
- Whether `connect.linux.do` accepts the same clearance.
