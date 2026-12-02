"""Typed failures leaving the transport layer, plus secret redaction.

Every caller of this layer gets one of the exceptions below and nothing else.
Anything else leaking out is a bug in the layer, not a supported path.

The messages name the site they came from, because the same process can be
pointed at a different forum: an error that says "linux.do" while reading
idcflare would send a caller looking in the wrong place.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SECRET_NAMES = (
    "cf_clearance",
    "_forum_session",
    "_t",
    "_cfuvid",
    "User-Api-Key",
    "User-Api-Client-Id",
    "Api-Key",
    "X-CSRF-Token",
    "Cookie",
    "Set-Cookie",
)
_REDACT_PATTERNS = (
    re.compile(r"(?i)((?:cf_clearance|_forum_session|_t|_cfuvid)=)[^;\s\"']+"),
    re.compile(r"(?i)((?:User-Api-Key|User-Api-Client-Id|Api-Key|X-CSRF-Token)\s*:\s*)[^\s\"']+"),
    re.compile(r"(?i)((?:authorization|api-key|user-api-key)\"\s*:\s*\")[^\"]+"),
)


def redact(text: str) -> str:
    """Strip cookie and API-key values from free text before it leaves the process."""
    cleaned = text
    for pattern in _REDACT_PATTERNS:
        cleaned = pattern.sub(r"\1<redacted>", cleaned)
    return cleaned


def fingerprint(secret: str | None) -> str:
    """Describe a credential without revealing it: first 4 characters plus length."""
    if not secret:
        return "none"
    return f"{secret[:4]}…({len(secret)} chars)"


class UpstreamError(Exception):
    """The forum failed in a way the caller can only report."""


class NotFoundError(UpstreamError):
    """The requested topic, post, category, or user does not exist or is invisible."""


@dataclass
class RateLimitedError(UpstreamError):
    """The forum asked us to slow down."""

    retry_after: float
    site: str = "the forum"

    def __str__(self) -> str:
        return f"{self.site} rate limited this call; retry in {self.retry_after:.0f}s."


class ChallengeError(UpstreamError):
    """Cloudflare challenged the request instead of letting Discourse answer."""


class AuthRequiredError(UpstreamError):
    """The route needs credentials this process does not have."""


@dataclass
class BrowserUnavailableError(ChallengeError):
    """A challenge needs the browser fallback, and it could not run."""

    reason: str

    def __str__(self) -> str:
        return self.reason


class OutboundUrlError(UpstreamError):
    """A request tried to leave the site's allowlist."""


class ImageTooLargeError(UpstreamError):
    """A media file is bigger than the bytes this call allows."""


def _chain(exc: BaseException) -> list[tuple[str, str]]:
    """The exception chain as (class name, message), outermost first.

    A re-raise with `from None` means "this cause is noise for the caller"; honour
    that instead of appending the context Python still remembers.
    """
    pairs: list[tuple[str, str]] = [(type(exc).__name__, str(exc).strip())]
    cause = exc.__cause__
    if cause is None and not exc.__suppress_context__:
        cause = exc.__context__
    if cause is not None and cause is not exc:
        pairs.append((type(cause).__name__, str(cause).strip()))
    return pairs


def describe_error(exc: BaseException) -> str:
    """Render an exception chain with every credential value stripped.

    Class names stay in: this text is for logs and `doctor`, where the exception
    type is the useful part.
    """
    parts = [f"{name}: {text}" if text else name for name, text in _chain(exc)]
    return redact(": ".join(parts))


def describe_tool_error(exc: BaseException) -> str:
    """Render the same chain for a caller, who cannot act on a Python class name.

    Every tool error therefore reads the same way: plain sentences, no
    `NotFoundError:` in front of them.
    """
    text = ": ".join(part for _, part in _chain(exc) if part)
    return redact(text or type(exc).__name__)


__all__ = [
    "AuthRequiredError",
    "BrowserUnavailableError",
    "ChallengeError",
    "ImageTooLargeError",
    "NotFoundError",
    "OutboundUrlError",
    "RateLimitedError",
    "UpstreamError",
    "describe_error",
    "describe_tool_error",
    "fingerprint",
    "redact",
]
