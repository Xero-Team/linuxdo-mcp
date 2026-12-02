"""Reduce Discourse ``cooked`` HTML to plain text.

One helper, because every post body in this server goes through it. The markup
Discourse emits is predictable: quotes, lightboxes, oneboxes, and images; each
of those carries meaning that survives as text.
"""

from __future__ import annotations

import re

from selectolax.lexbor import LexborHTMLParser

from linuxdo_mcp.models import PostImage

# Elements whose text is navigation or decoration rather than prose.
_DROP = ("script", "style", "svg", "noscript", "button")
# Emoji are rendered as <img> on Discourse but carry no content worth a caller's tokens.
_EMOJI_MARKER = "/images/emoji/"
# Quotes and oneboxes bring the quoted author's avatar along; it is decoration
# like emoji, and it must not occupy an index in Post.images.
_AVATAR_MARKER = "/user_avatar/"


def to_text(cooked: str | None) -> str:
    """Convert a Discourse ``cooked`` fragment to text with links and quotes preserved."""
    if not cooked:
        return ""
    tree = LexborHTMLParser(cooked)
    for tag in _DROP:
        for node in tree.css(tag):
            node.decompose()
    for quote in tree.css("aside.quote"):
        title = quote.css_first(".title")
        author = (title.text(strip=True) if title is not None else "").rstrip(":：")
        body = quote.css_first("blockquote")
        inner = to_text(body.html) if body is not None else ""
        quote.replace_with(f"\n\n> {author}: {inner}\n\n" if author else f"\n\n> {inner}\n\n")
    for lightbox in tree.css("div.lightbox-wrapper"):
        link = lightbox.css_first("a")
        src = link.attrs.get("href") if link is not None else None
        lightbox.replace_with(f"\n\n{src}\n\n" if src else "")
    for image in tree.css("img"):
        src = image.attrs.get("src") or image.attrs.get("data-src") or ""
        alt = image.attrs.get("alt") or ""
        image.replace_with(f"![{alt}]({src})")
    for link in tree.css("a"):
        href = link.attrs.get("href") or ""
        label = link.text(strip=True) or href
        link.replace_with(f"[{label}]({href})" if href else label)
    for br in tree.css("br"):
        br.replace_with("\n")
    for block in tree.css("p, li, div, h1, h2, h3, h4, blockquote"):
        block.insert_after("\n")
    text = tree.body.text(separator="", strip=False) if tree.body is not None else tree.text()
    return _tidy(text)


def images(cooked: str | None) -> list[PostImage]:
    """Every image a post embeds, in document order, with its full-size URL.

    Discourse wraps clickable images in ``div.lightbox-wrapper``: the anchor's
    ``href`` is the original file and the nested ``img`` is a downscaled render.
    Lightboxed images are collected first and decomposed, so the plain ``img``
    pass cannot count the same picture twice.
    """
    if not cooked:
        return []
    tree = LexborHTMLParser(cooked)
    found: list[PostImage] = []
    seen: set[str] = set()
    for lightbox in tree.css("div.lightbox-wrapper"):
        image = lightbox.css_first("img")
        link = lightbox.css_first("a")
        full = (link.attrs.get("href") if link is not None else "") or ""
        thumb = _image_src(image)
        _collect(found, seen, url=full or thumb, thumb=thumb, alt=_image_alt(image))
        lightbox.decompose()
    for image in tree.css("img"):
        _collect(found, seen, url=_image_src(image), thumb=None, alt=_image_alt(image))
    return found


_QUOTE_OPEN = re.compile(r'\[quote(?:="(?P<meta>[^"]*)")?\]')
_QUOTE_CLOSE = re.compile(r"\[/quote\]")
_UPLOAD_LINK = re.compile(r"upload://[^\s)\"']+")
# Discourse's rendered-size suffix on a raw image: ``![alt|690x350](url)``.
_IMAGE_SIZE_HINT = re.compile(r"!\[([^\]\n]*?)\|\d+x\d+\]")


