"""When the fallback runs: ``should_try``, the breaker and the budget."""

from __future__ import annotations

import pytest

from src import config, downloader, fallback, metrics
from src.fallback import _net
from src.pipeline import ProviderBlocked, SlideshowNotSupported


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def defaults(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True)
    monkeypatch.setattr(config, "INSTAGRAM_FALLBACK", True)
    monkeypatch.setattr(config, "FALLBACK_WITH_COOKIES", False)
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 30)
    monkeypatch.setattr(config, "YTDLP_PROXY", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_FROM_BROWSER", None)
    clock = Clock()
    monkeypatch.setattr(fallback, "_clock", clock)
    fallback._reset()
    yield clock
    fallback._reset()


LOGIN = downloader.AuthRequired("TikTok is requiring login for access to this content")
IG_LOGIN = downloader.AuthRequired("rate-limit reached or login required")
PHOTO_URL = downloader.UnsupportedUrl(
    "Unsupported URL: https://www.tiktok.com/@someone/photo/7240568259186019630"
)
OTHER_UNSUPPORTED = downloader.UnsupportedUrl(
    "Unsupported URL: https://www.tiktok.com/x"
)

TRY = [
    ("tiktok", LOGIN),
    ("instagram", IG_LOGIN),
    ("tiktok", downloader.NoMedia("no video formats found")),
    ("instagram", downloader.NoMedia("There is no video in this post")),
    ("tiktok", None),  # an empty result
    ("instagram", None),
    ("tiktok", PHOTO_URL),
    ("tiktok", SlideshowNotSupported("only the music")),
]
NEVER = [
    downloader.ContentUnavailable("Video not available"),
    downloader.GeoBlocked("not available in your country"),
    downloader.LiveStream("is live now"),
    downloader.TooLong("too long"),
    downloader.TooLarge("too large"),
    ProviderBlocked("blocked"),
    downloader.DownloadTimeout("timed out"),
    downloader.ConversionTimeout("too slow"),
    downloader.ConversionFailed("ffmpeg"),
    downloader.DownloadError("HTTP Error 429: Too Many Requests", retryable=True),
    OTHER_UNSUPPORTED,
    RuntimeError("boom"),
]


@pytest.mark.parametrize(("platform", "error"), TRY)
def test_should_try_without_cookies(platform, error):
    assert fallback.should_try(platform, error, cookies_configured=False) is True


@pytest.mark.parametrize("platform", ["tiktok", "instagram"])
@pytest.mark.parametrize("error", NEVER, ids=lambda e: type(e).__name__)
def test_should_not_try_on_other_errors(platform, error):
    assert fallback.should_try(platform, error, cookies_configured=False) is False
    assert fallback.should_try(platform, error, cookies_configured=True) is False


def test_unsupported_photo_link_only_on_tiktok():
    assert (
        fallback.should_try("instagram", PHOTO_URL, cookies_configured=False) is False
    )


@pytest.mark.parametrize(("platform", "error"), TRY[:6])
def test_with_cookies_only_after_opt_in(monkeypatch, platform, error):
    assert fallback.should_try(platform, error, cookies_configured=True) is False
    monkeypatch.setattr(config, "FALLBACK_WITH_COOKIES", True)
    assert fallback.should_try(platform, error, cookies_configured=True) is True


@pytest.mark.parametrize(
    "error",
    [None, downloader.NoMedia("x"), PHOTO_URL, SlideshowNotSupported("music")],
    ids=["none", "no_media", "photo_url", "slideshow_error"],
)
def test_tiktok_slideshows_are_tried_even_with_cookies(error):
    slideshow = error is None or isinstance(error, downloader.NoMedia)
    assert (
        fallback.should_try(
            "tiktok", error, cookies_configured=True, slideshow=slideshow
        )
        is True
    )


def test_slideshow_flag_is_tiktok_only():
    assert (
        fallback.should_try("instagram", None, cookies_configured=True, slideshow=True)
        is False
    )


def test_disabled_platforms_are_never_tried(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    assert fallback.should_try("tiktok", LOGIN, cookies_configured=False) is False
    assert (
        fallback.should_try("tiktok", None, cookies_configured=False, slideshow=True)
        is False
    )
    assert fallback.should_try("instagram", IG_LOGIN, cookies_configured=False)
    monkeypatch.setattr(config, "INSTAGRAM_FALLBACK", False)
    assert fallback.should_try("instagram", IG_LOGIN, cookies_configured=False) is False


@pytest.mark.parametrize("platform", ["youtube", "", "TikTok"])
def test_other_platforms_are_never_tried(platform):
    assert fallback.should_try(platform, LOGIN, cookies_configured=False) is False
    assert fallback.prefer_fallback(platform, cookies_configured=False) is False


def test_a_socks_proxy_turns_the_fallback_off(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://127.0.0.1:1080")
    assert fallback.should_try("tiktok", LOGIN, cookies_configured=False) is False
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False
    monkeypatch.setattr(config, "YTDLP_PROXY", "http://proxy.test:3128")
    assert fallback.should_try("tiktok", LOGIN, cookies_configured=False) is True
    assert _net.proxy() == (True, "http://proxy.test:3128")


def test_the_environment_proxy_of_yt_dlp_is_used_too(monkeypatch):
    # SEC-2: without YTDLP_PROXY yt-dlp goes through HTTPS_PROXY/ALL_PROXY, so
    # the fallback must too (an http one) or stay off (a socks one).
    monkeypatch.setattr(config, "YTDLP_PROXY", None)
    assert _net.proxy() == (True, None)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    assert _net.proxy() == (True, "http://127.0.0.1:9")
    monkeypatch.delenv("HTTPS_PROXY")
    monkeypatch.setenv("all_proxy", "socks5://127.0.0.1:1080")
    assert _net.proxy() == (False, None)
    assert fallback.should_try("tiktok", LOGIN, cookies_configured=False) is False
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False
    # HTTPS_PROXY wins over ALL_PROXY, YTDLP_PROXY over both (like yt-dlp)
    monkeypatch.setenv("https_proxy", "http://proxy.test:3128")
    assert _net.proxy() == (True, "http://proxy.test:3128")
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://127.0.0.1:1080")
    assert _net.proxy() == (False, None)


# ---------------------------------------------------------------------------
# Breaker
# ---------------------------------------------------------------------------
def test_breaker_after_a_tiktok_login_wall(defaults):
    clock = defaults
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is True
    # never with cookies, never for Instagram
    assert fallback.prefer_fallback("tiktok", cookies_configured=True) is False
    assert fallback.prefer_fallback("instagram", cookies_configured=False) is False
    clock.now += fallback.BREAKER_SECONDS - 1
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is True
    clock.now += 1
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False


def test_breaker_is_extended_by_new_login_walls(defaults):
    clock = defaults
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    clock.now += fallback.BREAKER_SECONDS - 10
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    clock.now += 20
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is True


@pytest.mark.parametrize(
    ("platform", "error"),
    [
        ("tiktok", downloader.NoMedia("x")),
        ("tiktok", downloader.ContentUnavailable("gone")),
        ("instagram", IG_LOGIN),
        ("youtube", LOGIN),
    ],
)
def test_other_failures_do_not_open_the_breaker(platform, error):
    fallback.note_ytdlp_failure(platform, error)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False
    assert fallback.prefer_fallback("instagram", cookies_configured=False) is False


def test_login_wall_with_cookies_does_not_open_the_breaker(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", "/secrets/cookies.txt")
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", None)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False


def test_breaker_off_when_tiktok_fallback_is_disabled(monkeypatch):
    fallback.note_ytdlp_failure("tiktok", LOGIN)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    assert fallback.prefer_fallback("tiktok", cookies_configured=False) is False


def test_note_never_raises():
    class Weird(Exception):
        @property
        def code(self):
            raise RuntimeError("no")

    assert fallback.note_ytdlp_failure("tiktok", Weird()) is None
    assert fallback.note_ytdlp_failure("tiktok", None) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------
def test_budget_per_platform_per_minute(monkeypatch, defaults):
    clock = defaults
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 2)
    budget = _net.Budget(clock=clock)
    assert budget.take("tiktok") and budget.take("tiktok")
    assert budget.take("tiktok") is False
    assert budget.remaining("tiktok") == 0
    assert budget.take("instagram") is True  # its own budget
    clock.now += 59.9
    assert budget.take("tiktok") is False
    clock.now += 0.1
    assert budget.remaining("tiktok") == 2
    assert budget.take("tiktok") is True


def test_budget_reads_the_setting_every_time(monkeypatch, defaults):
    budget = _net.Budget(clock=defaults)
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 1)
    assert budget.take("tiktok") is True
    assert budget.take("tiktok") is False
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", 3)
    assert budget.take("tiktok") is True
    monkeypatch.setattr(config, "FALLBACK_RATE_LIMIT", "junk")
    assert budget.remaining("tiktok") == 28


def test_backends_match_the_metrics():
    assert fallback.PLATFORM_BACKENDS == metrics.FALLBACK_BACKENDS
    assert set(fallback.BACKENDS) == {
        backend
        for backends in metrics.FALLBACK_BACKENDS.values()
        for backend in backends
    }
