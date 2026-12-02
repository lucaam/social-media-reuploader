"""``tiktok_player``: TikTok's embed player API, without cookies or signatures.

``GET https://www.tiktok.com/player/api/v1/items?item_ids=<id>`` answers
with the post (the API of the official embed player, which runs on third
party sites, so it needs no session). Videos come with several profiles:
the largest H.264 one within the size budget is chosen (usually 540p to
720p; the HD profiles are H.265 only and are never used). Photo slideshows
come with the full resolution JPEG photos and the music (MP3). A deleted post is reported
with the result code ``nil_core_data``.

Short links (``vm.tiktok.com``, ``vt.tiktok.com``, ``tiktok.com/t/``) are
resolved by reading ``Location`` without following it (at most 3 hops,
tiktok.com only).
"""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import urljoin, urlsplit

from . import _net
from ._parse import (
    TITLE_MAX_CHARS,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_str,
    dicts,
    first_media_url,
    format_id,
    loads,
)

BACKEND = "tiktok_player"
PLATFORM = "tiktok"
EXTRACTOR_KEY = "TikTok"
API_URL = "https://www.tiktok.com/player/api/v1/items?item_ids={id}"
#: Sent with every media download (the v16 CDN hosts want it; v19 does not).
REFERER = "https://www.tiktok.com/"
PREFERRED_VIDEO_HOST = "v19-webapp-prime.tiktok.com"
MAX_REDIRECTS = 3
UNAVAILABLE_CODE = "nil_core_data"
AUDIO_FORMAT_ID = "audio"
VIDEO_CODECS = frozenset({"h264", "avc", "avc1"})

