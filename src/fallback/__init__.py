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

The state is in memory, per process (one bot per token): the breaker
(:func:`note_ytdlp_failure`, :func:`prefer_fallback`) and the request budget
(``FALLBACK_RATE_LIMIT`` per platform per minute).
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from .. import config, metrics
from . import _net, instagram, tiktok

logger = logging.getLogger(__name__)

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


#: Backends of each platform, in the order they are tried.
PLATFORM_BACKENDS: dict[str, tuple[str, ...]] = {
    "tiktok": (tiktok.BACKEND,),
    "instagram": (instagram.PAGE_BACKEND, instagram.EMBED_BACKEND),
}
#: How long TikTok links skip yt-dlp after its login wall (no cookies).
BREAKER_SECONDS = 30 * 60
# A note of yt-dlp's failure is about the extraction that follows it at once.
_NOTE_SECONDS = 30.0
# A second backend is not worth starting with less time than this.
_MIN_BACKEND_SECONDS = 1.0

# yt-dlp error codes after which the fallback would not help (removed post,
# region, live, limits, provider policy, timeouts, conversions).
_NEVER_CODES = frozenset(
    {
        "unavailable",
        "geo_blocked",
        "live",
        "too_long",
        "too_large",
        "blocked",
        "timeout",
        "conversion_failed",
        "conversion_timeout",
    }
)
_PHOTO_PATH_RE = re.compile(r"/photo/[0-9]")

_clock: Callable[[], float] = time.monotonic
_lock = threading.Lock()
_breaker_until: dict[str, float] = {}
_budget = _net.Budget(clock=lambda: _clock())
_proxy_warned = False
# (platform, yt-dlp error code, when): written by note_ytdlp_failure() and
# read by the extract() that follows in the same task, for the log line.
_last_ytdlp: contextvars.ContextVar[tuple[str, str, float] | None] = (
    contextvars.ContextVar("smr_fallback_last_ytdlp", default=None)
)


def _reset() -> None:
    """Forget the breaker and the budget (tests)."""
    global _proxy_warned
    with _lock:
        _breaker_until.clear()
    _budget.clear()
    _proxy_warned = False
    _last_ytdlp.set(None)


def _cookies_configured() -> bool:
    return bool(
        getattr(config, "YTDLP_COOKIES_PATH", None)
        or getattr(config, "YTDLP_COOKIES", None)
        or getattr(config, "YTDLP_COOKIES_FROM_BROWSER", None)
    )


def _code_of(error: BaseException | None) -> str:
    if error is None:
        return "no_media"
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and code else type(error).__name__


