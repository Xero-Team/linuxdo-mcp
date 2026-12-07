"""The CLI contract: command tree, exit codes, and the flag that selects a site.

Nothing here touches the network: the serving and probing paths are replaced before
they can open a socket, and the payloads the probe would parse are never requested.
"""

from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import TYPE_CHECKING

import pytest
import typer
from typer.testing import CliRunner

from linuxdo_mcp import cli, server, sites
from linuxdo_mcp.transport import TransportError
from linuxdo_mcp.version import __version__

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

runner = CliRunner()
# A linux.do-shaped site that needs no clearance, so the probe path runs offline.
ANONYMOUS = replace(sites.LINUXDO, requires_clearance=False)
# The bind a container normally uses, and the case the CLI has to refuse.
EXPOSED_HOST = "0.0.0.0"  # noqa: S104 - an argument, never a socket this suite opens


@pytest.fixture(autouse=True)
def _unset_site_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """The callback writes LINUXDO_SITE, so every test starts from an unset one."""
    monkeypatch.delenv(sites.SITE_ENV, raising=False)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_a_bare_invocation_serves_over_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli, "_serve", lambda **kwargs: calls.append(kwargs))

    result = runner.invoke(cli.app, [])

    # A host that spawns `linuxdo-mcp` with no arguments must still get a server.
    assert result.exit_code == 0
    assert calls == [{"transport": "stdio"}]


def test_serve_hands_the_bind_and_allowlists_to_the_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli, "_serve", lambda **kwargs: calls.append(kwargs))

    result = runner.invoke(
        cli.app,
        [
            "serve",
            "--transport",
            "streamable-http",
            "--host",
            EXPOSED_HOST,
            "--port",
            "9000",
            "--allowed-host",
            "forum.example:9000",
            "--allowed-origin",
            "https://forum.example",
        ],
    )

    assert result.exit_code == 0
    assert calls == [
        {
            "transport": "streamable-http",
            "host": EXPOSED_HOST,
            "port": 9000,
            "allowed_host": ["forum.example:9000"],
            "allowed_origin": ["https://forum.example"],
        }
    ]


def test_an_exposed_bind_without_allowlists_is_a_usage_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def served(**kwargs: object) -> None:
        raise AssertionError("the server must not start without a trusted host")

    monkeypatch.setattr(server.mcp, "run", served)

    result = runner.invoke(cli.app, ["serve", "-t", "streamable-http", "--host", EXPOSED_HOST])

    assert result.exit_code == 2
    assert "--allowed-host" in result.output


@pytest.mark.parametrize(
    ("host", "hosts", "origins"),
    [
        (
            "127.0.0.1",
            ["127.0.0.1:8000", "localhost:8000"],
            ["http://127.0.0.1:8000", "http://localhost:8000"],
        ),
        (
            "localhost",
            ["localhost:8000", "127.0.0.1:8000"],
            ["http://localhost:8000", "http://127.0.0.1:8000"],
        ),
        ("::1", ["[::1]:8000"], ["http://[::1]:8000"]),
    ],
)
def test_a_loopback_bind_gets_its_own_allowlist(
    host: str, hosts: list[str], origins: list[str]
) -> None:
    security = cli._transport_security(host, 8000, [], [])

    assert security.allowed_hosts == hosts
    assert security.allowed_origins == origins


@pytest.mark.parametrize(
    ("allowed_host", "allowed_origin", "named"),
    [
        ([], ["https://forum.example"], "--allowed-host"),
        (["forum.example:8000"], [], "--allowed-origin"),
    ],
)
def test_an_exposed_bind_names_the_allowlist_it_needs(
    allowed_host: list[str], allowed_origin: list[str], named: str
) -> None:
    with pytest.raises(typer.BadParameter) as excinfo:
        cli._transport_security(EXPOSED_HOST, 8000, allowed_host, allowed_origin)

    assert named in str(excinfo.value)


def test_a_failed_doctor_exits_nonzero(monkeypatch: pytest.MonkeyPatch) -> None:
    # Printing FAILED and exiting 0 would let a script treat a broken
    # connection as healthy.
    async def broken(**kwargs: object) -> bool:
        return False

    monkeypatch.setattr(cli, "_doctor", broken)

    result = runner.invoke(cli.app, ["doctor"])

    assert result.exit_code == 1


@pytest.mark.anyio
async def test_doctor_reports_a_transport_it_cannot_open(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    @asynccontextmanager
    async def broken(site: object) -> AsyncIterator[object]:
        raise TransportError(kind="CurlCffiUnavailable", detail="no curl_cffi here")
        yield  # pragma: no cover - the context manager never yields

    monkeypatch.setattr(server, "open_transport", broken)

    # A missing client is what doctor exists to name; it must not leave as a
    # traceback, and the caller still needs to know the connection is unverified.
    assert await cli._doctor(refresh=False, site=ANONYMOUS) is False
    assert "transport: FAILED" in capsys.readouterr().out


@pytest.mark.anyio
async def test_refresh_on_a_site_with_no_clearance_only_says_so(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli._doctor(refresh=True, probe=False, site=sites.IDCFLARE) is True
    assert "needs no clearance; nothing to refresh" in capsys.readouterr().out


def test_doctor_json_reports_an_anonymous_site_as_healthy() -> None:
    result = runner.invoke(cli.app, ["--site", "idcflare", "doctor", "--json", "--no-probe"])

    assert result.exit_code == 0
    report = json.loads(result.output)
    assert report["site"] == "idcflare"
    assert report["ok"] is True
    assert report["probes"] == []
    assert report["status"]["mode"] == "anonymous"


def test_doctor_without_a_clearance_cannot_verify_the_connection() -> None:
    # The test cache holds no session.json, so linux.do has no clearance to probe with.
    result = runner.invoke(cli.app, ["doctor", "--no-probe"])

    assert result.exit_code == 1
    assert "doctor --refresh" in result.output


def test_status_reports_the_selected_site_as_json() -> None:
    result = runner.invoke(cli.app, ["--site", "idcflare", "status", "--json"])

    assert result.exit_code == 0
    state = json.loads(result.output)
    assert state["site"] == "idcflare"
    assert state["mode"] == "anonymous"
    # The flag has to reach the environment, because everything downstream reads it there.
    assert os.environ[sites.SITE_ENV] == "idcflare"


def test_status_explains_the_session_in_short_lines() -> None:
    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 0
    assert "site:      linux.do (linuxdo)" in result.output
    assert "transport: httpx" in result.output
    assert "mode:      missing" in result.output


def test_an_unknown_site_is_a_usage_error() -> None:
    result = runner.invoke(cli.app, ["--site", "bogus", "status"])

    assert result.exit_code == 2
    assert "is not a known site" in result.output


def test_a_site_named_by_the_environment_is_validated_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(sites.SITE_ENV, "bogus")

    result = runner.invoke(cli.app, ["status"])

    assert result.exit_code == 2
    assert "is not a known site" in result.output


def test_the_version_is_available_as_a_command_and_a_flag() -> None:
    assert runner.invoke(cli.app, ["version"]).output.strip() == __version__
    assert runner.invoke(cli.app, ["--version"]).output.strip() == __version__


def test_an_unknown_command_is_a_usage_error() -> None:
    result = runner.invoke(cli.app, ["browse"])

    assert result.exit_code == 2


def test_the_help_lists_every_command() -> None:
    result = runner.invoke(cli.app, ["--help"])

    assert result.exit_code == 0
    for command in ("serve", "doctor", "status", "version"):
        assert command in result.output