_ITEM_RE = re.compile(
    r"/(?:@[^/]*/)?(video|photo|embed(?:/v2)?|player/v1|share/video|v)"
    r"/([0-9]{5,25})(?:\.html)?(?:/|$)"
)
_SHORT_HOSTS = frozenset({"vm.tiktok.com", "vt.tiktok.com"})
_SHORT_PATH_RE = re.compile(r"^/(?:t/)?[A-Za-z0-9_-]{4,40}/?$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_UNIQUE_ID_RE = re.compile(r"^[A-Za-z0-9_.]{1,40}$")
_CODE_RE = re.compile(r"[^a-z0-9_]+")


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").rstrip(".").lower()
    except ValueError:
        return ""


def _is_tiktok_host(host: str) -> bool:
    return host == "tiktok.com" or host.endswith(".tiktok.com")


def item_of(url: str) -> tuple[str, str] | None:
    """``(item id, "video" | "photo")`` of a TikTok post URL, or None."""
    if not isinstance(url, str) or not _is_tiktok_host(_host(url)):
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    match = _ITEM_RE.search(path)
    if match is None:
        return None
    kind = "photo" if match.group(1) == "photo" else "video"
    return match.group(2), kind


def is_short_link(url: str) -> bool:
    """``vm.tiktok.com/<code>``, ``vt.tiktok.com/<code>``, ``tiktok.com/t/<code>``."""
    if not isinstance(url, str):
        return False
    host = _host(url)
    try:
        path = urlsplit(url).path
    except ValueError:
        return False
    if host in _SHORT_HOSTS:
        return bool(_SHORT_PATH_RE.match(path))
    if host in ("www.tiktok.com", "tiktok.com", "m.tiktok.com"):
        return path.startswith("/t/") and bool(_SHORT_PATH_RE.match(path))
    return False


def _headers(accept: str) -> dict[str, str]:
    return {
        "User-Agent": _net.user_agent(),
        "Accept": accept,
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    }


def _https(url: str) -> str:
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in ("tiktok.com", "m.tiktok.com"):
        host = "www.tiktok.com"
    return parts._replace(scheme="https", netloc=host).geturl()


async def resolve(fetcher: _net.Fetcher, url: str) -> tuple[str, str]:
    """``(item id, kind)`` of ``url``, following short links (Location only)."""
    found = item_of(url)
    if found is not None:
        return found
    if not is_short_link(url):
        raise _net.Failure("url", "not a TikTok post link")
    current = _https(url)
    for _hop in range(MAX_REDIRECTS):
        response = await fetcher.get(
            current, headers=_headers("text/html,*/*;q=0.8"), cap=0, read_body=False
        )
        if response.status not in _REDIRECT_STATUSES or not response.location:
            raise _net.Failure("short_link", f"HTTP {response.status} without redirect")
        try:
            target = urljoin(current, response.location.strip())
            parts = urlsplit(target)
        except ValueError as exc:
            raise _net.Failure("redirect", "invalid Location") from exc
        host = (parts.hostname or "").rstrip(".").lower()
        if parts.scheme != "https" or not _is_tiktok_host(host):
            raise _net.Failure("redirect", "redirect outside tiktok.com")
        found = item_of(target)
        if found is not None:
            return found
        if not is_short_link(target):
            # e.g. the home page: the short link no longer points to a post
            raise _net.Failure("short_link", "the short link does not point to a post")
        current = _https(target)
    raise _net.Failure("redirect", f"more than {MAX_REDIRECTS} redirects")


def _code(value: Any) -> str:
    text = _CODE_RE.sub("_", value.lower())[:40] if isinstance(value, str) else ""
    return text.strip("_") or "unknown"


def _video_url(platform_urls: Any) -> str | None:
    """The v19-webapp-prime URL first (a plain GET works, so Telegram can
    fetch it too), then any URL on the CDN allowlist."""
    urls = [u for u in as_list(platform_urls) if _net.media_url_allowed(PLATFORM, u)]
    preferred = [u for u in urls if _host(u) == PREFERRED_VIDEO_HOST]
    return (preferred or urls or [None])[0]


def _media_headers() -> dict[str, str]:
    return {"Referer": REFERER, "User-Agent": _net.user_agent()}


def _video_formats(video: dict[str, Any]) -> list[dict[str, Any]]:
    formats: list[dict[str, Any]] = []
    seen: set[str] = set()
    for profile in dicts(video.get("profiles")):
        codec = as_str(profile.get("codec_type"))
        if codec is None or codec.lower() not in VIDEO_CODECS:
            continue
        play = as_dict(profile.get("play_addr"))
        url = _video_url(play.get("url_list"))
        if url is None:
            continue
        fid = format_id(profile.get("gear_name"), f"h264_{len(formats)}")
        while fid in seen:
            fid += "_"
        seen.add(fid)
        bitrate = as_int(profile.get("bitrate"))
        fmt: dict[str, Any] = {
            "format_id": fid,
            "url": url,
            "ext": "mp4",
            "vcodec": "h264",
            "acodec": "aac",
            "width": as_int(play.get("width")),
            "height": as_int(play.get("height")),
            "filesize": as_int(play.get("data_size")) or None,
            "tbr": round(bitrate / 1000, 1) if bitrate else None,
            "fps": as_int(profile.get("fps")),
            "protocol": "https",
            "http_headers": _media_headers(),
        }
        formats.append(fmt)
    # yt-dlp lists formats from worst to best
    formats.sort(key=_quality)
    return formats


def _quality(fmt: dict[str, Any]) -> tuple[int, int, int]:
    area = (fmt.get("width") or 0) * (fmt.get("height") or 0)
    return area, int((fmt.get("tbr") or 0) * 1000), fmt.get("filesize") or 0


def choose_format(
    formats: list[dict[str, Any]], *, budgets: tuple[int, ...], max_side: int
) -> dict[str, Any] | None:
    """The best format within the first budget that has one.

    ``budgets`` go from the preferred (Telegram-ready, no conversion) to the
    largest allowed download; within a budget the largest picture (then
    bitrate) whose longest side is <= ``max_side`` wins, then any side. A
    format of unknown size fits every budget. Nothing fits: the smallest
    format (the downloader then refuses it as too large).
    """
    if not formats:
        return None
    ranked = sorted(formats, key=_quality, reverse=True)

    def side_ok(fmt: dict[str, Any]) -> bool:
        return max(fmt.get("width") or 0, fmt.get("height") or 0) <= max_side

    for budget in budgets:
        fitting = [f for f in ranked if (f.get("filesize") or 0) <= budget]
        for fmt in fitting:
            if side_ok(fmt):
                return fmt
        if fitting:
            return fitting[0]
    return min(formats, key=lambda f: f.get("filesize") or 0)


def _limits() -> tuple[tuple[int, ...], int]:
    from .. import downloader

    telegram = downloader.selection_budget(
        downloader._int_setting("TELEGRAM_MAX_FILE_SIZE")
    )
    maximum = downloader.selection_budget(downloader._int_setting("MAX_DOWNLOAD_BYTES"))
    try:
        max_side = max(240, int(downloader.setting("TRANSCODE_MAX_SIDE", 1280)))
    except (TypeError, ValueError):
        max_side = 1280
    return (min(telegram, maximum), maximum), max_side


def _common(item: dict[str, Any], item_id: str, kind: str) -> dict[str, Any]:
    author = as_dict(item.get("author_info"))
    unique_id = as_str(author.get("unique_id"))
    if unique_id is not None and not _UNIQUE_ID_RE.match(unique_id):
        unique_id = None
    title = as_str(item.get("desc"), TITLE_MAX_CHARS) or f"TikTok {item_id}"
    return {
        "id": item_id,
        "title": title,
        "description": as_str(item.get("desc"), 2000),
        "uploader": unique_id,
        "uploader_id": unique_id,
        "channel": as_str(author.get("nickname"), 200),
        "extractor": EXTRACTOR_KEY,
        "extractor_key": EXTRACTOR_KEY,
        "webpage_url": f"https://www.tiktok.com/@{unique_id or ''}/{kind}/{item_id}",
    }


def _thumbnail(*images: Any) -> str | None:
    for image in images:
        url = first_media_url(PLATFORM, as_list(as_dict(image).get("url_list")))
        if url is not None:
            return url
    return None


def _video_info(item: dict[str, Any], item_id: str) -> dict[str, Any]:
    video = as_dict(item.get("video_info"))
    formats = _video_formats(video)
    budgets, max_side = _limits()
    chosen = choose_format(formats, budgets=budgets, max_side=max_side)
    if chosen is None:
        raise _net.Failure("no_h264", "no H.264 profile on an allowed CDN")
    meta = as_dict(video.get("meta"))
    info = _common(item, item_id, "video")
    info.update(
        {
            "duration": as_float(meta.get("duration")),
            "thumbnail": _thumbnail(video.get("cover"), video.get("origin_cover")),
            "formats": formats,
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
                    "filesize",
                    "tbr",
                    "fps",
                    "protocol",
                    "http_headers",
                )
            },
        }
    )
    return info


