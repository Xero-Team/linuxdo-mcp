"""Get a Cloudflare clearance for a forum with a real browser, once.

linux.do answers every anonymous JSON request with a managed challenge. A real
headful Chromium solves it in a few seconds and leaves ``cf_clearance`` in its
profile; after that the cookie is all an HTTP client needs, so this module runs
rarely and :mod:`linuxdo_mcp.http` does the actual work. The site is a parameter
rather than a constant, so the same fallback serves any forum whose edge
challenges anonymous clients.

Headless Chromium never passes here (verified 2026-12-01: 403 with a valid
clearance on disk), so the browser must have a display.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import socket
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from linuxdo_mcp.errors import BrowserUnavailableError, ChallengeError

if TYPE_CHECKING:
    from linuxdo_mcp import sites

logger = logging.getLogger(__name__)

# Turnstile loads a frame from an IPv6-only host; hosts without IPv6 need the
# name pinned to a Cloudflare IPv4 edge or the challenge never completes.
TURNSTILE_HOST: Final = "brunhild.challenges.cloudflare.com"
CHROME_GLOBS: Final = (
    "~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome",
    "~/.cache/ms-playwright/chromium-*/chrome-linux/chrome",
    "/opt/google/chrome/chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
)
ACQUIRE_TIMEOUT: Final = 90.0
POLL_INTERVAL: Final = 2.0
# A fresh challenge frame reports its size before the widget accepts a click,
# so the first click waits and later ones are spaced out in case it was early.
CLICK_DELAY: Final = 5.0
CLICK_RETRY: Final = 10.0
MAX_CLICKS: Final = 3
# Teardown budget: Chromium usually exits on Browser.close, but a stuck renderer
# can hold the profile lock and hang the whole refresh, so each step is bounded.
REAP_TIMEOUT: Final = 20.0
TERM_TIMEOUT: Final = 5.0
KILL_TIMEOUT: Final = 5.0

_PROBE_SCRIPT = """async () => {
  const r = await fetch('/latest.json', {headers: {Accept: 'application/json'}});
  return r.status;
}"""


@dataclass(frozen=True)
class Clearance:
    """The minimum an HTTP client needs to be treated as the solved browser."""

    user_agent: str
    cookie: str
    acquired_at: str


def find_chrome(explicit: str | None = None) -> Path | None:
    """Locate a Chromium binary: explicit path, ``LINUXDO_CHROME``, then known installs.

    A candidate that is not a file is skipped with a warning rather than ending the
    search, so a stale ``LINUXDO_CHROME`` still leaves the known installs reachable.
    """
    for source, candidate in (
        ("the explicit path", explicit),
        ("LINUXDO_CHROME", os.environ.get("LINUXDO_CHROME")),
    ):
        if candidate:
            path = Path(candidate).expanduser()
            if path.is_file():
                return path
            logger.warning("ignoring %s=%s: not a file, falling back", source, path)
    for pattern in CHROME_GLOBS:
        # Path.glob refuses an absolute pattern on Python 3.13+, so only the
        # tilde form globs; the rest are tested as plain paths.
        if pattern.startswith("~/"):
            for path in sorted(Path.home().glob(pattern.removeprefix("~/")), reverse=True):
                if path.is_file():
                    return path
            continue
        direct = Path(pattern)
        if direct.is_file():
            return direct
    return None


def display_available() -> bool:
    """True when a headful browser can open a window on this host."""
    return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))


def playwright_installed() -> bool:
    """Whether the optional extra that drives Chromium is importable."""
    return importlib.util.find_spec("playwright") is not None


def unavailable_reason(chrome: Path | None) -> str | None:
    """Why the headful fallback cannot run here, or None when it can.

    Checked in the order a refresh would fail. The display case is named apart
    from the rest because an MCP host spawns this server with a filtered
    environment, so a desktop session can still look headless: the fix there is
    to run ``doctor --refresh`` from the user's own shell.
    """
    if chrome is None:
        return (
            "no Chromium binary was found: install Playwright's browser "
            "('uv run playwright install chromium') or set LINUXDO_CHROME"
        )
    if not playwright_installed():
        return (
            "the optional Playwright extra is not installed: install it with "
            "'uv pip install linuxdo-mcp[browser]'"
        )
    if not display_available():
        return (
            "this process has no DISPLAY or WAYLAND_DISPLAY; an MCP host may have "
            "stripped it, so run 'linuxdo-mcp doctor --refresh' from a desktop shell"
        )
    return None


def _turnstile_host_map() -> str | None:
    """Pin the IPv6-only Turnstile host to a reachable IPv4 edge when IPv6 is missing.

    Synchronous by design — a socket probe plus a DNS lookup — so ``acquire`` runs
    it through ``asyncio.to_thread`` instead of stalling every other tool call.
    """
    if _ipv6_reachable():
        return None
    try:
        infos = socket.getaddrinfo("challenges.cloudflare.com", 443, socket.AF_INET)
    except OSError:
        return None
    if not infos:
        return None
    return f"--host-resolver-rules=MAP {TURNSTILE_HOST} {infos[0][4][0]}"


def _ipv6_reachable() -> bool:
    """Whether IPv6 traffic actually leaves this host; a configured stack is not enough."""
    try:
        with socket.create_connection(("2606:4700:4700::1111", 443), timeout=1.5):
            return True
    except OSError:
        return False


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


async def acquire(
    profile_dir: Path,
    *,
    site: sites.Site,
    chrome: Path,
    timeout: float = ACQUIRE_TIMEOUT,
) -> Clearance:
    """Open a headful browser on the persistent profile and wait for the challenge to clear.

    Chromium is launched directly rather than through Playwright's launcher: the
    launcher adds automation flags that this site treats as a signal.
    """
    if not display_available():
        raise BrowserUnavailableError(
            f"{site.name} needs a Cloudflare challenge solved by a real browser window, but "
            "this host has no display. Run 'linuxdo-mcp doctor --refresh' on a desktop "
            "session, or copy the session file from one that has it."
        )
    try:
        from playwright.async_api import async_playwright
    except ImportError as exc:
        raise BrowserUnavailableError(
            "The Cloudflare fallback needs Playwright: install it with "
            "'uv pip install linuxdo-mcp[browser]' and rerun 'linuxdo-mcp doctor --refresh'."
        ) from exc

    profile_dir.mkdir(parents=True, exist_ok=True)
    port = _free_port()
    args = [
        str(chrome),
        "--new-window",
        "--window-size=1100,800",
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    if host_map := await asyncio.to_thread(_turnstile_host_map):
        args.append(host_map)
    args.append("about:blank")

    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL
    )
    try:
        async with async_playwright() as playwright:
            browser = await _connect(playwright, port, timeout)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(site.base_url, wait_until="load", timeout=timeout * 1000)
            await _wait_for_clearance(page, timeout)
            user_agent = await page.evaluate("navigator.userAgent")
            cookies = await context.cookies(site.base_url)
            await _shutdown(context, page, browser)
    finally:
        await _reap(process)

    clearance = next((c for c in cookies if c["name"] == "cf_clearance"), None)
    if clearance is None:
        raise ChallengeError(
            "The browser passed the challenge but stored no cf_clearance cookie. "
            "Rerun 'linuxdo-mcp doctor --refresh'."
        )
    cookie = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
    logger.info("acquired %s clearance for %s", site.name, profile_dir)
    return Clearance(user_agent=user_agent, cookie=cookie, acquired_at=_now())


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


async def _connect(playwright: Any, port: int, timeout: float) -> Any:
    """Attach to the browser once its debugging endpoint answers."""
    deadline = asyncio.get_running_loop().time() + min(20.0, timeout)
    last_error: Exception | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            return await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        except Exception as exc:
            last_error = exc
            await asyncio.sleep(0.5)
    raise BrowserUnavailableError(
        f"The browser started but never accepted a debugging connection: {last_error}"
    )


async def _shutdown(context: Any, page: Any, browser: Any) -> None:
    """Close the browser through CDP so Chromium flushes the cookie jar to disk."""
    try:
        session = await context.new_cdp_session(page)
        await session.send("Browser.close")
    except Exception as exc:
        logger.info("CDP Browser.close failed (%s); closing through the driver instead", exc)
        await browser.close()


async def _reap(process: Any) -> None:
    """Stop Chromium, insisting in stages so a wedged process cannot hang the refresh."""
    if await _exited(process, REAP_TIMEOUT):
        return
    process.terminate()
    if await _exited(process, TERM_TIMEOUT):
        return
    process.kill()
    if not await _exited(process, KILL_TIMEOUT):
        logger.warning("Chromium did not exit after SIGKILL; port and profile may still be held")


async def _exited(process: Any, timeout: float) -> bool:
    try:
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except TimeoutError:
        return False
    return True


async def _wait_for_clearance(page: Any, timeout: float) -> None:
    """Poll the challenge until it clears, ticking its checkbox once it is drawn.

    A fresh profile shows the managed challenge's "Verify you are human" box and
    never clears on its own, so the click is what makes an unattended refresh
    possible. It is attempted until the cross-origin frame finishes loading.
    """
    deadline = asyncio.get_running_loop().time() + timeout
    started = asyncio.get_running_loop().time()
    clicks = 0
    last_click = started
    while asyncio.get_running_loop().time() < deadline:
        try:
            status = await page.evaluate(_PROBE_SCRIPT)
        except Exception:
            status = None
        if status == 200:
            return
        now = asyncio.get_running_loop().time()
        wait = CLICK_DELAY if clicks == 0 else CLICK_RETRY
        if clicks < MAX_CLICKS and now - last_click >= wait and await _click_turnstile(page):
            clicks += 1
            last_click = now
        await asyncio.sleep(POLL_INTERVAL)
    raise ChallengeError(
        "The browser window stayed on the Cloudflare challenge for too long. Solve it once "
        "in that window, then rerun 'linuxdo-mcp doctor --refresh'."
    )


async def _click_turnstile(page: Any) -> bool:
    """Tick the Turnstile checkbox, which lives in a cross-origin frame.

    The widget is a canvas rather than a labelled input, and its frame is
    cross-origin, so the checkbox is clicked by position inside that frame.
    """
    frame = next(
        (candidate for candidate in page.frames if "challenges.cloudflare.com" in candidate.url),
        None,
    )
    if frame is None:
        return False
    try:
        await frame.locator("body").click(position={"x": 20, "y": 33}, timeout=2_000)
    except Exception as exc:
        logger.info("challenge checkbox not clickable yet (%s)", exc)
        return False
    return True
