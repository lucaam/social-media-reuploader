"""``instagram_page`` and ``instagram_embed``: Instagram's public pages.

* ``instagram_page``: the post page (``/p/<code>/``, ``/reel/<code>/``,
  ``/tv/<code>/``) requested like a browser navigation (``Sec-Fetch-*``
  headers; without them Instagram answers with an empty shell). Its
  ``<script type="application/json">`` blocks carry the Relay cache
  (``RelayPrefetchedStreamCache``) with
  ``xig_polaris_media.if_not_gated_logged_out``: photos (image candidates),
  reels (``video_versions``) and carousels (``carousel_media``).
* ``instagram_embed`` (second try, a path yt-dlp does not use): the embed
  page (``/p/<code>/embed/captioned/``) requested like an iframe. Videos and
  carousels are in ``contextJSON.gql_data.shortcode_media``; for a single
  photo ``contextJSON`` is null and the picture is the largest entry of the
  ``srcset`` of ``<img class="EmbeddedMediaImage">``.

Only ``json.loads`` and the standard HTML parser read the pages; every field
is type-checked and every media URL must be on Instagram's CDN.
"""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from . import _net
from ._parse import (
    DESCRIPTION_MAX_CHARS,
    as_dict,
    as_float,
    as_int,
    as_str,
    dicts,
    format_id,
    loads,
)

PAGE_BACKEND = "instagram_page"
EMBED_BACKEND = "instagram_embed"
PLATFORM = "instagram"
EXTRACTOR_KEY = "Instagram"
PAGE_URL = "https://www.instagram.com/{kind}/{code}/"
EMBED_URL = "https://www.instagram.com/p/{code}/embed/captioned/"
REFERER = "https://www.instagram.com/"

_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com"})
_POST_RE = re.compile(
    r"^/(?:[A-Za-z0-9_.]{1,30}/)?(p|reels?|tv)/([A-Za-z0-9_-]{5,64})(?:/|$)"
)
_USERNAME_RE = re.compile(r"^[A-Za-z0-9_.]{1,30}$")
_ALT_USER_RE = re.compile(r"@([A-Za-z0-9_.]{1,30})")
_CONTEXT_RE = re.compile(r'"contextJSON":("(?:[^"\\]|\\.)*"|null)')
_SRCSET_SPLIT_RE = re.compile(r",\s*(?=https://)")
_URL_SIZE_RE = re.compile(r"(?<![0-9])([0-9]{2,5})x([0-9]{2,5})(?![0-9])")
_MAX_WALK_NODES = 200_000


def post_of(url: str) -> tuple[str, str] | None:
    """``(shortcode, "p" | "reel" | "tv")`` of an Instagram post URL, or None."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if host not in _HOSTS and host != "instagr.am":
        return None
    match = _POST_RE.match(parts.path)
    if match is None:
        return None
    kind = "reel" if match.group(1).startswith("reel") else match.group(1)
    return match.group(2), kind


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------
class _PageParser(HTMLParser):
    """JSON script blocks and, on embed pages, the post box and its picture."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.json_blocks: list[str] = []
        self.images: list[dict[str, str]] = []
        self.media_links: list[str] = []
        self.embeds: list[dict[str, str]] = []
        self._in_json = False
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        classes = values.get("class", "").split()
        if tag == "script" and values.get("type", "").lower() == "application/json":
            self._in_json = True
            self._buffer = []
        elif tag == "img" and "EmbeddedMediaImage" in classes:
            self.images.append(values)
        elif tag == "a" and "EmbeddedMedia" in classes:
            self.media_links.append(values.get("href", ""))
        elif tag == "div" and "Embed" in classes:
            self.embeds.append(values)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._in_json:
            self.json_blocks.append("".join(self._buffer))
            self._in_json = False
            self._buffer = []

    def handle_data(self, data: str) -> None:
        if self._in_json:
            self._buffer.append(data)


