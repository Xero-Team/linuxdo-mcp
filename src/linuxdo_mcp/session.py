"""Own the one credential a forum may need: where it lives, when it is stale, how it refreshes.

A site whose :attr:`Site.requires_clearance` is false never loads, stores, or
refreshes anything here; :meth:`Session.status` reports that state as
``anonymous`` rather than as a missing cookie, so a caller is not told to fix a
credential that does not exist.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from linuxdo_mcp import browser, sites
from linuxdo_mcp.errors import ChallengeError, fingerprint
from linuxdo_mcp.models import SessionStatus

logger = logging.getLogger(__name__)

CACHE_ENV: Final = "LINUXDO_CACHE_DIR"
# A clearance is long-lived, but a forum can revoke it at any time, so treat an
# older cookie as a hint rather than a promise.
CLEARANCE_SOFT_TTL: Final = 30 * 24 * 3600.0


def cache_dir() -> Path:
    """Where the browser profile and the extracted clearance live, outside the repository."""
    override = os.environ.get(CACHE_ENV)
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_CACHE_HOME") or (Path.home() / ".cache")
    return Path(base) / "linuxdo-mcp"


class Session:
    """One process's identity towards the configured forum.

    Holds the clearance extracted from the browser profile, refreshes it on
    demand, and never hands the raw value to anything except the request headers.
    """

    def __init__(
        self,
        *,
        state_file: Path | None = None,
        profile_dir: Path | None = None,
        chrome: Path | None = None,
        acquire_timeout: float = browser.ACQUIRE_TIMEOUT,
        site: sites.Site | None = None,
    ) -> None:
        self.site = site or sites.DEFAULT
        root = cache_dir()
        self.state_file = state_file or root / "session.json"
        self.profile_dir = profile_dir or root / "chrome-profile"
        self._chrome = chrome
        self._acquire_timeout = acquire_timeout
        self._user_agent: str | None = None
        self._cookie: str | None = None
        self._acquired_at: str | None = None
        self._acquired_ts: float | None = None
        self._last_challenge: str | None = None
        self._generation = 0
        self._lock = asyncio.Lock()
        # A site that needs no clearance must not adopt the other site's cookie:
        # the stored file belongs to whichever cache directory it was written to.
        if self.site.requires_clearance:
            self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        except OSError, ValueError:
            return
        if not isinstance(raw, dict):
            logger.warning("ignoring %s: not a JSON object", self.state_file)
            return
        cookie = raw.get("cookie")
        if isinstance(cookie, str) and cookie:
            self._cookie = cookie
            agent = raw.get("user_agent")
            self._user_agent = agent if isinstance(agent, str) else None
            acquired = raw.get("acquired_at")
            self._acquired_at = acquired if isinstance(acquired, str) else None
            self._acquired_ts = _parse_ts(self._acquired_at)

    @property
    def cookie(self) -> str | None:
        """The clearance cookie header, or None before the first acquisition."""
        return self._cookie

    @property
    def user_agent(self) -> str | None:
        """The browser agent that solved the challenge; reuse it so the edge sees one client."""
        return self._user_agent

    @property
    def generation(self) -> int:
        """How many browser runs this process has completed.

        A caller reads it before waiting on a refresh and compares afterwards: an
        unchanged number means nobody else replaced the cookie in the meantime.
        """
        return self._generation

    def age_seconds(self) -> float | None:
        if self._acquired_ts is None:
            return None
        return max(0.0, time.time() - self._acquired_ts)

    def is_stale(self) -> bool:
        age = self.age_seconds()
        return self._cookie is None or age is None or age > CLEARANCE_SOFT_TTL

    def record_challenge(self) -> None:
        self._last_challenge = datetime.now(UTC).isoformat(timespec="seconds")

    def status(self) -> SessionStatus:
        chrome = self._chrome or browser.find_chrome()
        reason = browser.unavailable_reason(chrome)
        age = self.age_seconds()
        # A site that needs no clearance has no credential to report: `mode` names
        # that state instead of describing an empty session as "missing".
        anonymous = not self.site.requires_clearance
        return SessionStatus(
            site=self.site.key,
            base_url=self.site.base_url,
            transport=self.site.transport,
            mode="anonymous" if anonymous else ("missing" if self._cookie is None else "cleared"),
            cookie_fingerprint=fingerprint(None if anonymous else self._cookie),
            acquired_at=self._acquired_at,
            age_seconds=None if age is None else round(age),
            age=None if age is None else _short_duration(age),
            stale=self._cookie is not None and self.is_stale(),
            browser_available=reason is None,
            browser_unavailable_reason=reason,
            profile_dir=None if anonymous else _display_path(self.profile_dir),
            last_challenge=self._last_challenge,
        )

    async def refresh(self) -> str:
        """Run the browser once and replace the stored clearance. Serialized per process."""
        if not self.site.requires_clearance:
            raise ChallengeError(
                f"{self.site.name} needs no clearance, so there is nothing to refresh."
            )
        async with self._lock:
            return await self._acquire()

    async def _acquire(self) -> str:
        chrome = self._chrome or browser.find_chrome()
        if chrome is None:
            raise ChallengeError(
                f"{self.site.name} challenged this request and no Chromium binary was found. "
                "Install Playwright's browser ('uv run playwright install chromium') or set "
                "LINUXDO_CHROME to a Chrome executable, then run 'linuxdo-mcp doctor --refresh'."
            )
        clearance = await browser.acquire(
            self.profile_dir,
            site=self.site,
            chrome=chrome,
            timeout=self._acquire_timeout,
        )
        self._cookie = clearance.cookie
        self._user_agent = clearance.user_agent
        self._acquired_at = clearance.acquired_at
        self._acquired_ts = _parse_ts(clearance.acquired_at)
        self._generation += 1
        self._write(clearance)
        return clearance.cookie

    def _write(self, clearance: browser.Clearance) -> None:
        payload = {
            "cookie": clearance.cookie,
            "user_agent": clearance.user_agent,
            "acquired_at": clearance.acquired_at,
        }
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        # The pid keeps two processes refreshing at once from interleaving into the
        # same temporary file and publishing a half-written credential.
        tmp = self.state_file.with_suffix(f".{os.getpid()}.tmp")
        data = json.dumps(payload).encode("utf-8")
        # The file is the credential: create it 0600 from the first byte instead of
        # writing it world-readable and narrowing the mode afterwards.
        try:
            descriptor = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(self.state_file)
        finally:
            tmp.unlink(missing_ok=True)


def _parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _display_path(path: Path) -> str:
    """Report a cache path without leaking the user's home directory to a tool result."""
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        return str(path)


def _short_duration(seconds: float) -> str:
    """Render a clearance age as one compact token: 45s, 12m3s, 3h32m, 4d2h."""
    total = int(seconds)
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    if minutes:
        return f"{minutes}m{secs}s"
    return f"{secs}s"
