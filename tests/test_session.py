from __future__ import annotations

import asyncio
import json
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from linuxdo_mcp import browser, sites
from linuxdo_mcp.errors import ChallengeError
from linuxdo_mcp.session import Session, _display_path


def make_session(tmp_path: Path, site: sites.Site | None = None) -> Session:
    return Session(
        state_file=tmp_path / "session.json",
        profile_dir=tmp_path / "chrome-profile",
        site=site,
    )


def write_state(path: Path, *, days_old: float, cookie: str = "cf_clearance=stub") -> None:
    acquired = datetime.now(UTC) - timedelta(days=days_old)
    path.write_text(
        json.dumps(
            {
                "cookie": cookie,
                "user_agent": "agent/1",
                "acquired_at": acquired.isoformat(timespec="seconds"),
            }
        ),
        encoding="utf-8",
    )


@pytest.fixture
def browser_runs(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Replace the browser with a counter; nothing here opens a window."""
    runs: list[int] = []

    monkeypatch.setattr(browser, "find_chrome", lambda explicit=None: Path("/usr/bin/chrome"))

    async def acquire(
        profile_dir: Path,
        *,
        site: sites.Site,
        chrome: Path,
        timeout: float,  # noqa: ASYNC109 - mirrors browser.acquire's signature
    ) -> Any:
        runs.append(1)
        assert site is sites.LINUXDO
        return browser.Clearance(
            user_agent=f"agent/{len(runs)}",
            cookie=f"cf_clearance=run{len(runs)}",
            acquired_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    monkeypatch.setattr(browser, "acquire", acquire)
    return runs


def test_a_missing_clearance_is_missing_not_stale(tmp_path: Path) -> None:
    status = make_session(tmp_path).status()
    assert status.mode == "missing"
    # Nothing to call stale: the answer is that no credential exists at all.
    assert status.stale is False
    assert status.acquired_at is None


def test_a_non_object_state_file_is_ignored(tmp_path: Path) -> None:
    # A truncated or hand-edited cache file must not crash the process at startup.
    (tmp_path / "session.json").write_text("[1, 2, 3]", encoding="utf-8")
    assert make_session(tmp_path).status().mode == "missing"


def test_a_site_without_a_clearance_reports_itself_anonymous(
    tmp_path: Path,
) -> None:  # A linux.do cookie may sit in the same cache directory; it belongs to that
    # site, so an idcflare session must not adopt or report it.
    write_state(tmp_path / "session.json", days_old=1)
    status = make_session(tmp_path, sites.IDCFLARE).status()
    assert status.mode == "anonymous"
    assert status.transport == "curl_cffi"
    assert status.cookie_fingerprint == "none"
    assert status.acquired_at is None
    assert status.age_seconds is None
    assert status.profile_dir is None


@pytest.mark.anyio
async def test_refreshing_a_site_that_needs_no_clearance_is_refused(
    tmp_path: Path, browser_runs: list[int]
) -> None:
    session = make_session(tmp_path, sites.IDCFLARE)
    with pytest.raises(ChallengeError, match="nothing to refresh"):
        await session.refresh()
    assert browser_runs == []


def test_a_fresh_clearance_is_not_stale(tmp_path: Path) -> None:
    write_state(tmp_path / "session.json", days_old=1)
    status = make_session(tmp_path).status()
    assert status.mode == "cleared"
    assert status.stale is False
    assert status.age_seconds == pytest.approx(24 * 3600, abs=120)


def test_a_month_old_clearance_is_stale_but_still_loaded(tmp_path: Path) -> None:
    write_state(tmp_path / "session.json", days_old=31)
    status = make_session(tmp_path).status()
    # Stale is a hint for the caller, not a refusal: the cookie stays loaded and
    # keeps being replayed until linux.do actually challenges.
    assert status.mode == "cleared"
    assert status.stale is True


def test_status_never_echoes_the_credential(tmp_path: Path) -> None:
    clearance = "cf_clearance=0123456789abcdef"
    write_state(tmp_path / "session.json", days_old=1, cookie=clearance)
    dumped = make_session(tmp_path).status().model_dump_json()
    assert "0123456789abcdef" not in dumped
    assert "cf_c…(" in dumped


def test_status_reports_why_a_refresh_cannot_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "find_chrome", lambda explicit=None: None)
    status = make_session(tmp_path).status()
    assert status.browser_available is False
    assert status.browser_unavailable_reason is not None
    assert "Chromium" in status.browser_unavailable_reason


def test_status_is_quiet_when_a_refresh_can_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "find_chrome", lambda explicit=None: Path("/usr/bin/chrome"))
    monkeypatch.setattr(browser, "playwright_installed", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    status = make_session(tmp_path).status()
    assert status.browser_available is True
    assert status.browser_unavailable_reason is None


@pytest.mark.anyio
async def test_refresh_stores_the_clearance_privately(
    tmp_path: Path, browser_runs: list[int]
) -> None:
    session = make_session(tmp_path)
    cookie = await session.refresh()
    assert cookie == "cf_clearance=run1"
    assert session.cookie == "cf_clearance=run1"
    assert session.user_agent == "agent/1"
    state = tmp_path / "session.json"
    assert json.loads(state.read_text(encoding="utf-8"))["cookie"] == cookie
    # The state file is the credential; nobody else may read it.
    assert stat.S_IMODE(state.stat().st_mode) == 0o600


@pytest.mark.anyio
async def test_each_browser_run_advances_the_generation(
    tmp_path: Path, browser_runs: list[int]
) -> None:
    session = make_session(tmp_path)
    assert session.generation == 0
    await session.refresh()
    assert session.generation == 1
    await session.refresh()
    assert session.generation == 2
    assert len(browser_runs) == 2


@pytest.mark.anyio
async def test_refresh_is_serialized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tmp_path.joinpath("session.json").write_text("{}", encoding="utf-8")
    active: list[int] = []
    peak = 0

    async def acquire(
        profile_dir: Path,
        *,
        site: sites.Site,
        chrome: Path,
        timeout: float,  # noqa: ASYNC109 - mirrors browser.acquire's signature
    ) -> Any:
        nonlocal peak
        active.append(1)
        peak = max(peak, len(active))
        await asyncio.sleep(0.01)
        active.pop()
        return browser.Clearance(
            user_agent="agent/1",
            cookie="cf_clearance=run1",
            acquired_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )

    monkeypatch.setattr(browser, "find_chrome", lambda explicit=None: Path("/usr/bin/chrome"))
    monkeypatch.setattr(browser, "acquire", acquire)
    session = make_session(tmp_path)
    await asyncio.gather(session.refresh(), session.refresh())
    assert peak == 1


@pytest.mark.anyio
async def test_no_browser_binary_is_an_actionable_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser, "find_chrome", lambda explicit=None: None)
    with pytest.raises(ChallengeError) as excinfo:
        await make_session(tmp_path).refresh()
    assert "playwright install chromium" in str(excinfo.value)
    assert "LINUXDO_CHROME" in str(excinfo.value)


def test_the_profile_path_is_home_relative() -> None:
    inside = Path.home() / ".cache" / "linuxdo-mcp" / "chrome-profile"
    assert _display_path(inside) == "~/.cache/linuxdo-mcp/chrome-profile"
    # A path outside home has no safe prefix to strip; report it as-is.
    assert _display_path(Path("/opt/linuxdo-mcp")) == "/opt/linuxdo-mcp"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
