"""Cookie-less fallback extraction for TikTok and Instagram.

When yt-dlp cannot serve a TikTok or Instagram link without cookies (login
wall, no media) or cannot handle it at all (TikTok photo slideshows), the
downloader asks this package for the same information through the sites'
public pages:

* ``tiktok_player``: TikTok's player API (``/player/api/v1/items``);
* ``instagram_page``: the post page and its embedded JSON;
* ``instagram_embed``: the post's embed page (second try).

:func:`extract` returns a dict shaped like yt-dlp's ``-J`` output, so the
downloader treats it as yt-dlp output (``_build_media_info`` and the
``--load-info-json`` downloads). The fallback never sends cookies and never
stores the (signed, expiring) media URLs.

Importing this package does no network work: the policy helpers are pure and
:func:`extract` only connects when it is called.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .. import config

#: Fallback backends, in the order they are tried for their platform.
BACKENDS = ("tiktok_player", "instagram_page", "instagram_embed")
#: Name recorded (``db.set_backend``) when yt-dlp itself served the link.
YTDLP_BACKEND = "yt-dlp"
#: Platforms served by the fallback.
PLATFORMS = ("tiktok", "instagram")

# Registrable domains of each platform (the host or any of its subdomains).
_PLATFORM_DOMAINS: dict[str, tuple[str, ...]] = {
    "tiktok": ("tiktok.com",),
    "instagram": ("instagram.com", "instagr.am"),
}


def _host_in(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def platform_of(provider: str | None, url: str) -> str | None:
    """``"tiktok"``, ``"instagram"`` or None for a request.

    ``provider`` is the yt-dlp extractor key ("TikTok", "TikTokVM",
    "Instagram", "InstagramIOS", ...): when it belongs to one of the two
    families it decides. Otherwise the host of ``url`` (http/https only)
    does: ``tiktok.com``, ``instagram.com``, ``instagr.am`` or one of their
    subdomains. Pure, never raises.
    """
    key = provider.strip().lower() if isinstance(provider, str) else ""
    for platform in PLATFORMS:
        if key.startswith(platform):
            return platform
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url.strip())
        host = (parts.hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    for platform, domains in _PLATFORM_DOMAINS.items():
        if _host_in(host, domains):
            return platform
    return None


def enabled(platform: str) -> bool:
    """Whether the fallback of ``platform`` is on.

    ``TIKTOK_FALLBACK`` for ``"tiktok"``, ``INSTAGRAM_FALLBACK`` for
    ``"instagram"`` (read on every call); False for anything else.
    """
    if platform == "tiktok":
        return bool(config.TIKTOK_FALLBACK)
    if platform == "instagram":
        return bool(config.INSTAGRAM_FALLBACK)
    return False


def should_try(
    platform: str,
    error: BaseException | None,
    *,
    cookies_configured: bool,
    slideshow: bool = False,
) -> bool:
    """Whether to run :func:`extract` after yt-dlp failed with ``error``.

    ``error`` None means yt-dlp returned an empty result; ``slideshow`` is
    the TikTok audio-only slideshow case. False when the platform is
    disabled; False when cookies are configured unless
    ``FALLBACK_WITH_COOKIES`` is true, except TikTok slideshows (always
    allowed: the fallback never sends cookies). True only for a login wall
    (``AuthRequired``), no media (``NoMedia`` or an empty result),
    ``UnsupportedUrl`` for TikTok /photo/ links and the TikTok slideshow
    case; never for ContentUnavailable, GeoBlocked, LiveStream, TooLong,
    TooLarge, ProviderBlocked, DownloadTimeout or ConversionTimeout.

    Skeleton: always False until the fallback package implements it.
    """
    return False


def prefer_fallback(platform: str, *, cookies_configured: bool) -> bool:
    """Whether to skip yt-dlp and try the fallback first (the breaker).

    After a TikTok login wall from yt-dlp without cookies
    (:func:`note_ytdlp_failure`) TikTok links go straight to the fallback for
    30 minutes (in memory, per process); Instagram never skips yt-dlp.

    Skeleton: always False until the fallback package implements it.
    """
    return False


def note_ytdlp_failure(platform: str, error: BaseException) -> None:
    """Record a yt-dlp failure of ``platform`` (feeds the breaker).

    Skeleton: does nothing until the fallback package implements it.
    """
    return


async def extract(
    url: str, platform: str, workdir: str, *, timeout: float
) -> dict[str, Any] | None:
    """yt-dlp-like info dict of ``url`` from the platform's public pages.

    A single item or a ``_type: "playlist"`` with ``entries``, with
    ``extractor_key`` "TikTok"/"Instagram", the formats and the chosen
    format on every item, ``"_smr_backend"`` (one of :data:`BACKENDS`) and,
    for slideshows, ``"_smr_max_items"``. Spends at most ``timeout`` seconds
    (``FALLBACK_TIMEOUT``) and at most ``FALLBACK_RATE_LIMIT`` requests per
    platform per minute. None when it cannot serve the link (disabled, over
    budget, any HTTP or parsing problem); raises only
    ``downloader.ContentUnavailable`` (deleted or private post) and
    ``asyncio.CancelledError``.

    Skeleton: always None until the fallback package implements it.
    """
    return None


__all__ = [
    "BACKENDS",
    "PLATFORMS",
    "YTDLP_BACKEND",
    "enabled",
    "extract",
    "note_ytdlp_failure",
    "platform_of",
    "prefer_fallback",
    "should_try",
]
