"""Category and tag lookup: the anonymous substitute for search on linux.do.

`/search.json` answers `{"error_type": "not_logged_in"}` for anonymous callers
(verified 2026-12-01), so discovery starts from categories and tags instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

from linuxdo_mcp.models import Category, CategoryCatalog, TagCatalog, TagInfo

CATEGORIES_TTL = 600.0
TAGS_TTL = 600.0


async def list_categories(http: Http) -> CategoryCatalog:
    """Read ``/categories.json``; the ids and slugs every other call needs.

    Subcategories are requested too: a topic can carry a subcategory id the
    top-level list never showed, and its route needs the parent slug
    (``/c/feedback/announcement/49.json``). Flattening both levels here is what
    lets ``browse_topics(sort="category")`` reach every id a post mentions.
    """
    payload = await http.get_json(
        "/categories.json",
        params={"include_subcategories": "true"},
        ttl=CATEGORIES_TTL,
    )
    top = (payload.get("category_list") or {}).get("categories") or []
    categories: list[Category] = []
    for item in top:
        parent = _category(item)
        categories.append(parent)
        categories.extend(
            _category(sub, parent_id=parent.id) for sub in item.get("subcategory_list") or []
        )
    return CategoryCatalog(categories=categories, total=len(categories))


async def list_tags(
    http: Http,
    *,
    query: str | None = None,
    min_count: int = 0,
    limit: int = 100,
) -> TagCatalog:
    """Read ``/tags.json`` and narrow it, because linux.do sends every tag.

    The band is ~2200 tags and upstream order is not by popularity, so this
    sorts by count and trims; ``total`` and ``matched`` tell the caller what the
    filters and the limit removed.
    """
    payload = await http.get_json("/tags.json", ttl=TAGS_TTL)
    tags = [_tag(item) for item in payload.get("tags") or []]
    total = len(tags)
    if query:
        needle = query.casefold()
        tags = [
            tag for tag in tags if needle in tag.slug.casefold() or needle in tag.name.casefold()
        ]
    if min_count > 0:
        tags = [tag for tag in tags if tag.count >= min_count]
    tags.sort(key=lambda tag: (-tag.count, tag.slug))
    matched = len(tags)
    return TagCatalog(tags=tags[:limit], total=total, matched=matched)


def _category(raw: dict[str, Any], *, parent_id: int | None = None) -> Category:
    description = raw.get("description_text") or raw.get("description") or ""
    return Category(
        id=raw["id"],
        name=raw.get("name") or "",
        slug=raw.get("slug") or "",
        color=_hex_color(raw.get("color")),
        text_color=_hex_color(raw.get("text_color")),
        topic_count=raw.get("topic_count") or 0,
        post_count=raw.get("post_count"),
        position=raw.get("position"),
        read_restricted=bool(raw.get("read_restricted")),
        description=description.strip(),
        parent_category_id=raw.get("parent_category_id") or parent_id,
    )


def _tag(raw: dict[str, Any]) -> TagInfo:
    description = raw.get("description")
    return TagInfo(
        name=raw.get("name") or raw.get("slug") or "",
        slug=raw.get("slug") or raw.get("name") or "",
        count=raw.get("count") or 0,
        description=description.strip() if isinstance(description, str) else "",
    )


def _hex_color(value: Any) -> str | None:
    """Discourse sends colours as bare hex; keep them as ``#rrggbb`` for callers."""
    if not isinstance(value, str) or not value:
        return None
    return f"#{value}" if not value.startswith("#") else value