def _parse_html(text: str) -> _PageParser:
    parser = _PageParser()
    try:
        parser.feed(text)
        parser.close()
    except (AssertionError, ValueError):  # malformed markup
        pass
    return parser


def _find_key(data: Any, key: str) -> list[Any]:
    """Values of ``key`` anywhere in ``data`` (iterative, bounded walk)."""
    found: list[Any] = []
    stack = [data]
    visited = 0
    while stack and visited < _MAX_WALK_NODES:
        node = stack.pop()
        visited += 1
        if isinstance(node, dict):
            for name, value in node.items():
                if name == key:
                    found.append(value)
                if isinstance(value, (dict, list)):
                    stack.append(value)
        elif isinstance(node, list):
            stack.extend(value for value in node if isinstance(value, (dict, list)))
    return found


# ---------------------------------------------------------------------------
# Info dicts
# ---------------------------------------------------------------------------
def _media_headers() -> dict[str, str]:
    return {"Referer": REFERER, "User-Agent": _net.user_agent()}


def _username(value: Any) -> str | None:
    name = as_str(value)
    return name if name is not None and _USERNAME_RE.match(name) else None


def _base(
    code: str,
    kind: str,
    *,
    video: bool,
    media_id: Any,
    username: str | None,
    caption: Any,
) -> dict[str, Any]:
    owner = username or "Instagram"
    return {
        "id": as_str(media_id, 40) or code,
        "display_id": code,
        "title": f"Video by {owner}" if video else f"Post by {owner}",
        "description": as_str(caption, DESCRIPTION_MAX_CHARS),
        "uploader": username,
        "uploader_id": username,
        "channel": username,
        "extractor": EXTRACTOR_KEY,
        "extractor_key": EXTRACTOR_KEY,
        "webpage_url": PAGE_URL.format(kind=kind, code=code),
    }


def _url_area(url: str) -> int | None:
    parts = urlsplit(url)
    stp = " ".join(value for key, value in parse_qsl(parts.query) if key == "stp")
    sizes = _URL_SIZE_RE.findall(stp) or _URL_SIZE_RE.findall(parts.path)
    return max(int(w) * int(h) for w, h in sizes) if sizes else None


def _best_candidate(
    candidates: list[dict[str, Any]], url_key: str, width_key: str, height_key: str
) -> dict[str, Any] | None:
    """Largest picture: by its size, else the URL without a size (original)."""
    usable = [c for c in candidates if _net.media_url_allowed(PLATFORM, c.get(url_key))]
    if not usable:
        return None
    if all(as_int(c.get(width_key)) and as_int(c.get(height_key)) for c in usable):
        return max(
            usable,
            key=lambda c: (as_int(c.get(width_key)) or 0)
            * (as_int(c.get(height_key)) or 0),
        )

    def rank(candidate: dict[str, Any]) -> tuple[bool, int]:
        area = _url_area(str(candidate[url_key]))
        return area is None, area or 0

    return max(usable, key=rank)


def _image_entry(
    base: dict[str, Any], url: str, width: Any, height: Any
) -> dict[str, Any]:
    from .. import downloader

    picture = {
        "format_id": downloader.IMAGE_FORMAT_ID,
        "url": url,
        "ext": "jpg",
        "vcodec": "none",
        "acodec": "none",
        "width": as_int(width) or None,
        "height": as_int(height) or None,
        "protocol": "https",
        "http_headers": _media_headers(),
    }
    return {**base, "thumbnail": url, "formats": [picture], **picture}


def _video_entry(
    base: dict[str, Any],
    formats: list[dict[str, Any]],
    *,
    duration: Any,
    thumbnail: str | None,
) -> dict[str, Any]:
    chosen = formats[0]
    return {
        **base,
        "duration": as_float(duration),
        "thumbnail": thumbnail,
        "formats": list(reversed(formats)),  # yt-dlp order: worst to best
        **{
            key: chosen[key]
            for key in (
                "format_id",
                "url",
                "ext",
                "vcodec",
                "acodec",
                "width",
                "height",
                "protocol",
                "http_headers",
            )
        },
    }