def _image_entry(
    base: dict[str, Any], number: int, image: dict[str, Any]
) -> dict[str, Any] | None:
    from .. import downloader

    display = as_dict(image.get("display_image"))
    url = first_media_url(PLATFORM, as_list(display.get("url_list")))
    if url is None:
        return None
    picture = {
        "format_id": downloader.IMAGE_FORMAT_ID,
        "url": url,
        "ext": "jpg",
        "vcodec": "none",
        "acodec": "none",
        "width": as_int(display.get("width")),
        "height": as_int(display.get("height")),
        "protocol": "https",
        "http_headers": _media_headers(),
    }
    return {
        **base,
        "id": f"{base['id']}_{number}",
        "title": f"{base['title']} ({number})",
        "formats": [picture],
        **picture,
    }


def _audio_entry(
    base: dict[str, Any], item: dict[str, Any], video: dict[str, Any]
) -> dict[str, Any] | None:
    url = first_media_url(PLATFORM, as_list(video.get("url_list")))
    if url is None:
        return None
    music = as_dict(item.get("music_info"))
    audio = {
        "format_id": AUDIO_FORMAT_ID,
        "url": url,
        "ext": "mp3",
        "vcodec": "none",
        "acodec": "mp3",
        "protocol": "https",
        "http_headers": _media_headers(),
    }
    return {
        **base,
        "id": f"{base['id']}_audio",
        "title": as_str(music.get("title"), TITLE_MAX_CHARS) or base["title"],
        "uploader": as_str(music.get("author"), 200) or base.get("uploader"),
        "formats": [audio],
        **audio,
    }


def _slideshow_info(
    item: dict[str, Any], item_id: str, images: list[dict[str, Any]]
) -> dict[str, Any]:
    base = _common(item, item_id, "photo")
    entries = [
        entry
        for number, image in enumerate(images, start=1)
        if (entry := _image_entry(base, number, image)) is not None
    ]
    if not entries:
        raise _net.Failure("no_photos", "no photo on an allowed CDN")
    video = as_dict(item.get("video_info"))
    audio = _audio_entry(base, item, video)
    if audio is not None:
        entries.append(audio)
    post = as_dict(item.get("image_post_info"))
    return {
        **base,
        "_type": "playlist",
        "thumbnail": _thumbnail(
            post.get("cover"), as_dict(images[0]).get("display_image")
        ),
        "entries": entries,
        "playlist_count": len(entries),
        "_smr_max_items": len(entries),
    }


def build_info(data: Any, item_id: str) -> dict[str, Any]:
    """yt-dlp-like info of ``item_id`` from the API response ``data``.

    Raises ``downloader.ContentUnavailable`` for ``nil_core_data`` and
    :class:`_net.Failure` for anything it cannot use.
    """
    if not isinstance(data, dict):
        raise _net.Failure("parse", "the API answered with no JSON object")
    status = data.get("status_code")
    if status not in (0, None):
        raise _net.Failure("api_status", f"status_code {status!r}")
    codes = {
        str(result.get("id_str")): result.get("code")
        for result in dicts(data.get("results"))
    }
    item = next(
        (i for i in dicts(data.get("items")) if str(i.get("id_str")) == item_id), None
    )
    if item is None:
        code = codes.get(item_id)
        if code == UNAVAILABLE_CODE:
            from .. import downloader

            raise downloader.ContentUnavailable(
                "TikTok reports the post as deleted or private (nil_core_data)"
            )
        raise _net.Failure(f"api_{_code(code)}", "the post is not in the answer")
    images = dicts(as_dict(item.get("image_post_info")).get("images"))
    if images:
        info = _slideshow_info(item, item_id, images)
    else:
        info = _video_info(item, item_id)
    info["_smr_backend"] = BACKEND
    return info


async def extract(fetcher: _net.Fetcher, url: str) -> dict[str, Any]:
    """Info of the TikTok post ``url`` (raises Failure/ContentUnavailable)."""
    item_id, _kind = await resolve(fetcher, url)
    response = await fetcher.get(
        API_URL.format(id=item_id),
        headers=_headers("application/json, text/plain, */*"),
        cap=_net.JSON_CAP,
    )
    if response.status != 200:
        raise _net.Failure(f"http_{response.status}", "the player API refused")
    if response.truncated:
        raise _net.Failure("too_large", "the API response is over the cap")
    return build_info(loads(response.body), item_id)
