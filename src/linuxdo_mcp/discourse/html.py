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
    # Indentation is the code's content, and the line-oriented passes below strip
    # it, so code blocks are lifted out first and put back as fences _tidy keeps.
    _fence_code_blocks(tree)
    for quote in tree.css("aside.quote"):
        title = quote.css_first(".title")
        author = (title.text(strip=True) if title is not None else "").rstrip(":：")
        body = quote.css_first("blockquote")
        inner = to_text(_inner_html(body)) if body is not None else ""
        quote.replace_with(f"\n\n{_quote_block(author, inner)}\n\n")
    # A Markdown quote renders as a bare blockquote; without a marker it reads as
    # the author's own prose. The aside ones are already replaced above.
    for quote in tree.css("blockquote"):
        inner = to_text(_inner_html(quote))
        quote.replace_with(f"\n\n{_quote_block('', inner)}\n\n")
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
    _mark_blocks(tree)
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
# A fenced-block delimiter: an opening line may carry an info string (```python);
# the closing one is only backticks, at least as many as the opening run.
_FENCE_OPEN = re.compile(r"(?P<ticks>`{3,})[^`]*")
# A rendered list item, whose leading spaces say how deeply it is nested.
_LIST_ITEM = re.compile(r"(?:[-*+]|\d+\.)\s")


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


def _quote_block(author: str, inner: str) -> str:
    """Prefix every line of a quote, so a multi-paragraph one stays one quotation.

    The speaker shares the first line with the quoted words (``> 某佬: 原话``);
    later lines carry just the marker, and the text that follows is not mistaken
    for the quoting author's own prose.
    """
    lines = inner.splitlines() or [""]
    first = f"{author}: {lines[0]}" if author else lines[0]
    rest = [f"> {line}" if line else ">" for line in lines[1:]]
    return "\n".join([f"> {first}".rstrip(), *rest])


def _mark_blocks(tree: LexborHTMLParser) -> None:
    """Give each block its own line, and keep the boundaries inside a table or a list.

    ``text`` concatenates text nodes with no separator, so a two-column table would
    read as ``ab12``: the cell boundary carries the meaning and has to survive.
    List items get the marker their Markdown equivalent has.
    """
    for row in tree.css("tr"):
        cells = row.css("td, th")
        for cell in cells[:-1]:
            cell.insert_after(" | ")
        row.insert_after("\n")
    for listing in tree.css("ol, ul"):
        ordered = getattr(listing, "tag", None) == "ol"
        indent = "  " * _list_depth(listing)
        for index, item in enumerate(
            child for child in listing.iter() if getattr(child, "tag", None) == "li"
        ):
            marker = f"{index + 1}. " if ordered else "- "
            # Each item opens its own line, so text nodes between two items never
            # run together; the listing closes the last one.
            item.insert_before(f"\n{indent}{marker}")
        listing.insert_after("\n\n")
    for block in tree.css("p, div, h1, h2, h3, h4, h5, h6, blockquote"):
        block.insert_after("\n")


def _inner_html(node: object) -> str:
    """A node's own children as HTML; ``Node.html`` includes the wrapper itself."""
    return "".join(getattr(child, "html", None) or "" for child in node.iter(include_text=True))


def _list_depth(listing: object) -> int:
    """How many lists enclose this one, so nesting survives as indentation."""
    depth = 0
    node = getattr(listing, "parent", None)
    while node is not None:
        if getattr(node, "tag", None) in {"ol", "ul"}:
            depth += 1
        node = getattr(node, "parent", None)
    return depth


def _fence_code_blocks(tree: LexborHTMLParser) -> None:
    """Turn every ``<pre>`` into a fenced block before the line passes run."""
    for pre in tree.css("pre"):
        code = pre.css_first("code")
        language = _code_language(code)
        body = (code if code is not None else pre).text(separator="", strip=False)
        body = body.strip(chr(10))
        fence = _fence(body)
        pre.replace_with(f"\n\n{fence}{language}\n{body}\n{fence}\n\n")


def _fence(body: str) -> str:
    """A backtick run longer than any in the code, so its own fences stay literal."""
    longest = max((len(run) for run in re.findall(r"`+", body)), default=0)
    return "`" * max(3, longest + 1)


def _code_language(code: object) -> str:
    """The language Discourse tagged a fenced block with, if any.

    The parser marks the block ``lang-python`` on the inner ``<code>``; ``auto``
    means it guessed, which is not a language a Markdown host recognises.
    """
    if code is None:
        return ""
    classes = (getattr(code, "attrs", None) or {}).get("class") or ""
    for name in classes.split():
        if name.startswith("lang-"):
            language = name.removeprefix("lang-")
            return "" if language == "auto" else language
    return ""


def _tidy(text: str) -> str:
    lines = text.splitlines()
    collapsed: list[str] = []
    fence: str | None = None
    blank = False
    for line in lines:
        stripped = line.strip()
        if fence is not None:
            # Inside a fence the indentation is the code, so only trailing
            # whitespace is dropped, and only a fence as long as the opening one ends it.
            collapsed.append(line.rstrip())
            if stripped == fence:
                fence = None
            continue
        opener = _FENCE_OPEN.fullmatch(stripped)
        if opener is not None:
            fence = opener.group("ticks")
            collapsed.append(stripped)
            blank = False
        elif stripped:
            # List markers carry their nesting as leading spaces; everything else
            # is prose, and the HTML source's own indentation is not content.
            collapsed.append(line.rstrip() if _LIST_ITEM.match(stripped) else stripped)
            blank = False
        elif not blank and collapsed:
            collapsed.append("")
            blank = True
    return "\n".join(collapsed).strip()