def _is_slideshow(platform: str, error: BaseException | None) -> bool:
    """TikTok photo posts: yt-dlp cannot serve them even with cookies."""
    if platform != "tiktok" or error is None:
        return False
    if getattr(error, "slideshow", False) is True:  # pipeline.SlideshowNotSupported
        return True
    from .. import downloader

    if isinstance(error, downloader.UnsupportedUrl):
        text = f"{getattr(error, 'detail', '')} {error}"
        return bool(_PHOTO_PATH_RE.search(text))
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
    disabled or yt-dlp's proxy is one the fallback cannot use (socks);
    False when cookies are configured unless ``FALLBACK_WITH_COOKIES`` is
    true, except TikTok slideshows (``slideshow``, an error marked as a
    slideshow, or yt-dlp's ``UnsupportedUrl`` for a /photo/ link: always
    allowed, yt-dlp cannot serve them and the fallback never sends cookies).
    True only for a login wall (``AuthRequired``, Instagram's "rate-limit
    reached or login required" included), no media (``NoMedia`` or an empty
    result), ``UnsupportedUrl`` for TikTok /photo/ links and the TikTok
    slideshow case; never for ContentUnavailable, GeoBlocked, LiveStream,
    TooLong, TooLarge, ProviderBlocked, DownloadTimeout or ConversionTimeout.
    """
    if platform not in PLATFORMS or not enabled(platform):
        return False
    if not _net.proxy()[0]:
        return False
    photo_post = platform == "tiktok" and (slideshow or _is_slideshow(platform, error))
    if photo_post:
        return True
    if cookies_configured and not bool(getattr(config, "FALLBACK_WITH_COOKIES", False)):
        return False
    if error is None:
        return True
    from .. import downloader

    if _code_of(error) in _NEVER_CODES:
        return False
    return isinstance(error, (downloader.AuthRequired, downloader.NoMedia))


def prefer_fallback(platform: str, *, cookies_configured: bool) -> bool:
    """Whether to skip yt-dlp and try the fallback first (the breaker).

    After a TikTok login wall from yt-dlp without cookies
    (:func:`note_ytdlp_failure`) TikTok links go straight to the fallback for
    :data:`BREAKER_SECONDS` (30 minutes, in memory, per process); when the
    fallback cannot serve such a link the downloader still runs yt-dlp.
    Instagram never skips yt-dlp, and nothing does with cookies.
    """
    if platform != "tiktok" or cookies_configured or not enabled(platform):
        return False
    if not _net.proxy()[0]:
        return False
    with _lock:
        until = _breaker_until.get(platform)
        if until is None:
            return False
        if _clock() >= until:
            del _breaker_until[platform]
            return False
        return True


def note_ytdlp_failure(platform: str, error: BaseException) -> None:
    """Record a yt-dlp failure of ``platform``.

    A TikTok login wall (``AuthRequired``) without cookies opens the breaker
    of :func:`prefer_fallback`. The error code is also remembered for the log
    line of the :func:`extract` that follows (same task). Never raises.
    """
    try:
        code = _code_of(error)
        _last_ytdlp.set((platform, code, _clock()))
        if platform != "tiktok" or code != "auth_required" or _cookies_configured():
            return
        with _lock:
            first = _clock() >= _breaker_until.get(platform, 0.0)
            _breaker_until[platform] = _clock() + BREAKER_SECONDS
        if first:
            logger.info(
                "TikTok asks yt-dlp to log in: TikTok links use the fallback "
                "first for the next %d minutes",
                BREAKER_SECONDS // 60,
            )
    except Exception:  # bookkeeping must never break a request
        logger.debug("Could not record a yt-dlp failure", exc_info=True)


def _ytdlp_code(platform: str) -> str:
    """The yt-dlp code noted just before this extraction, else "skipped"."""
    noted = _last_ytdlp.get()
    _last_ytdlp.set(None)
    if noted is None:
        return "skipped"
    noted_platform, code, when = noted
    if noted_platform != platform or _clock() - when > _NOTE_SECONDS:
        return "skipped"
    return code


def _record(
    url: str, platform: str, backend: str, ytdlp: str, outcome: str, code: str
) -> None:
    from .. import downloader

    try:
        metrics.FALLBACK_ATTEMPTS.labels(
            platform=platform, backend=backend, outcome=outcome
        ).inc()
    except Exception:  # metrics must never break a request
        logger.debug("Could not count a fallback attempt", exc_info=True)
    log = logger.warning if outcome in ("failed", "budget") else logger.info
    log(
        "Fallback for %s: yt-dlp=%s, backend=%s, outcome=%s",
        downloader.redact(url),
        ytdlp,
        backend,
        code,
    )


def _runners(
    platform: str,
) -> list[tuple[str, Callable[[_net.Fetcher, str], Awaitable[dict[str, Any]]]]]:
    if platform == "tiktok":
        return [(tiktok.BACKEND, tiktok.extract)]
    return [
        (instagram.PAGE_BACKEND, instagram.extract_page),
        (instagram.EMBED_BACKEND, instagram.extract_embed),
    ]


def _total_timeout(timeout: Any) -> float:
    try:
        value = float(timeout)
    except (TypeError, ValueError):
        value = 0.0
    if not value > 0:
        try:
            value = float(getattr(config, "FALLBACK_TIMEOUT", 20.0))
        except (TypeError, ValueError):
            value = 20.0
    return max(0.1, value)


async def extract(
    url: str, platform: str, workdir: str, *, timeout: float
) -> dict[str, Any] | None:
    """yt-dlp-like info dict of ``url`` from the platform's public pages.

    A single item or a ``_type: "playlist"`` with ``entries``, with
    ``extractor_key`` "TikTok"/"Instagram", the formats and the chosen
    format on every item, ``"_smr_backend"`` (one of :data:`BACKENDS`) and,
    for slideshows, ``"_smr_max_items"``. Spends at most ``timeout`` seconds
    (``FALLBACK_TIMEOUT``; each request at most 10 s) and at most
    ``FALLBACK_RATE_LIMIT`` requests per platform per minute. None when it
    cannot serve the link (unknown platform, disabled, unusable proxy, over
    budget, any HTTP or parsing problem); raises only
    ``downloader.ContentUnavailable`` (deleted or private post) and
    ``asyncio.CancelledError``. ``workdir`` is not used: the caller writes
    the result as its info JSON. Media URLs are signed and expire: the
    result must not be cached or stored.
    """
    del workdir  # the downloader writes the info JSON itself
    if platform not in PLATFORMS:
        return None
    ytdlp = _ytdlp_code(platform)
    runners = _runners(platform)
    first_backend = runners[0][0]
    if not isinstance(url, str) or not url:
        return None
    if not enabled(platform):
        _record(url, platform, first_backend, ytdlp, "disabled", "disabled")
        return None
    usable, proxy_url = _net.proxy()
    if not usable:
        global _proxy_warned
        if not _proxy_warned:
            _proxy_warned = True
            logger.warning(
                "yt-dlp's proxy (YTDLP_PROXY or HTTPS_PROXY/ALL_PROXY) is not an "
                "http(s) proxy: the cookie-less fallback is off (it would "
                "connect without the proxy)"
            )
        _record(url, platform, first_backend, ytdlp, "disabled", "proxy")
        return None
    if _budget.remaining(platform) <= 0:
        _record(url, platform, first_backend, ytdlp, "budget", "budget")
        return None
    total = _total_timeout(timeout)
    fetcher = _net.Fetcher(
        platform,
        _budget,
        deadline=_clock() + total,
        proxy_url=proxy_url,
        clock=lambda: _clock(),
    )
    from .. import downloader

    for number, (backend, runner) in enumerate(runners):
        if number and fetcher.time_left() < _MIN_BACKEND_SECONDS:
            _record(url, platform, backend, ytdlp, "failed", "timeout")
            break
        try:
            async with asyncio.timeout(max(0.0, fetcher.time_left())):
                info = await runner(fetcher, url)
        except downloader.ContentUnavailable:
            _record(url, platform, backend, ytdlp, "unavailable", "unavailable")
            raise
        except _net.OverBudget:
            _record(url, platform, backend, ytdlp, "budget", "budget")
            return None
        except _net.Failure as failure:
            _record(url, platform, backend, ytdlp, "failed", failure.code)
            logger.debug(
                "Fallback %s failed for %s: %s",
                backend,
                downloader.redact(url),
                failure,
            )
            continue
        except TimeoutError:
            _record(url, platform, backend, ytdlp, "failed", "timeout")
            break
        except asyncio.CancelledError:
            raise
        except Exception:  # untrusted input: never crash the job
            _record(url, platform, backend, ytdlp, "failed", "error")
            logger.warning(
                "Fallback %s crashed on %s",
                backend,
                downloader.redact(url),
                exc_info=True,
            )
            continue
        _record(url, platform, backend, ytdlp, "ok", "ok")
        return info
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
