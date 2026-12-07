"""Command-line surface: run the MCP server, check the connection, report state.

The MCP surface itself lives in :mod:`linuxdo_mcp.server`. This module only parses
arguments, validates them, and dispatches; it builds no URL and formats no payload.

One ordering rule shapes it: ``server.py`` resolves the site when it is imported and
builds every tool description from the result, so a ``--site`` given on the command
line has to reach ``LINUXDO_SITE`` before ``server`` is imported. The callback does
that, and the commands that need the MCP module import it inside their body.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Final, Literal

import typer
from mcp.server.transport_security import TransportSecuritySettings

from linuxdo_mcp import sites
from linuxdo_mcp.discourse import search as search_mod, topics as topics_mod
from linuxdo_mcp.errors import UpstreamError, describe_error
from linuxdo_mcp.http import Http
from linuxdo_mcp.session import Session
from linuxdo_mcp.transport import TransportError
from linuxdo_mcp.version import __version__

if TYPE_CHECKING:
    from linuxdo_mcp.models import SessionStatus
    from linuxdo_mcp.sites import Site

logger = logging.getLogger(__name__)

Transport = Literal["stdio", "streamable-http"]

# A bind on one of these needs no explicit allowlist: the defaults below cover it.
LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost", "::1"})
# How each loopback host is spelled in the default Host header and browser Origin.
LOOPBACK_NAMES: Final = {
    "127.0.0.1": ("127.0.0.1", "localhost"),
    "localhost": ("localhost", "127.0.0.1"),
    "::1": ("[::1]",),
}

app = typer.Typer(
    no_args_is_help=False,
    help="Read one Discourse forum over MCP, and diagnose how this process reaches it.",
    context_settings={"help_option_names": ["-h", "--help"]},
)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit


@app.callback(invoke_without_command=True)
def _cli(
    ctx: typer.Context,
    site: Annotated[
        str | None,
        typer.Option(
            "--site",
            "-s",
            metavar="KEY",
            help=(
                f"Forum to read: {', '.join(sorted(sites.SITES))}. "
                f"Defaults to {sites.SITE_ENV}, then {sites.DEFAULT.key}."
            ),
        ),
    ] = None,
    version: Annotated[
        bool,
        typer.Option("--version", callback=_print_version, is_eager=True, hidden=True),
    ] = False,
) -> None:
    """Run the MCP server, or one diagnostic command against the selected forum."""
    logging.basicConfig(level=logging.INFO)
    selected = _resolve_site(site)
    # server.py reads this when it is imported and bakes it into the tool surface,
    # so the flag has to land here before any command imports that module.
    os.environ[sites.SITE_ENV] = selected.key
    if ctx.invoked_subcommand is None:
        _serve(transport="stdio")


def _resolve_site(value: str | None) -> Site:
    """Turn the flag or the environment into one site, or a usage error."""
    try:
        return sites.resolve(value)
    except ValueError as exc:
        hint = "--site" if value is not None else sites.SITE_ENV
        raise typer.BadParameter(str(exc), param_hint=hint) from exc


@app.command()
def serve(
    transport: Annotated[
        Transport,
        typer.Option(
            "--transport",
            "-t",
            metavar="TRANSPORT",
            help="MCP transport: stdio for a local host, streamable-http for a remote deploy.",
        ),
    ] = "stdio",
    host: Annotated[str, typer.Option(help="Bind host for streamable-http.")] = "127.0.0.1",
    port: Annotated[int, typer.Option(help="Bind port for streamable-http.")] = 8000,
    allowed_host: Annotated[
        list[str] | None,
        typer.Option(
            metavar="HOST[:PORT]",
            help="Allowed incoming Host header for streamable-http; repeat per trusted host.",
        ),
    ] = None,
    allowed_origin: Annotated[
        list[str] | None,
        typer.Option(
            metavar="ORIGIN",
            help="Allowed browser Origin for streamable-http; repeat per trusted origin.",
        ),
    ] = None,
) -> None:
    """Serve MCP over stdio, or streamable HTTP for a remote deploy."""
    _serve(
        transport=transport,
        host=host,
        port=port,
        allowed_host=allowed_host or [],
        allowed_origin=allowed_origin or [],
    )


def _serve(
    *,
    transport: Transport,
    host: str = "127.0.0.1",
    port: int = 8000,
    allowed_host: list[str] | None = None,
    allowed_origin: list[str] | None = None,
) -> None:
    """Start the MCP server, refusing an exposed bind that names no trusted host."""
    # Imported here, not at module level: server.py resolves the site on import.
    from linuxdo_mcp import server

    if transport == "stdio":
        server.mcp.run()
        return
    server.mcp.run(
        transport=transport,
        host=host,
        port=port,
        transport_security=_transport_security(
            host, port, allowed_host or [], allowed_origin or []
        ),
    )


def _transport_security(
    host: str,
    port: int,
    allowed_host: list[str],
    allowed_origin: list[str],
) -> TransportSecuritySettings:
    """Build the allowlists, refusing a non-loopback bind that supplies none."""
    if host not in LOOPBACK_HOSTS:
        if not allowed_host:
            raise typer.BadParameter(
                "--allowed-host is required when --host is not a loopback address",
                param_hint="--allowed-host",
            )
        if not allowed_origin:
            raise typer.BadParameter(
                "--allowed-origin is required when --host is not a loopback address",
                param_hint="--allowed-origin",
            )
    names = LOOPBACK_NAMES.get(host, ())
    return TransportSecuritySettings(
        allowed_hosts=allowed_host or [f"{name}:{port}" for name in names],
        allowed_origins=allowed_origin or [f"http://{name}:{port}" for name in names],
    )


@app.command()
def doctor(
    refresh: Annotated[
        bool,
        typer.Option(
            "--refresh",
            help=(
                "Open the browser once and replace the stored clearance. A site that needs "
                "no clearance reports that and does nothing."
            ),
        ),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print one JSON document instead of prose."),
    ] = False,
    probe: Annotated[
        bool,
        typer.Option(
            "--probe/--no-probe",
            help="Also request one page, and one search where the site has it.",
        ),
    ] = True,
) -> None:
    """Check that this process reaches the selected forum, and name what is missing."""
    if not asyncio.run(_doctor(refresh=refresh, probe=probe, as_json=as_json)):
        # Printing FAILED and exiting 0 would pass silently in a script.
        raise typer.Exit(code=1)


@dataclass(frozen=True)
class _Probe:
    """One request the doctor made, and what it proved."""

    label: str
    ok: bool
    summary: str


async def _doctor(
    *,
    refresh: bool,
    probe: bool = True,
    as_json: bool = False,
    site: Site | None = None,
) -> bool:
    """Report how this process reaches the forum; False means it could not verify it."""
    selected = site or sites.resolve()
    session = Session(site=selected)
    notes: list[str] = []
    refresh_ok = True

    if refresh and selected.requires_clearance:
        _note("opening a browser to solve the Cloudflare challenge…", notes, as_json=as_json)
        try:
            await session.refresh()
        except UpstreamError as exc:
            refresh_ok = False
            _note(f"refresh: FAILED — {describe_error(exc)}", notes, as_json=as_json)
    elif refresh:
        _note(f"{selected.name} needs no clearance; nothing to refresh.", notes, as_json=as_json)

    status = session.status()
    cleared = not selected.requires_clearance or status.mode == "cleared"
    probes: list[_Probe] = []
    if probe and cleared:
        probes = await _probe(selected, session)
    ok = refresh_ok and cleared and all(result.ok for result in probes)

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "site": selected.key,
                    "ok": ok,
                    "refresh_ok": refresh_ok,
                    "notes": notes,
                    "status": status.model_dump(),
                    "probes": [
                        {"label": result.label, "ok": result.ok, "summary": result.summary}
                        for result in probes
                    ],
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return ok

    typer.echo(_render_status(status, selected))
    for result in probes:
        typer.echo(f"{result.label}: {'OK' if result.ok else 'FAILED'} — {result.summary}")
        if not result.ok and result.label == "edge probe" and selected.requires_clearance:
            typer.echo("Run 'linuxdo-mcp doctor --refresh' to solve the challenge again.")
    if not cleared:
        typer.echo("Run 'linuxdo-mcp doctor --refresh' in a desktop session to store a clearance.")
    return ok


async def _probe(site: Site, session: Session) -> list[_Probe]:
    """Request one page and, where the site has search, one search; report each."""
    # Imported here, not at module level: server.py resolves the site on import.
    from linuxdo_mcp import server

    results: list[_Probe] = []
    try:
        async with server.open_transport(site) as transport:
            http = Http(transport, session, site=site)
            try:
                page = await topics_mod.latest(http)
            except UpstreamError as exc:
                results.append(_Probe("edge probe", False, describe_error(exc)))
                return results
            results.append(
                _Probe("edge probe", True, f"/latest.json returned {len(page.topics)} topics")
            )
            if not site.search:
                return results
            try:
                found = await search_mod.search(http, "test")
            except UpstreamError as exc:
                results.append(_Probe("search probe", False, describe_error(exc)))
                return results
            results.append(
                _Probe("search probe", True, f"/search.json returned {len(found.hits)} posts")
            )
    except TransportError as exc:
        # A client that cannot even be created (curl_cffi absent) is exactly what
        # this command exists to report, so it must not escape as a traceback.
        results.append(_Probe("transport", False, describe_error(exc)))
    return results


@app.command()
def status(
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Print SessionStatus as one JSON document."),
    ] = False,
) -> None:
    """Report the stored session without contacting the forum."""
    selected = sites.resolve()
    state = Session(site=selected).status()
    if as_json:
        typer.echo(json.dumps(state.model_dump(), indent=2, ensure_ascii=False))
        return
    typer.echo(_render_status(state, selected))


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(__version__)


def _note(text: str, notes: list[str], *, as_json: bool) -> None:
    """Record a progress or failure line, and show it now unless JSON owns stdout."""
    notes.append(text)
    if not as_json:
        typer.echo(text)


def _render_status(state: SessionStatus, site: Site) -> str:
    """Report the session as short lines; ``--json`` carries the same facts."""
    lines = [
        f"site:      {site.name} ({site.key})",
        f"base:      {state.base_url}",
        f"transport: {state.transport}",
        f"mode:      {state.mode}",
    ]
    if state.mode == "cleared":
        age = state.age if state.age is not None else "age unknown"
        stale = ", stale" if state.stale else ""
        lines.append(f"clearance: {state.cookie_fingerprint}, {age}{stale}")
    browser = (
        "available"
        if state.browser_available
        else (state.browser_unavailable_reason or "unavailable")
    )
    lines.append(f"browser:   {browser}")
    if state.profile_dir:
        lines.append(f"profile:   {state.profile_dir}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    """Console-script entry point; ``argv`` lets tests drive the app without a subprocess."""
    app(args=argv)