def _video_format(
    fid: str, url: str, width: Any, height: Any, *, has_audio: Any
) -> dict[str, Any]:
    return {
        "format_id": fid,
        "url": url,
        "ext": "mp4",
        # the progressive MP4s of video_versions are H.264/AAC, but the
        # pages do not say it: unknown, like yt-dlp's own Instagram formats
        "vcodec": None,
        "acodec": "none" if has_audio is False else None,
        "width": as_int(width) or None,
        "height": as_int(height) or None,
        "protocol": "https",
        "http_headers": _media_headers(),
    }


def _polaris_item(node: dict[str, Any], base: dict[str, Any]) -> dict[str, Any] | None:
    image = _best_candidate(
        dicts(as_dict(node.get("image_versions2")).get("candidates")),
        "url",
        "width",
        "height",
    )
    versions = [
        v
        for v in dicts(node.get("video_versions"))
        if _net.media_url_allowed(PLATFORM, v.get("url"))
    ]
    if versions:
        if all(as_int(v.get("width")) and as_int(v.get("height")) for v in versions):
            versions.sort(
                key=lambda v: (as_int(v.get("width")) or 0)
                * (as_int(v.get("height")) or 0),
                reverse=True,
            )
        formats: list[dict[str, Any]] = []
        seen: set[str] = set()
        for version in versions:  # best first (type 101 leads the list)
            url = str(version["url"])
            if url in seen:
                continue
            seen.add(url)
            fid = format_id(f"v{version.get('type')}", "video")
            while any(f["format_id"] == fid for f in formats):
                fid += "_"
            formats.append(
                _video_format(
                    fid,
                    url,
                    version.get("width"),
                    version.get("height"),
                    has_audio=node.get("has_audio"),
                )
            )
        return _video_entry(
            base,
            formats,
            duration=node.get("video_duration"),
            thumbnail=str(image["url"]) if image else None,
        )
    if image is None:
        return None
    width, height = as_int(image.get("width")), as_int(image.get("height"))
    if not (width and height) and _url_area(str(image["url"])) is None:
        width, height = as_int(node.get("original_width")), as_int(
            node.get("original_height")
        )
    return _image_entry(base, str(image["url"]), width, height)


def _single_or_playlist(
    base: dict[str, Any], entries: list[dict[str, Any]], *, carousel: bool, backend: str
) -> dict[str, Any]:
    if not entries:
        raise _net.Failure("no_media", "no media on an allowed CDN")
    if not carousel:
        return {**entries[0], "_smr_backend": backend}
    return {
        **base,
        "_type": "playlist",
        "title": base["title"],
        "thumbnail": entries[0].get("thumbnail"),
        "entries": entries,
        "playlist_count": len(entries),
        "_smr_backend": backend,
    }


def _caption_text(node: dict[str, Any]) -> Any:
    caption = node.get("caption")
    if isinstance(caption, dict):
        return caption.get("text")
    edges = dicts(as_dict(node.get("edge_media_to_caption")).get("edges"))
    return as_dict(edges[0].get("node")).get("text") if edges else None


def _polaris_media(blocks: list[str], code: str) -> dict[str, Any] | None:
    """``xig_polaris_media`` of ``code`` in the page's JSON blocks."""
    for block in blocks:
        if "xig_polaris_media" not in block:
            continue
        for media in _find_key(loads(block), "xig_polaris_media"):
            media = as_dict(media)
            inner = media.get("if_not_gated_logged_out")
            codes = {media.get("code"), as_dict(inner).get("code")} - {None}
            if codes and code not in codes:
                continue
            if not isinstance(inner, dict):
                raise _net.Failure("gated", "the post is gated for logged-out users")
            return inner
    return None