def strip_image_size_hints(markdown: str) -> str:
    """Drop Discourse's ``|WxH`` suffix so a Markdown host renders just the alt text.

    The author's raw Markdown keeps Discourse's extension, but standard Markdown
    reads the whole bracket as alt text, so a renderer shows ``alt|690x350``. The
    dimensions describe the image, not its description.
    """
    return _IMAGE_SIZE_HINT.sub(r"![\1]", markdown)


def unquote(raw: str) -> str:
    """Rewrite Discourse's BBCode quotes as Markdown blockquotes.

    ``raw`` is the author's Markdown, but a quoted reply arrives as
    ``[quote="user, post:3, topic:1"]...[/quote]``. Left alone, a model reads a
    link-shaped token instead of a quotation, so each block becomes ``> `` lines
    with the speaker on top. Lines that are not a block-level quote pass through
    unchanged.
    """
    if "[quote" not in raw:
        return raw
    lines: list[str] = []
    depth = 0
    fenced = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("```"):
            fenced = not fenced
        if fenced or stripped.startswith("```"):
            # A fenced block is literal text: a [quote] shown inside it is not a quote.
            lines.append(f"{'> ' * depth}{line}" if depth else line)
            continue
        opening = _QUOTE_OPEN.fullmatch(stripped)
        if opening is not None:
            depth += 1
            author = _quote_author(opening.group("meta"))
            prefix = "> " * depth
            lines.append(f"{prefix}**{author}**" if author else prefix.rstrip())
        elif _QUOTE_CLOSE.fullmatch(stripped):
            depth = max(0, depth - 1)
        else:
            lines.append(f"{'> ' * depth}{line}" if depth else line)
    return "\n".join(lines)


def _quote_author(meta: str | None) -> str:
    """Pull the username out of ``user, post:3, topic:1, username:user``."""
    if not meta:
        return ""
    for part in meta.split(","):
        key, _, value = part.strip().partition(":")
        if key.strip() == "username" and value.strip():
            return value.strip()
    return meta.split(",", 1)[0].strip()


def resolve_uploads(body: str, images: list[PostImage]) -> str:
    """Replace ``upload://`` short links with the CDN URLs ``images`` already holds.

    The author's Markdown keeps Discourse's short form, which no client can fetch.
    ``images`` is extracted from the same post in document order, so when the two
    lists line up each link can be swapped for the real file without guessing.
    """
    matches = list(_UPLOAD_LINK.finditer(body))
    if not matches or len(matches) != len(images):
        return body
    parts: list[str] = []
    last = 0
    for match, image in zip(matches, images, strict=True):
        parts.append(body[last : match.start()])
        parts.append(image.url)
        last = match.end()
    parts.append(body[last:])
    return "".join(parts)


def _collect(
    found: list[PostImage],
    seen: set[str],
    *,
    url: str,
    thumb: str | None,
    alt: str,
) -> None:
    """Append one image unless it is empty, a duplicate, or decoration."""
    if not url or url in seen or _EMOJI_MARKER in url or _AVATAR_MARKER in url:
        return
    seen.add(url)
    found.append(PostImage(url=url, thumb_url=thumb if thumb and thumb != url else None, alt=alt))


def _image_src(image: object) -> str:
    """The URL Discourse actually rendered; lazy images keep it in ``data-src``."""
    attrs = getattr(image, "attrs", None) or {}
    return attrs.get("src") or attrs.get("data-src") or ""


def _image_alt(image: object) -> str:
    attrs = getattr(image, "attrs", None) or {}
    return attrs.get("alt") or ""


def _tidy(text: str) -> str:
    lines = [line.strip() for line in text.splitlines()]
    collapsed: list[str] = []
    blank = False
    for line in lines:
        if line:
            collapsed.append(line)
            blank = False
        elif not blank and collapsed:
            collapsed.append("")
            blank = True
    return "\n".join(collapsed).strip()
