from __future__ import annotations

import pytest

from linuxdo_mcp.errors import (
    ChallengeError,
    NotFoundError,
    describe_error,
    fingerprint,
    redact,
)


def test_describe_error_keeps_a_useful_cause() -> None:
    try:
        try:
            raise NotImplementedError("no browser here")
        except NotImplementedError as exc:
            raise ChallengeError("cannot acquire a clearance") from exc
    except ChallengeError as exc:
        text = describe_error(exc)
    assert text.startswith("ChallengeError: cannot acquire a clearance")
    assert "NotImplementedError: no browser here" in text


def test_describe_error_drops_a_suppressed_cause() -> None:
    try:
        try:
            raise NotFoundError("linux.do returned HTTP 404 for /u/x.json: deleted")
        except NotFoundError:
            raise NotFoundError("No linux.do user named 'x'") from None
    except NotFoundError as exc:
        text = describe_error(exc)
    assert text == "NotFoundError: No linux.do user named 'x'"


def test_redact_strips_cookie_values() -> None:
    text = "Cookie: cf_clearance=abc123; _forum_session=def456; _t=zzz"
    cleaned = redact(text)
    assert "abc123" not in cleaned
    assert "def456" not in cleaned
    assert "zzz" not in cleaned
    assert "cf_clearance=<redacted>" in cleaned


def test_redact_strips_user_api_keys() -> None:
    cleaned = redact("User-Api-Key: secret-value-here")
    assert "secret-value-here" not in cleaned
    assert "User-Api-Key: <redacted>" in cleaned


def test_redact_leaves_ordinary_text_alone() -> None:
    text = "linux.do returned HTTP 429; retry in 37s."
    assert redact(text) == text


def test_fingerprint_names_no_secret() -> None:
    assert fingerprint(None) == "none"
    assert fingerprint("") == "none"
    material = "cf_clearance" + "=abcdef"
    shown = fingerprint(material)
    assert shown == f"cf_c…({len(material)} chars)"
    assert "abcdef" not in shown


@pytest.mark.parametrize("empty", [None, ""])
def test_fingerprint_of_nothing_is_none(empty: str | None) -> None:
    assert fingerprint(empty) == "none"