def parse_page(text: str, code: str, kind: str) -> dict[str, Any]:
    """Info of post ``code`` from its page HTML (raises :class:`_net.Failure`)."""
    media = _polaris_media(_parse_html(text).json_blocks, code)
    if media is None:
        raise _net.Failure("no_data", "the page carries no post data")
    user = as_dict(media.get("user"))
    carousel = isinstance(media.get("carousel_media"), list)
    base = _base(
        code,
        "p" if carousel else kind,
        video=not carousel and bool(dicts(media.get("video_versions"))),
        media_id=media.get("pk"),
        username=_username(user.get("username")),
        caption=_caption_text(media),
    )
    nodes = dicts(media.get("carousel_media")) if carousel else [media]
    entries = []
    for number, node in enumerate(nodes, start=1):
        node_base = base
        if carousel:
            node_base = {
                **base,
                "id": as_str(node.get("pk"), 40) or f"{base['id']}_{number}",
                "title": f"{base['title']} ({number})",
            }
        entry = _polaris_item(node, node_base)
        if entry is not None:
            entries.append(entry)
    return _single_or_playlist(base, entries, carousel=carousel, backend=PAGE_BACKEND)


def _embed_item(node: dict[str, Any], base: dict[str, Any]) -> dict[str, Any] | None:
    picture = _best_candidate(
        dicts(node.get("display_resources")), "src", "config_width", "config_height"
    )
    dimensions = as_dict(node.get("dimensions"))
    image_url = (
        str(picture["src"])
        if picture
        else (
            str(node.get("display_url"))
            if _net.media_url_allowed(PLATFORM, node.get("display_url"))
            else None
        )
    )
    if node.get("is_video") is True:
        url = node.get("video_url")
        if not _net.media_url_allowed(PLATFORM, url):
            return None
        fmt = _video_format(
            "video",
            str(url),
            dimensions.get("width"),
            dimensions.get("height"),
            has_audio=node.get("has_audio"),
        )
        return _video_entry(
            base, [fmt], duration=node.get("video_duration"), thumbnail=image_url
        )
    if image_url is None:
        return None
    width = picture.get("config_width") if picture else dimensions.get("width")
    height = picture.get("config_height") if picture else dimensions.get("height")
    return _image_entry(base, image_url, width, height)


def _srcset_best(srcset: str) -> tuple[str, int | None] | None:
    best: tuple[str, int | None] | None = None
    best_width = -1
    for part in _SRCSET_SPLIT_RE.split(srcset.strip()):
        pieces = part.strip().split()
        if not pieces or not _net.media_url_allowed(PLATFORM, pieces[0]):
            continue
        width = None
        if len(pieces) > 1 and pieces[1].endswith("w") and pieces[1][:-1].isdigit():
            width = int(pieces[1][:-1])
        if (width or 0) > best_width:
            best, best_width = (pieces[0], width), width or 0
    return best


def _embed_photo(parser: _PageParser, code: str) -> dict[str, Any]:
    """The single photo of an embed page without ``contextJSON``.

    Only for a box that says it shows a photo (``data-media-type`` is
    ``GraphImage``) of this very post: the picture of a video or of a
    carousel would only be its cover.
    """
    if len(parser.embeds) != 1 or len(parser.images) != 1:
        raise _net.Failure("no_data", "the embed page shows no single post")
    box = parser.embeds[0]
    if box.get("data-media-type") != "GraphImage":
        raise _net.Failure("no_data", "the embed page shows no photo")
    links = {post_of(box.get("data-permalink", ""))}
    links.update(post_of(link) for link in parser.media_links)
    if links != {(code, "p")}:
        raise _net.Failure("no_data", "the embed page is about another post")
    image = parser.images[0]
    best = _srcset_best(image.get("srcset", ""))
    if best is None and _net.media_url_allowed(PLATFORM, image.get("src")):
        best = (image["src"], None)
    if best is None:
        raise _net.Failure("no_media", "the embed photo is not on an allowed CDN")
    alt_user = _ALT_USER_RE.search(image.get("alt", ""))
    base = _base(
        code,
        "p",
        video=False,
        media_id=box.get("data-media-id"),
        username=_username(alt_user.group(1)) if alt_user else None,
        caption=None,
    )
    return {**_image_entry(base, best[0], best[1], None), "_smr_backend": EMBED_BACKEND}


