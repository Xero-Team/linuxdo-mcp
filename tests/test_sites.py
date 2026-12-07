from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from linuxdo_mcp import sites

REPO = Path(__file__).resolve().parent.parent

# Runs one server in a fresh interpreter, because the site is resolved from the
# environment before any tool is described and cannot change inside a process.
_SURFACE = """
import asyncio, json
from mcp import Client
from linuxdo_mcp import server

async def main():
    async with Client(server.mcp) as client:
        tools = (await client.list_tools()).tools
    print(json.dumps({
        "name": server.mcp.name,
        "instructions": server.mcp.instructions,
        "tools": {tool.name: tool.description for tool in tools},
    }, ensure_ascii=False))

asyncio.run(main())
"""


def surface(key: str) -> dict[str, Any]:
    env = {**os.environ, sites.SITE_ENV: key, "PYTHONPATH": str(REPO / "src")}
    completed = subprocess.run(  # noqa: S603 - a fixed script, not caller input
        [sys.executable, "-c", _SURFACE],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(completed.stdout)


def test_the_registry_holds_both_forums_and_defaults_to_linux_do() -> None:
    assert set(sites.SITES) == {"linuxdo", "idcflare"}
    assert sites.DEFAULT is sites.LINUXDO


def test_only_linux_do_needs_a_clearance_and_only_idcflare_answers_search() -> None:
    assert sites.LINUXDO.requires_clearance
    assert not sites.LINUXDO.search
    assert sites.LINUXDO.transport == "httpx"
    assert not sites.IDCFLARE.requires_clearance
    assert sites.IDCFLARE.search
    assert sites.IDCFLARE.transport == "curl_cffi"


def test_a_site_resolves_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(sites.SITE_ENV, " IDCFLARE ")
    assert sites.resolve() is sites.IDCFLARE


def test_no_selection_falls_back_to_linux_do(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(sites.SITE_ENV, raising=False)
    assert sites.resolve() is sites.DEFAULT


# The CLI writes --site to LINUXDO_SITE before importing server, because that module
# resolves the site and freezes it into the tool surface. Only a fresh process sees
# that ordering, so this runs one.
_CLI_SITE = """
import sys
from linuxdo_mcp import cli

try:
    cli.main(["--site", "idcflare", "status", "--json"])
except SystemExit:
    pass

from linuxdo_mcp import server

sys.stderr.write(server.SITE.key)
"""


def test_the_site_flag_reaches_the_server_in_a_fresh_process() -> None:
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    env.pop(sites.SITE_ENV, None)
    completed = subprocess.run(  # noqa: S603 - a fixed script, not caller input
        [sys.executable, "-c", _CLI_SITE],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["site"] == "idcflare"
    assert completed.stderr.strip() == "idcflare"


def test_an_unknown_site_names_the_alternatives() -> None:
    with pytest.raises(ValueError, match="idcflare, linuxdo"):
        sites.get("example")


def test_each_site_owns_its_media_allowlist() -> None:
    assert sites.media_host_allowed(sites.LINUXDO, "cdn3.ldstatic.com")
    assert not sites.media_host_allowed(sites.LINUXDO, "idcflare.com")
    assert sites.media_host_allowed(sites.IDCFLARE, "idcflare.com")
    assert not sites.media_host_allowed(sites.IDCFLARE, "cdn3.ldstatic.com")


def test_the_idcflare_surface_adds_search_and_names_only_itself() -> None:
    data = surface("idcflare")
    assert data["name"] == "idcflare"
    assert "search" in data["tools"]
    assert "linux.do" not in data["instructions"]
    for name, description in data["tools"].items():
        assert "linux.do" not in description, f"{name} describes the wrong forum"


def test_the_linux_do_surface_has_no_search_tool() -> None:
    data = surface("linuxdo")
    assert data["name"] == "linuxdo"
    assert "search" not in data["tools"]
    assert "idcflare" not in data["instructions"]
    for name, description in data["tools"].items():
        assert "idcflare" not in description, f"{name} describes the wrong forum"


def test_the_search_tool_explains_how_to_page_and_where_a_hit_lives() -> None:
    description = surface("idcflare")["tools"]["search"]
    assert "next_page" in description
    assert "topic_id" in description
    assert "get_topic" in description
