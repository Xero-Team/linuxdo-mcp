from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from linuxdo_mcp import browser, sites
from linuxdo_mcp.errors import BrowserUnavailableError


class FakeProcess:
    """Stands in for a Chromium process that exits, obeys SIGTERM, or ignores both."""

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour
        self.calls: list[str] = []
        self._done = asyncio.Event()
        if behaviour == "exit":
            # Already gone: wait() returns at once, as it would for a reaped child.
            self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return 0

    def terminate(self) -> None:
        self.calls.append("terminate")
        if self.behaviour == "term":
            self._done.set()

    def kill(self) -> None:
        self.calls.append("kill")
        if self.behaviour != "stuck":
            self._done.set()


@pytest.fixture(autouse=True)
def short_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    """The real budgets are 20 s and 5 s; tests must not wait them out."""
    monkeypatch.setattr(browser, "REAP_TIMEOUT", 0.01)
    monkeypatch.setattr(browser, "TERM_TIMEOUT", 0.01)
    monkeypatch.setattr(browser, "KILL_TIMEOUT", 0.01)


async def reaped(behaviour: str) -> FakeProcess:
    process = FakeProcess(behaviour)
    await browser._reap(process)
    return process


@pytest.mark.anyio
async def test_teardown_sends_no_signal_to_a_process_that_exited() -> None:
    process = await reaped("exit")
    assert process.calls == []


@pytest.mark.anyio
async def test_teardown_escalates_to_sigterm_then_sigkill() -> None:
    process = await reaped("term")
    assert process.calls == ["terminate"]
    stuck = await reaped("kill")
    assert stuck.calls == ["terminate", "kill"]


@pytest.mark.anyio
async def test_teardown_returns_even_when_the_process_ignores_sigkill() -> None:
    started = time.monotonic()
    process = await reaped("stuck")
    # A wedged browser must not hang the refresh forever; every step is bounded.
    assert time.monotonic() - started < 5
    assert process.calls == ["terminate", "kill"]


def test_a_stale_env_path_falls_through_to_known_installs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    install = tmp_path / ".cache/ms-playwright/chromium-1248/chrome-linux64/chrome"
    install.parent.mkdir(parents=True)
    install.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LINUXDO_CHROME", str(tmp_path / "gone/chrome"))
    assert browser.find_chrome() == install


def test_the_explicit_path_wins_over_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chosen = tmp_path / "chrome"
    chosen.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("LINUXDO_CHROME", str(tmp_path / "other-chrome"))
    assert browser.find_chrome(str(chosen)) == chosen


def test_no_browser_anywhere_is_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("LINUXDO_CHROME", raising=False)
    monkeypatch.setattr(browser, "CHROME_GLOBS", ())
    assert browser.find_chrome() is None


def test_absolute_candidates_are_not_globbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Path.glob raises NotImplementedError on an absolute pattern, so a host
    # without Playwright's chromium must still reach the fixed install paths.
    install = tmp_path / "opt/chrome"
    install.parent.mkdir(parents=True)
    install.write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LINUXDO_CHROME", raising=False)
    monkeypatch.setattr(browser, "CHROME_GLOBS", ("/nope/chrome", str(install)))
    assert browser.find_chrome() == install


def test_a_display_is_required_but_not_assumed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert browser.display_available() is False
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert browser.display_available() is True


def test_no_reason_when_the_fallback_can_run(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "playwright_installed", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    assert browser.unavailable_reason(Path("/usr/bin/chrome")) is None


def test_a_missing_binary_is_named_before_the_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "playwright_installed", lambda: True)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    reason = browser.unavailable_reason(None)
    assert reason is not None
    assert "playwright install chromium" in reason
    assert "LINUXDO_CHROME" in reason


def test_a_missing_extra_is_named_before_the_display(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "playwright_installed", lambda: False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    reason = browser.unavailable_reason(Path("/usr/bin/chrome"))
    assert reason is not None
    assert "linuxdo-mcp[browser]" in reason


def test_a_missing_display_points_at_the_mcp_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser, "playwright_installed", lambda: True)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    reason = browser.unavailable_reason(Path("/usr/bin/chrome"))
    # An MCP host spawns the server with a filtered environment, so a desktop
    # session still arrives here with no display; the fix is doctor, not install.
    assert reason is not None
    assert "MCP host" in reason
    assert "doctor --refresh" in reason


@pytest.mark.anyio
async def test_acquire_refuses_without_a_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    with pytest.raises(BrowserUnavailableError) as excinfo:
        await browser.acquire(
            tmp_path / "profile", site=sites.LINUXDO, chrome=Path("/usr/bin/chrome")
        )
    assert "doctor --refresh" in str(excinfo.value)
    assert "copy the session file" in str(excinfo.value)


class FakeLocator:
    """Stands in for the challenge frame's body, recording the click it receives."""

    def __init__(self, clicks: list[dict[str, object]], *, fail: bool = False) -> None:
        self.clicks = clicks
        self.fail = fail

    async def click(self, *, position: dict[str, float], timeout: float) -> None:
        if self.fail:
            raise RuntimeError("the widget has not been drawn yet")
        self.clicks.append({"position": position, "timeout": timeout})


class FakeFrame:
    def __init__(self, url: str, clicks: list[dict[str, object]], *, fail: bool = False) -> None:
        self.url = url
        self.clicks = clicks
        self.fail = fail

    def locator(self, selector: str) -> FakeLocator:
        assert selector == "body"
        return FakeLocator(self.clicks, fail=self.fail)


class FakePage:
    def __init__(self, frames: list[FakeFrame]) -> None:
        self.frames = frames


@pytest.mark.anyio
async def test_click_turnstile_ticks_the_challenge_checkbox() -> None:
    clicks: list[dict[str, object]] = []
    page = FakePage(
        [
            FakeFrame("https://linux.do/", clicks),
            FakeFrame("https://challenges.cloudflare.com/cdn-cgi/challenge-platform", clicks),
        ]
    )
    assert await browser._click_turnstile(page) is True
    assert clicks == [{"position": {"x": 20, "y": 33}, "timeout": 2_000}]


@pytest.mark.anyio
async def test_click_turnstile_retries_while_the_frame_is_still_drawing() -> None:
    clicks: list[dict[str, object]] = []
    page = FakePage([FakeFrame("https://challenges.cloudflare.com/x", clicks, fail=True)])
    assert await browser._click_turnstile(page) is False
    assert clicks == []


@pytest.mark.anyio
async def test_click_turnstile_reports_no_frame_before_the_challenge_loads() -> None:
    assert await browser._click_turnstile(FakePage([])) is False


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
