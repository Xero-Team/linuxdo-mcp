"""Which forum this process reads, and what that forum needs to be read.

One process serves one site, chosen at startup from ``LINUXDO_SITE``. The tool
descriptions, the transport, and the credential layer are all derived from the
:class:`Site` below, so supporting another Discourse forum is an entry in this
table rather than a second code path.

Two properties are not cosmetic:

- ``transport`` selects the HTTP client. A site whose edge inspects the TLS
  fingerprint (idcflare, verified 2026-12-02: ``httpx`` is served a challenge
  where ``curl`` gets 200) has to go through ``curl_cffi``.
- ``requires_clearance`` says whether a Cloudflare clearance is a prerequisite.
  linux.do answers every anonymous JSON request with a challenge, so a browser
  run is mandatory there; idcflare hands out JSON to a plain client, so it has
  no credential and nothing to refresh.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Final, Literal
from urllib.parse import urlparse

SITE_ENV: Final = "LINUXDO_SITE"


@dataclass(frozen=True)
class Site:
    """One Discourse forum this server can be pointed at."""

    key: str
    name: str
    base_url: str
    # Hostname suffixes that serve this forum's uploaded images. A site that keeps
    # uploads on its own host lists that host; linux.do splits them onto a CDN.
    media_hosts: tuple[str, ...]
    # "curl_cffi" when the edge judges the TLS fingerprint, "httpx" otherwise.
    transport: Literal["httpx", "curl_cffi"]
    # True when a Cloudflare clearance has to be obtained and refreshed.
    requires_clearance: bool
    # True when /search.json answers anonymous callers.
    search: bool
    # How many tags the site publishes; guides the caller's min_count/limit.
    tag_scale: int
    # The curl_cffi impersonation target, ignored by the httpx transport.
    impersonate: str = "chrome"

    @property
    def host(self) -> str:
        """The one host a JSON request may name."""
        return urlparse(self.base_url).hostname or ""


LINUXDO: Final = Site(
    key="linuxdo",
    name="linux.do",
    base_url="https://linux.do",
    media_hosts=("ldstatic.com",),
    transport="httpx",
    requires_clearance=True,
    search=False,
    tag_scale=2200,
)

IDCFLARE: Final = Site(
    key="idcflare",
    name="idcflare.com",
    base_url="https://idcflare.com",
    media_hosts=("idcflare.com",),
    transport="curl_cffi",
    requires_clearance=False,
    search=True,
    # The whole tag vocabulary is 17 entries, so no count filter is needed.
    tag_scale=17,
)

SITES: Final[dict[str, Site]] = {site.key: site for site in (LINUXDO, IDCFLARE)}
DEFAULT: Final = LINUXDO


def get(key: str) -> Site:
    """Look a site up by key, naming the alternatives when the key is unknown."""
    try:
        return SITES[key.strip().lower()]
    except KeyError:
        known = ", ".join(sorted(SITES))
        raise ValueError(
            f"{key!r} is not a known site; {SITE_ENV} must be one of: {known}"
        ) from None


def resolve(value: str | None = None) -> Site:
    """The site for this process: the argument, then ``LINUXDO_SITE``, then linux.do.

    A bad value fails here rather than halfway through a tool call, because the
    tool descriptions are built from the result.
    """
    selected = value if value is not None else os.environ.get(SITE_ENV)
    if not selected or not selected.strip():
        return DEFAULT
    return get(selected)


def media_host_allowed(site: Site, host: str) -> bool:
    """Whether an image host belongs to the site's media allowlist."""
    lowered = host.lower()
    return any(
        lowered == allowed or lowered.endswith(f".{allowed}") for allowed in site.media_hosts
    )
