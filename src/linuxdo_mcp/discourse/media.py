"""Post images as bytes: resolve one link from ``Post.images`` and read the file.

Every read tool hands the caller links, because most callers only need to know a
picture exists and where it lives. A host that renders images needs the bytes
instead, so this module fetches exactly one file per call, under a byte cap, and
substitutes the downscaled render when the original is too large.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from linuxdo_mcp.discourse import posts
from linuxdo_mcp.errors import ImageTooLargeError, NotFoundError

if TYPE_CHECKING:
    from linuxdo_mcp.http import Http

# 4 MiB covers a full-size phone photo (the largest things linux.do hosts); a
# resume screenshot is far under it. base64 adds a third on the way out.
DEFAULT_MAX_IMAGE_BYTES = 4 * 1024 * 1024


@dataclass
class FetchedImage:
    """One image's bytes, plus what it took to get them."""

    data: bytes
    mime_type: str
    url: str
    post_id: int
    index: int
    total: int
    limit: int
    degraded_from: str | None = None
    render_absent: bool = False

    def note(self) -> str:
        """Describe what came back, and say so when it differs from what was asked for."""
        line = (
            f"image {self.index} of {self.total} of post {self.post_id}: {self.url} "
            f"({self.mime_type}, {len(self.data)} bytes)"
        )
        if self.degraded_from is not None:
            return (
                f"{line}\nThe original {self.degraded_from} exceeded {self.limit} bytes, "
                "so this is the downscaled render."
            )
        if self.render_absent:
            return (
                f"{line}\nDiscourse has no downscaled render for this image, so this is "
                "the original file."
            )
        return line


async def fetch(
    http: Http,
    topic_id: int,
    post_id: int,
    *,
    index: int = 0,
    size: Literal["full", "thumb"] = "full",
    max_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
) -> FetchedImage:
    """Read one image of one post, never more than ``max_bytes``.

    ``index`` is the position in that post's ``images`` list, so a caller reads
    the post once and then asks for the picture it picked. ``size`` chooses
    between the original and the render Discourse shows inline; an original over
    the cap falls back to the render rather than failing outright.
    """
    # Only `cooked` is needed to find the images; asking for `raw` would add the
    # author's Markdown to a response whose body is thrown away.
    post = await posts.one(http, topic_id, post_id, include_raw=False)
    if not post.images:
        raise NotFoundError(f"Post {post_id} in topic {topic_id} embeds no images.")
    if not 0 <= index < len(post.images):
        raise NotFoundError(
            f"Post {post_id} has {len(post.images)} images; index {index} is out of range."
        )
    image = post.images[index]
    render_absent = size == "thumb" and image.thumb_url is None
    wanted = image.url if size == "full" else (image.thumb_url or image.url)
    try:
        data, mime_type = await http.get_image(wanted, max_bytes=max_bytes)
    except ImageTooLargeError:
        # Only the original can degrade: a render that is still too big has no
        # smaller sibling, and pretending otherwise would loop forever.
        if size != "full" or not image.thumb_url:
            raise
        data, mime_type = await http.get_image(image.thumb_url, max_bytes=max_bytes)
        return FetchedImage(
            data=data,
            mime_type=mime_type,
            url=image.thumb_url,
            post_id=post_id,
            index=index,
            total=len(post.images),
            limit=max_bytes,
            degraded_from=image.url,
        )
    return FetchedImage(
        data=data,
        mime_type=mime_type,
        url=wanted,
        post_id=post_id,
        index=index,
        total=len(post.images),
        limit=max_bytes,
        render_absent=render_absent,
    )
