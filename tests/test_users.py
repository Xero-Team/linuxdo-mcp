from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from linuxdo_mcp import sites
from linuxdo_mcp.discourse import users
from linuxdo_mcp.errors import NotFoundError
from linuxdo_mcp.http import Http
from linuxdo_mcp.models import User, UserSummary

FIXTURES = Path(__file__).parent / "fixtures"


class StubSession:
    cookie = "cf_clearance=stub"
    user_agent = "stub/1"

    def record_challenge(self) -> None:
        return None

    async def refresh(self) -> str:
        raise AssertionError("a fixture test must never refresh the session")


def fixture(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def routed(routes: dict[str, dict[str, Any]], *, site: Any = None) -> tuple[Http, list[str]]:
    """Serve one payload per path, and record the paths actually requested."""
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        # raw_path keeps percent-encoding, so a test can prove what left the client.
        seen.append(request.url.raw_path.decode())
        payload = routes.get(request.url.path)
        if payload is None:
            return httpx.Response(404, json={"errors": [], "error_type": "not_found"})
        return httpx.Response(200, json=payload, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Http(client, StubSession(), site=site), seen  # type: ignore[arg-type]


def profile_routes() -> dict[str, dict[str, Any]]:
    profile = fixture("user.json")
    handle = profile["user"]["username"]
    return {
        f"/u/{handle}.json": profile,
        f"/u/{handle}/summary.json": fixture("user_summary.json"),
    }


def handle() -> str:
    return fixture("user.json")["user"]["username"]


@pytest.mark.anyio
async def test_profile_maps_the_core_fields() -> None:
    http, seen = routed(profile_routes())
    user = await users.get(http, handle())
    raw = fixture("user.json")["user"]
    assert isinstance(user, User)
    assert user.id == raw["id"]
    assert user.username == raw["username"]
    assert user.created_at == raw["created_at"]
    assert user.trust_level == raw["trust_level"]
    assert user.time_read_seconds == raw["time_read"]
    # A profile-only read must not spend the second upstream call.
    assert seen == [f"/u/{handle()}.json"]
    assert user.summary is None
    assert user.recent_topics is None


@pytest.mark.anyio
async def test_summary_adds_totals_and_recent_topics() -> None:
    http, seen = routed(profile_routes())
    user = await users.get(http, handle(), include_summary=True)
    raw = fixture("user_summary.json")
    assert seen == [f"/u/{handle()}.json", f"/u/{handle()}/summary.json"]
    assert isinstance(user.summary, UserSummary)
    assert user.summary.post_count == raw["user_summary"]["post_count"]
    assert user.summary.likes_received == raw["user_summary"]["likes_received"]
    assert user.summary.time_read_seconds == raw["user_summary"]["time_read"]
    assert user.recent_topics
    assert len(user.recent_topics) == len(raw["topics"])
    first = user.recent_topics[0]
    assert first.id == raw["topics"][0]["id"]
    assert first.posts_count == raw["topics"][0]["posts_count"]
    # The summary cards are sparser than a listing row: these fields are absent
    # upstream, so the model reports None rather than inventing a zero.
    assert first.views is None
    assert first.reply_count is None
    assert first.last_posted_at is None


@pytest.mark.anyio
async def test_a_summary_card_without_posts_count_stays_null() -> None:
    handle_name = handle()
    http, _ = routed(
        {
            f"/u/{handle_name}.json": fixture("user.json"),
            f"/u/{handle_name}/summary.json": {
                "user_summary": {},
                "topics": [{"id": 9, "title": "t", "created_at": "2026-12-01T00:00:00.000Z"}],
            },
        }
    )
    user = await users.get(http, handle_name, include_summary=True)
    assert user.recent_topics is not None
    # A card that omits the count must not read as a topic with zero replies.
    assert user.recent_topics[0].posts_count is None


@pytest.mark.anyio
async def test_absent_summary_fields_stay_none_not_zero() -> None:
    handle_name = handle()
    http, _ = routed(
        {
            f"/u/{handle_name}.json": fixture("user.json"),
            f"/u/{handle_name}/summary.json": {
                "user_summary": {"topic_count": 2, "can_see_summary_stats": False},
                "topics": [],
            },
        }
    )
    user = await users.get(http, handle_name, include_summary=True)
    assert user.summary is not None
    # Discourse omits trust-level gated stats for anonymous callers; the model
    # must report "not returned" rather than inventing a zero.
    assert user.summary.topic_count == 2
    assert user.summary.post_count is None
    assert user.summary.likes_received is None
    assert user.recent_topics == []


@pytest.mark.anyio
async def test_unknown_user_is_reported_as_not_found() -> None:
    http, _ = routed({})
    with pytest.raises(NotFoundError) as excinfo:
        await users.get(http, "nonexistent-user-zzz")
    # The message must talk about users, not about deleted posts.
    assert "No linux.do user named 'nonexistent-user-zzz'" in str(excinfo.value)
    assert "deleted" not in str(excinfo.value)


@pytest.mark.anyio
async def test_the_unknown_user_message_names_the_site_being_read() -> None:
    http, _ = routed({}, site=sites.IDCFLARE)
    with pytest.raises(NotFoundError) as excinfo:
        await users.get(http, "nonexistent-user-zzz")
    # An error that says linux.do while reading idcflare sends the caller to the
    # wrong forum.
    assert "idcflare.com" in str(excinfo.value)
    assert "linux.do" not in str(excinfo.value)


@pytest.mark.anyio
async def test_handle_is_escaped_in_the_path() -> None:
    http, seen = routed({})
    with pytest.raises(NotFoundError):
        await users.get(http, "a b/../c")
    # The username must not be able to climb out of /u/.
    assert seen == ["/u/a%20b%2F..%2Fc.json"]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"