def parse_embed(text: str, code: str) -> dict[str, Any]:
    """Info of post ``code`` from its embed page (raises :class:`_net.Failure`)."""
    match = _CONTEXT_RE.search(text)
    if match is None:
        raise _net.Failure("no_data", "the embed page carries no contextJSON")
    if match.group(1) == "null":
        return _embed_photo(_parse_html(text), code)
    raw = loads(match.group(1))
    context = as_dict(loads(raw) if isinstance(raw, str) else None)
    media = as_dict(as_dict(context.get("gql_data")).get("shortcode_media"))
    if not media:
        raise _net.Failure("no_data", "contextJSON has no shortcode_media")
    if as_str(media.get("shortcode")) not in (None, code):
        raise _net.Failure("no_data", "contextJSON is about another post")
    owner = as_dict(media.get("owner"))
    edges = dicts(as_dict(media.get("edge_sidecar_to_children")).get("edges"))
    carousel = bool(edges)
    video = not carousel and media.get("is_video") is True
    base = _base(
        code,
        "reel" if video else "p",
        video=video,
        media_id=media.get("id"),
        username=_username(owner.get("username")),
        caption=_caption_text(media),
    )
    nodes = [as_dict(edge.get("node")) for edge in edges] if carousel else [media]
    entries = []
    for number, node in enumerate(nodes, start=1):
        node_base = base
        if carousel:
            node_base = {
                **base,
                "id": as_str(node.get("id"), 40) or f"{base['id']}_{number}",
                "title": f"{base['title']} ({number})",
            }
        entry = _embed_item(node, node_base)
        if entry is not None:
            entries.append(entry)
    return _single_or_playlist(base, entries, carousel=carousel, backend=EMBED_BACKEND)


# ---------------------------------------------------------------------------
# Network
# ---------------------------------------------------------------------------
def _headers(dest: str, site: str) -> dict[str, str]:
    return {
        "User-Agent": _net.user_agent(),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
        "Sec-Fetch-Dest": dest,
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": site,
        "Upgrade-Insecure-Requests": "1",
    }


async def _html(fetcher: _net.Fetcher, url: str, dest: str, site: str) -> str:
    response = await fetcher.get(url, headers=_headers(dest, site), cap=_net.HTML_CAP)
    if response.status in (301, 302, 303, 307, 308):
        location = response.location or ""
        if "/accounts/login" in location or "/challenge" in location:
            raise _net.Failure("login_redirect", "Instagram asks to log in")
        raise _net.Failure("redirect", "the page redirects elsewhere")
    if response.status != 200:
        raise _net.Failure(f"http_{response.status}", "Instagram refused the page")
    if response.truncated:
        raise _net.Failure("too_large", "the page is over the cap")
    return response.text()


def _post(url: str) -> tuple[str, str]:
    post = post_of(url)
    if post is None:
        raise _net.Failure("url", "not an Instagram post link")
    return post


async def extract_page(fetcher: _net.Fetcher, url: str) -> dict[str, Any]:
    code, kind = _post(url)
    text = await _html(
        fetcher, PAGE_URL.format(kind=kind, code=code), "document", "none"
    )
    return parse_page(text, code, kind)


async def extract_embed(fetcher: _net.Fetcher, url: str) -> dict[str, Any]:
    code, _kind = _post(url)
    text = await _html(fetcher, EMBED_URL.format(code=code), "iframe", "cross-site")
    return parse_embed(text, code)
