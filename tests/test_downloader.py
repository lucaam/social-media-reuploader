"""Tests for src.downloader (yt-dlp invocation, errors, format selection).

No network: format selection runs yt-dlp's own selector in-process on
synthetic format lists; downloads run the real yt-dlp CLI against a loopback
HTTP server, from info JSON files (``--load-info-json``).
"""

from __future__ import annotations

import asyncio
import copy
import functools
import http.server
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import textwrap
import threading
import time

import pytest

from src import config, downloader
from src.downloader import (
    AuthRequired,
    ContentUnavailable,
    ConversionFailed,
    ConversionTimeout,
    DownloadError,
    DownloadTimeout,
    GeoBlocked,
    LiveStream,
    MediaInfo,
    NoMedia,
    TooLarge,
    TooLong,
    UnsupportedUrl,
    classify_ytdlp_error,
    run_command,
)

yt_dlp = pytest.importorskip("yt_dlp")

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
STDERR_FIXTURES = FIXTURES / "ytdlp_stderr"
MIB = 1024 * 1024
HAVE_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
needs_ffmpeg = pytest.mark.skipif(
    not HAVE_FFMPEG, reason="ffmpeg/ffprobe not installed"
)


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch, tmp_path):
    """Deterministic settings, whatever the environment or config version."""
    values = {
        "TELEGRAM_MAX_FILE_SIZE": 50 * MIB,
        "MAX_DOWNLOAD_BYTES": 500 * MIB,
        "MAX_DURATION_SECONDS": 3600,
        "MAX_ITEMS_PER_LINK": 10,
        "EXTRACT_TIMEOUT": 60,
        "DOWNLOAD_TIMEOUT": 120,
        "TRANSCODE_MAX_SIDE": 1280,
        "YTDLP_FORMAT": None,
        "YTDLP_FORMAT_SORT": None,
        "YTDLP_USER_AGENT": None,
        "YTDLP_COOKIES_PATH": None,
        "YTDLP_COOKIES": None,
        "YTDLP_COOKIES_FROM_BROWSER": None,
        "YTDLP_HEADERS": None,
        "YTDLP_HEADERS_DICT": {},
        "YTDLP_IMPERSONATE": None,
        "YTDLP_PROXY": None,
        # the cookie-less fallback would go to the network (tests enable it)
        "TIKTOK_FALLBACK": False,
        "INSTAGRAM_FALLBACK": False,
    }
    for name, value in values.items():
        monkeypatch.setattr(config, name, value, raising=False)
    for var in (
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "all_proxy",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def run(coro):
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# Error classification
# ---------------------------------------------------------------------------

EXPECTED_CLASSIFICATION = {
    "youtube_bot_check": ("auth_required", False),
    "youtube_private": ("auth_required", False),
    "youtube_age_gate": ("auth_required", False),
    "youtube_members_only": ("auth_required", False),
    "youtube_unavailable": ("unavailable", False),
    "youtube_terminated": ("unavailable", False),
    "youtube_geo": ("geo_blocked", False),
    "youtube_upcoming_live": ("live", False),
    "youtube_premiere": ("live", False),
    "youtube_rate_limited": ("failed", True),
    # "rate-limit reached or login required": often a temporary throttle
    "instagram_login": ("auth_required", True),
    "instagram_followers_only": ("auth_required", False),
    "instagram_no_video": ("no_media", False),
    "facebook_no_formats": ("no_media", False),
    "twitter_no_video": ("no_media", False),
    "twitter_nsfw": ("auth_required", False),
    "reddit_no_media": ("no_media", False),
    "vimeo_geo": ("geo_blocked", False),
    "vimeo_password": ("auth_required", False),
    "vimeo_404": ("unavailable", False),
    "tiktok_login": ("auth_required", False),
    "tiktok_impersonation_missing": ("failed", False),
    "tiktok_read_timeout": ("timeout", True),
    "http_429": ("failed", True),
    "http_503": ("failed", True),
    "unsupported_url": ("unsupported", False),
    "no_suitable_extractor": ("unsupported", False),
    "drm": ("no_media", False),
    "generic_extractor_broken": ("failed", False),
}


def test_every_stderr_fixture_has_an_expectation():
    names = {path.stem for path in STDERR_FIXTURES.glob("*.txt")}
    assert names == set(EXPECTED_CLASSIFICATION)


@pytest.mark.parametrize(
    ("name", "code", "retryable"),
    sorted((name, *expected) for name, expected in EXPECTED_CLASSIFICATION.items()),
)
def test_classify_realistic_stderr(name, code, retryable):
    stderr = (STDERR_FIXTURES / f"{name}.txt").read_text(encoding="utf-8")
    err = classify_ytdlp_error(stderr, returncode=1)
    assert err.code == code
    assert err.retryable is retryable
    last_error = [line for line in stderr.splitlines() if line.startswith("ERROR:")][-1]
    # the detail is the LAST error line (minus prefix/boilerplate), never a warning
    assert err.detail[:30] in last_error
    assert "WARNING" not in err.detail
    assert "please report this issue" not in err.detail
    assert "ERROR:" in err.stderr_tail  # the (redacted) tail is kept for logs


# stderr of real yt-dlp downloads (--load-info-json) that gave up. yt-dlp
# prints the cause as "ERROR: \r[download] Got error: ...", often followed
# by a generic consequence ("fragment 1 not found, unable to continue").
DOWNLOAD_STDERR_FIXTURES = FIXTURES / "ytdlp_stderr_download"
EXPECTED_DOWNLOAD_CLASSIFICATION = {
    "dash_first_fragment_503": ("failed", True, "HTTP Error 503"),
    "dash_first_fragment_404": ("unavailable", False, "HTTP Error 404"),
    "hls_all_fragments_503": ("failed", True, "HTTP Error 503"),
    "http_503_after_retries": ("failed", True, "HTTP Error 503"),
}


def test_every_download_stderr_fixture_has_an_expectation():
    names = {path.stem for path in DOWNLOAD_STDERR_FIXTURES.glob("*.txt")}
    assert names == set(EXPECTED_DOWNLOAD_CLASSIFICATION)


@pytest.mark.parametrize(
    ("name", "code", "retryable", "cause"),
    sorted(
        (name, *expected) for name, expected in EXPECTED_DOWNLOAD_CLASSIFICATION.items()
    ),
)
def test_classify_download_stage_stderr(name, code, retryable, cause):
    # bytes: text mode would turn the carriage returns into newlines
    stderr = (DOWNLOAD_STDERR_FIXTURES / f"{name}.txt").read_bytes().decode()
    assert "ERROR: \r[download] Got error:" in stderr
    err = classify_ytdlp_error(stderr, returncode=1)
    assert (err.code, err.retryable) == (code, retryable)
    assert cause in err.detail  # the cause, not "fragment 1 not found ..."


@pytest.mark.parametrize(
    ("cause", "expected"),
    [
        ("The read operation timed out", DownloadTimeout),
        ("[Errno 104] Connection reset by peer", DownloadError),
        ("HTTP Error 429: Too Many Requests", DownloadError),
    ],
)
def test_download_error_cause_survives_the_carriage_return(cause, expected):
    stderr = (
        f"ERROR: \r[download] Got error: {cause}. Giving up after 10 retries\n"
        "ERROR: fragment 1 not found, unable to continue\n"
    )
    err = classify_ytdlp_error(stderr, returncode=1)
    assert type(err) is expected
    assert err.retryable is True
    assert err.detail == f"[download] Got error: {cause}. Giving up after 10 retries"


def test_long_warning_prefix_does_not_hide_the_error():
    stderr = "WARNING: " + "x" * 5000 + "\n" + "WARNING: use --cookies\n"
    stderr += "ERROR: [youtube] abc: Video unavailable"
    err = classify_ytdlp_error(stderr)
    assert isinstance(err, ContentUnavailable)
    assert err.detail == "[youtube] abc: Video unavailable"


def test_last_specific_error_wins():
    stderr = (
        "ERROR: [Instagram] a: There is no video in this post\n"
        "ERROR: [Instagram] b: Requested content is not available, rate-limit reached or login required\n"
    )
    assert isinstance(classify_ytdlp_error(stderr), AuthRequired)
    stderr_generic_last = (
        "ERROR: [youtube] a: This live event will begin in 3 hours.\n"
        "ERROR: Something odd happened\n"
    )
    assert isinstance(classify_ytdlp_error(stderr_generic_last), LiveStream)


def test_continuation_lines_are_joined():
    stderr = "ERROR: [youtube] abc: The uploader has not made\n  this video available in your country\n"
    err = classify_ytdlp_error(stderr)
    assert isinstance(err, GeoBlocked)
    assert "available in your country" in err.detail


def test_max_filesize_notice_on_stdout_is_too_large():
    stdout = (
        "[info] abc: Downloading 1 format(s): 18\n"
        "\n[download] File is larger than max-filesize (31965 bytes > 1000 bytes). Aborting.\n"
    )
    err = classify_ytdlp_error("", stdout=stdout, returncode=0)
    assert isinstance(err, TooLarge)
    assert "31965 bytes > 1000 bytes" in err.detail


# What yt-dlp 2026.11 prints when it cannot solve YouTube's JavaScript
# challenges (no deno, or an outdated yt-dlp-ejs): warnings only, then the
# formats that needed the solution are missing.
JS_RUNTIME_WARNINGS = (
    "WARNING: [youtube] No supported JavaScript runtime could be found. Only deno "
    "is enabled by default; to use another runtime add  --js-runtimes "
    "RUNTIME[:PATH]  to your command/config. YouTube extraction without a JS "
    "runtime has been deprecated, and some formats may be missing. See  "
    "https://github.com/yt-dlp/yt-dlp/wiki/EJS  for details on installing one\n"
    "WARNING: [youtube] dQw4w9WgXcQ: n challenge solving failed: Some formats may "
    "be missing. Ensure you have a supported JavaScript runtime and challenge "
    "solver script distribution installed. Review any warnings presented before "
    "this message. For more details, refer to  "
    "https://github.com/yt-dlp/yt-dlp/wiki/EJS\n"
)
FORMAT_NOT_AVAILABLE = (
    "ERROR: [youtube] dQw4w9WgXcQ: Requested format is not available. "
    "Use --list-formats for a list of available formats\n"
)


def test_missing_javascript_runtime_is_a_configuration_error():
    # not "no video in this link": the bot cannot run YouTube's JavaScript
    err = classify_ytdlp_error(JS_RUNTIME_WARNINGS + FORMAT_NOT_AVAILABLE)
    assert type(err) is DownloadError
    assert (err.code, err.retryable) == ("failed", False)
    assert "Requested format is not available" in err.detail
    assert "JavaScript runtime" in err.detail
    # without those warnings the same error still means "nothing to download"
    assert isinstance(classify_ytdlp_error(FORMAT_NOT_AVAILABLE), NoMedia)
    # and the warnings never hide a specific error
    removed = "ERROR: [youtube] dQw4w9WgXcQ: Video unavailable\n"
    assert isinstance(
        classify_ytdlp_error(JS_RUNTIME_WARNINGS + removed), ContentUnavailable
    )
    drm = "ERROR: [youtube] dQw4w9WgXcQ: This video is DRM protected\n"
    assert isinstance(classify_ytdlp_error(JS_RUNTIME_WARNINGS + drm), NoMedia)


def test_warnings_are_not_a_fallback_error_message():
    # yt-dlp killed (no ERROR line) after a warning that mentions cookies
    stderr = (
        "WARNING: [youtube] The provided YouTube account cookies are no longer "
        "valid. They have likely been rotated in the browser as a security measure\n"
    )
    err = classify_ytdlp_error(stderr, returncode=-9)
    assert type(err) is DownloadError
    assert err.detail == "yt-dlp exited with status -9"


def test_classify_without_error_line():
    err = classify_ytdlp_error(
        "Traceback (most recent call last):\nKeyboardInterrupt\n", returncode=1
    )
    assert type(err) is DownloadError
    assert err.detail == "KeyboardInterrupt"
    err = classify_ytdlp_error("", returncode=2)
    assert err.detail == "yt-dlp exited with status 2"


def test_details_are_redacted():
    token = "123456789:" + "A" * 35
    stderr = (
        f"ERROR: [generic] Unable to download https://user:secret@proxy.example:8080/x "
        f"and https://cdn.example/v.mp4?sig=SECRET&ip=1.2.3.4 with bot{token}"
    )
    err = classify_ytdlp_error(stderr)
    for secret in ("secret@", "SECRET", "1.2.3.4", token):
        assert secret not in err.detail
        assert secret not in err.stderr_tail
    assert "https://***@proxy.example:8080/x" in err.detail


def test_error_classes_follow_the_contract():
    expected = {
        DownloadError: "failed",
        UnsupportedUrl: "unsupported",
        AuthRequired: "auth_required",
        ContentUnavailable: "unavailable",
        GeoBlocked: "geo_blocked",
        LiveStream: "live",
        TooLong: "too_long",
        TooLarge: "too_large",
        NoMedia: "no_media",
        DownloadTimeout: "timeout",
    }
    for cls, code in expected.items():
        assert cls.code == code
        assert issubclass(cls, DownloadError)
    err = NoMedia("x" * 5000)
    assert len(err.detail) <= downloader.DETAIL_MAX_CHARS
    assert str(err) == err.detail
    assert DownloadTimeout("t").retryable is True
    assert TooLarge("t").retryable is False
    # a too slow conversion is a (permanent) conversion failure, not a timeout
    # of the site: same code and user text as any failed conversion
    assert issubclass(ConversionTimeout, ConversionFailed)
    assert not issubclass(ConversionTimeout, DownloadTimeout)
    assert ConversionTimeout.code == "conversion_timeout"
    assert ConversionFailed.code == "conversion_failed"
    assert ConversionTimeout("t").retryable is False


# ---------------------------------------------------------------------------
# yt-dlp command lines
# ---------------------------------------------------------------------------


def _parse_ytdlp_argv(argv):
    """Parse our argv with yt-dlp's own option parser (validates every flag)."""
    assert argv[:3] == [sys.executable, "-m", "yt_dlp"]
    return yt_dlp.parse_options(argv[3:])


def _configure_auth(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", "Mozilla/5.0 (Test)")
    monkeypatch.setattr(
        config,
        "YTDLP_HEADERS_DICT",
        {"Referer": "https://www.instagram.com/", "X-Test": "1"},
    )
    monkeypatch.setattr(config, "YTDLP_IMPERSONATE", "chrome")
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://user:pw@127.0.0.1:1080")
    monkeypatch.setattr(config, "YTDLP_COOKIES_FROM_BROWSER", "firefox")


def test_fetch_argv_always_has_auth_options(monkeypatch):
    _configure_auth(monkeypatch)
    url = "https://www.instagram.com/reel/C3xYz12AbCd/"
    argv = downloader.build_fetch_argv(url, cookies_path="/work/.cookies-1.txt")
    assert argv[-2:] == ["--", url]
    for flag in (
        "--ignore-config",
        "--no-playlist",
        "--no-progress",
        "--no-update",
        "--dump-single-json",
    ):
        assert flag in argv
    # warnings stay in stderr: diagnostics (e.g. a missing JavaScript runtime)
    # for logs and stderr_tail; the classification ignores them
    assert "--no-warnings" not in argv
    assert argv[argv.index("--ies") + 1] == "default,-generic"
    assert argv[argv.index("--playlist-items") + 1] == "1:10"
    assert argv[argv.index("--cookies") + 1] == "/work/.cookies-1.txt"
    assert "--max-filesize" not in argv  # selection is size aware; cap only on download
    opts = _parse_ytdlp_argv(argv)
    ydl = opts.ydl_opts
    assert opts.urls == [url]
    assert ydl["cookiefile"] == "/work/.cookies-1.txt"
    assert ydl["cookiesfrombrowser"][0] == "firefox"
    headers = {k.lower(): v for k, v in ydl["http_headers"].items()}
    assert headers["user-agent"] == "Mozilla/5.0 (Test)"
    assert headers["referer"] == "https://www.instagram.com/"
    assert headers["x-test"] == "1"
    assert ydl["proxy"] == "socks5://user:pw@127.0.0.1:1080"
    assert ydl["impersonate"] is not None
    assert ydl["noplaylist"] is True
    assert ydl["merge_output_format"] == "mp4"
    assert ydl["format_sort"] == downloader.DEFAULT_FORMAT_SORT.split(",")
    assert "manifest-filesize-approx" in ydl["compat_opts"]
    assert ydl["allowed_extractors"] == ["default", "-generic"]


def test_download_argv_has_the_same_auth_options_and_safety_net(monkeypatch):
    _configure_auth(monkeypatch)
    argv = downloader.build_download_argv(
        "/work/info-01.json",
        output_template="/work/item-01.%(ext)s",
        paths_file="/work/paths-01.txt",
        format_id="137+140",
        cookies_path="/work/.cookies-2.txt",
    )
    ydl = _parse_ytdlp_argv(argv).ydl_opts
    assert ydl["cookiefile"] == "/work/.cookies-2.txt"
    assert {k.lower(): v for k, v in ydl["http_headers"].items()}[
        "user-agent"
    ] == "Mozilla/5.0 (Test)"
    assert ydl["proxy"] == "socks5://user:pw@127.0.0.1:1080"
    assert (
        ydl["max_filesize"] == 500 * MIB
    )  # MAX_DOWNLOAD_BYTES, not the Telegram limit
    # a fragment that cannot be fetched fails the download (no file with holes)
    assert ydl["skip_unavailable_fragments"] is False
    assert ydl["format"].startswith("137+140/")
    assert argv[argv.index("--load-info-json") + 1] == "/work/info-01.json"
    assert argv[
        argv.index("--print-to-file") + 1 : argv.index("--print-to-file") + 3
    ] == [
        "after_move:filepath",
        "/work/paths-01.txt",
    ]
    assert "--" not in argv


def test_format_overrides_and_raw_headers(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_FORMAT", "bv*[height<=720]+ba/b")
    monkeypatch.setattr(config, "YTDLP_FORMAT_SORT", "res:720,codec:avc:m4a")
    monkeypatch.setattr(config, "YTDLP_HEADERS_DICT", None)
    monkeypatch.setattr(
        config, "YTDLP_HEADERS", "Referer: https://x.example/|Accept-Language: it"
    )
    argv = downloader.build_fetch_argv("https://x.example/v")
    ydl = _parse_ytdlp_argv(argv).ydl_opts
    assert ydl["format"] == "bv*[height<=720]+ba/b"
    assert ydl["format_sort"] == ["res:720", "codec:avc:m4a"]
    headers = {k.lower(): v for k, v in ydl["http_headers"].items()}
    assert headers["referer"] == "https://x.example/"
    assert headers["accept-language"] == "it"


def test_legacy_cookie_setting_name_is_honoured(monkeypatch, tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(config, "YTDLP_COOKIES", str(cookies))

    seen = {}

    def read_copy(path):
        seen["content"] = pathlib.Path(path).read_text()
        seen["mode"] = stat.S_IMODE(os.stat(path).st_mode)

    async def scenario():
        async with downloader.private_cookies(str(tmp_path)) as copy_path:
            read_copy(copy_path)
            return copy_path

    copy_path = run(scenario())
    assert copy_path != str(cookies)
    assert seen == {"content": cookies.read_text(), "mode": 0o600}
    assert not os.path.exists(copy_path)


def test_argv_for_log_masks_secrets(monkeypatch):
    _configure_auth(monkeypatch)
    shown = downloader.argv_for_log(
        downloader.build_fetch_argv("https://e.example/v?token=abc")
    )
    assert "user:pw" not in shown
    assert "instagram.com" not in shown  # header value masked
    assert "Referer:***" in shown
    assert "token=abc" not in shown


def test_selection_budget_keeps_container_headroom():
    assert downloader.selection_budget(50 * MIB) == 50 * MIB - 256 * 1024
    assert downloader.selection_budget(1000 * MIB) == 1000 * MIB - int(
        1000 * MIB * 0.005
    )
    spec = downloader.format_spec()
    assert f"[filesize<?{int(downloader.selection_budget(50 * MIB) * 0.95)}]" in spec


def test_format_spec_is_valid_for_ytdlp():
    spec = downloader.build_format_spec(50 * MIB, 500 * MIB, 1280)
    with yt_dlp.YoutubeDL({"quiet": True}) as ydl:
        ydl.build_format_selector(spec)  # raises SyntaxError when invalid
    assert "[width<=?1280][height<=?1280]" in spec
    assert spec.endswith("bv*+ba/b")


# ---------------------------------------------------------------------------
# Format selection, verified with yt-dlp's own selector
# ---------------------------------------------------------------------------


def _fmt(
    fid,
    *,
    w=None,
    h=None,
    v="none",
    a="none",
    ext="mp4",
    tbr=None,
    dur=None,
    proto="https",
    sized=True,
    **extra,
):
    fmt = {
        "format_id": fid,
        "url": f"https://cdn.invalid/{fid}",
        "ext": ext,
        "vcodec": v,
        "acodec": a,
        "protocol": proto,
    }
    if w:
        fmt["width"], fmt["height"] = w, h
    if tbr:
        fmt["tbr"] = tbr
        if sized and dur:
            fmt["filesize"] = int(tbr * 1000 / 8 * dur)
    if proto.startswith("m3u8") or proto.endswith("dash"):
        fmt["manifest_url"] = "https://cdn.invalid/manifest"
    fmt.update(extra)
    return fmt


def _info(key, formats, dur):
    return {
        "id": f"{key.lower()}-id",
        "title": f"{key} title",
        "duration": dur,
        "extractor": key.lower(),
        "extractor_key": key,
        "webpage_url": f"https://{key.lower()}.invalid/watch",
        "formats": formats,
    }


def site_youtube(dur):
    def video(fid, codec, w, h, kbps, ext="mp4"):
        return _fmt(fid, w=w, h=h, v=codec, ext=ext, tbr=kbps, dur=dur, fps=30)

    def audio(fid, codec, kbps, ext):
        return _fmt(fid, a=codec, ext=ext, tbr=kbps, dur=dur, abr=kbps)

    formats = [
        audio("139", "mp4a.40.5", 48, "m4a"),
        audio("140", "mp4a.40.2", 129, "m4a"),
        audio("249", "opus", 50, "webm"),
        audio("251", "opus", 135, "webm"),
        video("160", "avc1.4d400c", 256, 144, 100),
        video("278", "vp9", 256, 144, 80, "webm"),
        video("133", "avc1.4d4015", 426, 240, 250),
        video("242", "vp9", 426, 240, 180, "webm"),
        video("134", "avc1.4d401e", 640, 360, 600),
        video("243", "vp9", 640, 360, 400, "webm"),
        video("135", "avc1.4d401f", 854, 480, 1100),
        video("244", "vp9", 854, 480, 750, "webm"),
        video("136", "avc1.4d401f", 1280, 720, 2200),
        video("247", "vp9", 1280, 720, 1500, "webm"),
        video("398", "av01.0.05M.08", 1280, 720, 1300),
        video("137", "avc1.640028", 1920, 1080, 4300),
        video("248", "vp9", 1920, 1080, 2700, "webm"),
        video("399", "av01.0.08M.08", 1920, 1080, 2500),
        video("313", "vp9", 3840, 2160, 17000, "webm"),
        _fmt(
            "18",
            w=640,
            h=360,
            v="avc1.42001E",
            a="mp4a.40.2",
            tbr=500,
            dur=dur,
            sized=False,
            filesize_approx=int(500 * 1000 / 8 * dur),
        ),
    ]
    return _info("Youtube", formats, dur)


def site_instagram(dur):
    formats = []
    for fid, w, h, tbr in (
        ("dash-1080v", 1080, 1920, 3500),
        ("dash-720v", 720, 1280, 1800),
        ("dash-480v", 480, 854, 900),
    ):
        formats.append(_fmt(fid, w=w, h=h, v="avc1.64001F", tbr=tbr, dur=dur))
        formats.append(
            _fmt(f"{fid}-vp9", w=w, h=h, v="vp09.00.40.08", tbr=tbr * 0.7, dur=dur)
        )
    formats.append(_fmt("dash-audio", a="mp4a.40.2", ext="m4a", tbr=128, dur=dur))
    # progressive version: codecs unknown (Instagram API), audio present
    formats.append(_fmt("1", w=720, h=1280, v=None, a=None, tbr=1900, dur=dur))
    return _info("Instagram", formats, dur)


def site_facebook(dur):
    formats = [
        _fmt("sd", w=640, h=360, v=None, a=None, tbr=700, dur=dur),
        _fmt("hd", w=1280, h=720, v=None, a=None, tbr=2000, dur=dur),
    ]
    for fid, w, h, tbr in (
        ("1080p", 1920, 1080, 4000),
        ("720p", 1280, 720, 2000),
        ("360p", 640, 360, 600),
    ):
        formats.append(_fmt(fid, w=w, h=h, v="avc1.640028", tbr=tbr, dur=dur))
        formats.append(
            _fmt(f"{fid}-vp9", w=w, h=h, v="vp09.00.41.08", tbr=tbr * 0.7, dur=dur)
        )
    formats.append(_fmt("audio", a="mp4a.40.5", ext="m4a", tbr=64, dur=dur))
    return _info("Facebook", formats, dur)


def site_tiktok(dur):
    formats = [
        _fmt(
            "download",
            w=576,
            h=1024,
            v="h264",
            a="aac",
            tbr=1200,
            dur=dur,
            preference=-2,
            format_note="watermarked",
        ),
        _fmt("h264_540p", w=576, h=1024, v="h264", a="aac", tbr=900, dur=dur),
        _fmt("h264_720p", w=720, h=1280, v="h264", a="aac", tbr=1600, dur=dur),
        _fmt("h264_1080p", w=1080, h=1920, v="h264", a="aac", tbr=3000, dur=dur),
        _fmt("bytevc1_1080p", w=1080, h=1920, v="bytevc1", a="aac", tbr=1800, dur=dur),
        _fmt("bytevc1_720p", w=720, h=1280, v="h265", a="aac", tbr=1000, dur=dur),
    ]
    return _info("TikTok", formats, dur)


def site_reddit(dur):
    mpd = "https://v.redd.it/abc/DASHPlaylist.mpd"
    formats = []
    for fid, w, h, tbr in (
        ("dash-1080", 1920, 1080, 4800),
        ("dash-720", 1280, 720, 2400),
        ("dash-480", 854, 480, 1200),
        ("dash-240", 426, 240, 300),
    ):
        formats.append(
            _fmt(
                fid,
                w=w,
                h=h,
                v="avc1.4d401f",
                tbr=tbr,
                dur=dur,
                sized=False,
                manifest_url=mpd,
            )
        )
    formats.append(
        _fmt(
            "dash-audio",
            a="mp4a.40.2",
            ext="m4a",
            tbr=128,
            dur=dur,
            sized=False,
            manifest_url=mpd,
        )
    )
    for fid, w, h, tbr in (
        ("hls-1080", 1920, 1080, 5000),
        ("hls-720", 1280, 720, 2600),
    ):
        formats.append(
            _fmt(
                fid,
                w=w,
                h=h,
                v="avc1.4d401f",
                a="mp4a.40.2",
                tbr=tbr,
                dur=dur,
                proto="m3u8_native",
                sized=False,
            )
        )
    return _info("Reddit", formats, dur)


def site_twitter(dur):
    formats = []
    for tbr, w, h in (
        (256, 480, 270),
        (832, 640, 360),
        (2176, 1280, 720),
        (10368, 1920, 1080),
    ):
        # progressive MP4 variants: no codec information
        formats.append(
            _fmt(f"http-{tbr}", w=w, h=h, v=None, a=None, tbr=tbr, dur=dur, sized=False)
        )
        formats.append(
            _fmt(
                f"hls-{tbr}",
                w=w,
                h=h,
                v="avc1.640020",
                tbr=tbr,
                dur=dur,
                proto="m3u8_native",
                sized=False,
            )
        )
    for abr in (32, 64, 128):
        formats.append(
            _fmt(
                f"hls-audio-{abr}000-Audio",
                a="mp4a.40.2",
                tbr=abr,
                dur=dur,
                proto="m3u8_native",
                sized=False,
            )
        )
    return _info("Twitter", formats, dur)


def site_vimeo(dur):
    formats = []
    for fid, w, h, tbr in (
        ("1080p", 1920, 1080, 4500),
        ("720p", 1280, 720, 2300),
        ("540p", 960, 540, 1400),
        ("360p", 640, 360, 700),
    ):
        formats.append(
            _fmt(
                f"hls-fastly_skyfire-{fid}",
                w=w,
                h=h,
                v="avc1.640028",
                tbr=tbr,
                dur=dur,
                proto="m3u8_native",
                sized=False,
            )
        )
        formats.append(
            _fmt(
                f"dash-fastly_skyfire-video-{fid}",
                w=w,
                h=h,
                v="avc1.640028",
                tbr=tbr,
                dur=dur,
                proto="http_dash_segments",
                sized=False,
            )
        )
    formats.append(
        _fmt(
            "hls-fastly_skyfire-audio-high-Original",
            a="mp4a.40.2",
            tbr=192,
            dur=dur,
            proto="m3u8_native",
            sized=False,
        )
    )
    formats.append(
        _fmt(
            "dash-fastly_skyfire-audio-high",
            a="mp4a.40.2",
            ext="m4a",
            tbr=192,
            dur=dur,
            proto="http_dash_segments",
            sized=False,
        )
    )
    return _info("Vimeo", formats, dur)


def site_soundcloud(dur):
    formats = [
        _fmt("http_mp3_1_0", a="mp3", ext="mp3", tbr=128, dur=dur),
        _fmt(
            "hls_aac_160k",
            a="aac",
            ext="m4a",
            tbr=160,
            dur=dur,
            proto="m3u8_native",
            sized=False,
        ),
        _fmt(
            "hls_opus_64k",
            a="opus",
            ext="opus",
            tbr=64,
            dur=dur,
            proto="m3u8_native",
            sized=False,
        ),
    ]
    return _info("Soundcloud", formats, dur)


def site_silent_gif(dur):
    return _info(
        "Twitter", [_fmt("http", w=480, h=480, v=None, a="none", tbr=500, dur=dur)], dur
    )


def site_vp9_only(dur):
    formats = [
        _fmt("303", w=1920, h=1080, v="vp9", ext="webm", tbr=3000, dur=dur),
        _fmt("247", w=1280, h=720, v="vp9", ext="webm", tbr=1500, dur=dur),
        _fmt("251", a="opus", ext="webm", tbr=130, dur=dur),
    ]
    return _info("Vp9Only", formats, dur)


SITES = {
    "youtube": site_youtube,
    "instagram": site_instagram,
    "facebook": site_facebook,
    "tiktok": site_tiktok,
    "reddit": site_reddit,
    "twitter": site_twitter,
    "vimeo": site_vimeo,
    "soundcloud": site_soundcloud,
    "silent": site_silent_gif,
    "vp9only": site_vp9_only,
}


def _ydl_opts(extra=()):
    argv = [
        "--ignore-config",
        "--quiet",
        "--no-warnings",
        "--simulate",
        *downloader.format_args(),
        *extra,
    ]
    return yt_dlp.parse_options(argv).ydl_opts


def select_with_ytdlp(info):
    """Run the real -f/-S/--compat-options through yt-dlp's selector."""
    with yt_dlp.YoutubeDL(_ydl_opts()) as ydl:
        return ydl.process_ie_result(copy.deepcopy(info), download=False)


def _selected_size(result):
    parts = result.get("requested_formats") or [result]
    return sum(
        part.get("filesize") or part.get("filesize_approx") or 0 for part in parts
    )


@pytest.mark.parametrize(
    ("site", "duration", "expected"),
    [
        # Telegram-ready H.264/AAC that fits 50 MiB: best resolution <= 1080p
        ("youtube", 30, "137+140"),
        ("youtube", 180, "136+139"),  # 720p + low-rate AAC keeps the sum under budget
        ("youtube", 600, "18"),
        ("youtube", 1800, "160+139"),
        ("instagram", 30, "dash-1080v+dash-audio"),
        ("instagram", 180, "dash-720v+dash-audio"),
        ("facebook", 30, "1080p+audio"),
        ("facebook", 180, "720p+audio"),
        ("facebook", 600, "360p+audio"),
        ("tiktok", 30, "h264_1080p"),  # not the watermarked/HEVC variants
        ("tiktok", 180, "h264_720p"),
        ("reddit", 30, "dash-1080+dash-audio"),  # DASH (https) preferred over HLS
        ("reddit", 180, "dash-480+dash-audio"),  # sizes estimated from bitrate
        ("twitter", 30, "http-10368"),  # progressive MP4 over HLS
        ("twitter", 180, "http-2176"),
        (
            "vimeo",
            30,
            "hls-fastly_skyfire-1080p+hls-fastly_skyfire-audio-high-Original",
        ),
        (
            "vimeo",
            180,
            "hls-fastly_skyfire-540p+hls-fastly_skyfire-audio-high-Original",
        ),
        ("soundcloud", 180, "http_mp3_1_0"),
        ("silent", 30, "http"),
        # needs conversion: smallest sensible input for prepare_for_telegram
        ("youtube", 3600, "133+139"),
        ("instagram", 600, "dash-720v+dash-audio"),
        ("tiktok", 600, "h264_720p"),
        ("soundcloud", 3600, "hls_opus_64k"),
        ("vp9only", 30, "303+251"),
        ("vp9only", 180, "247+251"),  # fits the budget at 720p: one CRF re-encode
    ],
)
def test_default_selection_with_ytdlp_selector(site, duration, expected):
    result = select_with_ytdlp(SITES[site](duration))
    assert result["format_id"] == expected


READY = [
    (site, duration)
    for site in (
        "youtube",
        "instagram",
        "facebook",
        "tiktok",
        "reddit",
        "twitter",
        "vimeo",
    )
    for duration in (30, 60, 120, 180, 300)
] + [("youtube", 600), ("youtube", 1800), ("facebook", 600), ("twitter", 600)]


@pytest.mark.parametrize(("site", "duration"), READY)
def test_ready_selections_fit_the_budget_and_need_no_conversion(site, duration):
    result = select_with_ytdlp(SITES[site](duration))
    parts = result.get("requested_formats") or [result]
    assert 0 < _selected_size(result) <= 50 * MIB, result["format_id"]
    for part in parts:
        vcodec, acodec = part.get("vcodec"), part.get("acodec")
        assert vcodec in (None, "none") or vcodec.lower().startswith(("avc", "h264"))
        assert acodec in (None, "none") or acodec.lower().startswith(
            ("mp4a", "aac", "mp3")
        )
    assert result["ext"] == "mp4"
    assert any(part.get("vcodec") != "none" for part in parts)  # never audio only


def test_smaller_budget_picks_smaller_formats(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 20 * MIB)
    result = select_with_ytdlp(site_youtube(180))
    assert result["format_id"] == "18"  # 360p progressive instead of 720p
    assert _selected_size(result) <= 20 * MIB


@pytest.mark.parametrize(
    ("telegram_mib", "site", "duration"),
    [
        (2000, "youtube", 1800),
        (2000, "youtube", 3600),
        (2000, "vimeo", 1800),
        (2000, "reddit", 3600),
        (2000, "facebook", 1800),
        (2000, "twitter", 600),
        (2000, "instagram", 3600),
        (2000, "tiktok", 1800),
        (200, "vimeo", 1800),  # through the COMPRESS_INPUT_FACTOR tier
        (200, "facebook", 3600),
        (200, "tiktok", 3600),
    ],
)
def test_selection_never_exceeds_the_download_cap(
    monkeypatch, telegram_mib, site, duration
):
    # TELEGRAM_MAX_FILE_SIZE above MAX_DOWNLOAD_BYTES / 4 (local Bot API):
    # a first choice above the 500 MiB download cap would be refused by
    # fetch_info although a smaller format fits
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", telegram_mib * MIB)
    result = select_with_ytdlp(SITES[site](duration))
    assert 0 < _selected_size(result) <= 500 * MIB, result["format_id"]
    assert downloader._entry_problem(result) is None


def test_ready_selection_with_a_telegram_limit_above_the_download_cap(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 2000 * MIB)
    result = select_with_ytdlp(site_youtube(1800))
    assert result["format_id"] == "136+139"  # H.264/AAC 720p: no conversion
    assert _selected_size(result) <= downloader.selection_budget(500 * MIB)


# Sizes of real `yt-dlp -J` runs (DELIVERY-1): YouTube TQUqnOtUC_M (166 s)
# and Big Buck Bunny aqz-KE-bpKQ (635 s). The selector's fixed 0.95 video
# share leaves 5% of the budget (~2.6 MB) to the audio, so 139 (48 kbps
# HE-AAC) won although 140 (129 kbps AAC) fits with the same video.
def _youtube_real(duration, sizes):
    def audio(fid, codec, kbps, size, **extra):
        return _fmt(
            fid,
            a=codec,
            ext="m4a",
            abr=kbps,
            tbr=kbps,
            filesize=size,
            language="en",
            language_preference=10,
            **extra,
        )

    def video(fid, codec, w, h, size):
        return _fmt(fid, w=w, h=h, v=codec, filesize=size, fps=30)

    formats = [
        audio("139-20", "mp4a.40.5", 48.8, sizes["139"]),
        audio("140-20", "mp4a.40.2", 129.5, sizes["140"]),
        # a dubbed track and a DRC variant: never picked over the original
        _fmt(
            "140-21",
            a="mp4a.40.2",
            ext="m4a",
            abr=160,
            tbr=160,
            filesize=sizes["140"],
            language="es",
            language_preference=-1,
        ),
        audio(
            "140-drc",
            "mp4a.40.2",
            129.5,
            sizes["140"],
            format_note="DRC",
            preference=-10,
        ),
        _fmt("251", a="opus", ext="webm", abr=135, tbr=135, filesize=sizes["140"]),
        video("134", "avc1.4d401e", 640, 360, sizes["135"] // 2),
        video("135", "avc1.4d401f", 854, 480, sizes["135"]),
        video("136", "avc1.4d401f", 1280, 720, sizes["136"]),
        video("137", "avc1.640028", 1920, 1080, sizes["137"]),
        video("248", "vp9", 1920, 1080, sizes["137"] // 2),
    ]
    return _info("Youtube", formats, duration)


REAL_YOUTUBE = {
    # TQUqnOtUC_M: 136 + 140-20 = 32.6 MB fits the ~49.7 MB budget
    "TQUqnOtUC_M": (
        166,
        {
            "139": 1_013_737,
            "140": 2_687_689,
            "135": 15_000_000,
            "136": 29_891_246,
            "137": 60_000_000,
        },
    ),
    # aqz-KE-bpKQ: 135 + 140 = 28.2 + 10.3 MB = 38.5 MB fits too
    "aqz-KE-bpKQ": (
        635,
        {
            "139": 2_590_000,
            "140": 10_300_000,
            "135": 28_200_000,
            "136": 56_000_000,
            "137": 110_000_000,
        },
    ),
    # a short video: 1080p and AAC already
    "short": (
        30,
        {
            "139": 183_000,
            "140": 486_000,
            "135": 2_800_000,
            "136": 5_600_000,
            "137": 16_000_000,
        },
    ),
}


def _extract_like_fetch_info(info, tmp_path):
    """yt-dlp's own selection, then the item mapping of fetch_info."""
    selected = select_with_ytdlp(info)
    info_path = str(tmp_path / "info.json")
    extraction = downloader._build_media_info(
        "https://y.invalid/v", selected, info_path
    )
    [item] = extraction.media.items
    return selected, item


@pytest.mark.parametrize(
    ("video", "ytdlp_pick", "expected"),
    [
        ("TQUqnOtUC_M", "136+139-20", "136+140-20"),
        ("aqz-KE-bpKQ", "135+139-20", "135+140-20"),
        ("short", "137+140-20", "137+140-20"),
    ],
)
def test_good_aac_audio_replaces_the_low_rate_track_when_it_fits(
    tmp_path, video, ytdlp_pick, expected
):
    duration, sizes = REAL_YOUTUBE[video]
    selected, item = _extract_like_fetch_info(_youtube_real(duration, sizes), tmp_path)
    assert selected["format_id"] == ytdlp_pick  # what the -f selector alone picks
    assert item.format_id == expected  # same video, 129 kbps AAC
    video_id = expected.split("+")[0]
    assert item.filesize == sizes[video_id.removesuffix("-20")] + sizes["140"]
    assert item.filesize <= downloader.selection_budget(50 * MIB)
    assert item.acodec == "mp4a.40.2"
    # the download pins the pair, so yt-dlp downloads exactly these formats
    spec = downloader.format_args(item.format_id)[1]
    assert spec.startswith(f"{expected}/")


def test_pinned_upgraded_pair_is_what_ytdlp_downloads(tmp_path):
    duration, sizes = REAL_YOUTUBE["TQUqnOtUC_M"]
    raw = _youtube_real(duration, sizes)
    _, item = _extract_like_fetch_info(raw, tmp_path)
    argv = ["--ignore-config", "--quiet", "--no-warnings", "--simulate"]
    argv += downloader.format_args(item.format_id)
    with yt_dlp.YoutubeDL(yt_dlp.parse_options(argv).ydl_opts) as ydl:
        result = ydl.process_ie_result(copy.deepcopy(raw), download=False)
    assert result["format_id"] == "136+140-20"


def test_audio_is_not_upgraded_beyond_the_budget(tmp_path):
    # the synthetic 180 s case: 136 + 140 is over the budget, 136 + 139 stays
    _, item = _extract_like_fetch_info(site_youtube(180), tmp_path)
    assert item.format_id == "136+139"


def test_audio_upgrade_needs_the_default_selector(monkeypatch, tmp_path):
    duration, sizes = REAL_YOUTUBE["TQUqnOtUC_M"]
    selected = select_with_ytdlp(_youtube_real(duration, sizes))
    monkeypatch.setattr(config, "YTDLP_FORMAT", "136+139-20")
    assert downloader._upgrade_audio(selected) is selected
    monkeypatch.setattr(config, "YTDLP_FORMAT", None)
    assert downloader._upgrade_audio(selected)["format_id"] == "136+140-20"
    # a smaller Telegram limit leaves no room for the bigger track
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 31 * MIB)
    assert downloader._upgrade_audio(selected) is selected


def test_custom_format_is_used(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_FORMAT", "bv*[vcodec^=vp9]+ba[acodec=opus]")
    assert select_with_ytdlp(site_youtube(30))["format_id"] == "248+251"


# ---------------------------------------------------------------------------
# Subprocess handling
# ---------------------------------------------------------------------------

TREE_SCRIPT = textwrap.dedent("""
    import subprocess, sys, time
    grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    with open(sys.argv[1], "w") as fh:
        fh.write(str(grandchild.pid))
    sys.stderr.write("WARNING: working\\n")
    sys.stderr.flush()
    time.sleep(120)
    """)


def _alive(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            state = fh.read().rsplit(")", 1)[1].split()[0]
    except FileNotFoundError:
        return False
    return state not in ("Z", "X")


def _wait_dead(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def _wait_for_file(path: pathlib.Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.read_text().strip():
            return
        time.sleep(0.02)
    raise AssertionError(f"{path} was not written")


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")
def test_timeout_kills_the_whole_process_group(tmp_path):
    script = tmp_path / "tree.py"
    script.write_text(TREE_SCRIPT)
    pidfile = tmp_path / "grandchild.pid"
    started = time.monotonic()
    with pytest.raises(DownloadTimeout) as excinfo:
        run(
            run_command(
                [sys.executable, str(script), str(pidfile)],
                time_limit=1.5,
                label="fake yt-dlp",
            )
        )
    elapsed = time.monotonic() - started
    # the grandchild keeps our pipes open: without the group kill this would hang 120 s
    assert elapsed < 6, elapsed
    assert "fake yt-dlp timed out after 1.5s" in str(excinfo.value)
    assert excinfo.value.code == "timeout"
    assert excinfo.value.retryable is True
    assert "WARNING: working" in excinfo.value.stderr_tail
    assert _wait_dead(int(pidfile.read_text()))


@pytest.mark.skipif(not os.path.isdir("/proc"), reason="needs /proc")
def test_cancellation_kills_the_whole_process_group(tmp_path):
    script = tmp_path / "tree.py"
    script.write_text(TREE_SCRIPT)
    pidfile = tmp_path / "grandchild.pid"

    def grandchild_started():
        return pidfile.exists() and bool(pidfile.read_text().strip())

    async def scenario():
        task = asyncio.create_task(
            run_command(
                [sys.executable, str(script), str(pidfile)], time_limit=60, label="x"
            )
        )
        for _ in range(500):
            if grandchild_started():
                break
            await asyncio.sleep(0.02)
        assert grandchild_started()
        task.cancel()
        started = time.monotonic()
        with pytest.raises(asyncio.CancelledError):
            await task
        return time.monotonic() - started

    assert run(scenario()) < 5
    assert _wait_dead(int(pidfile.read_text()))


def test_monitor_can_abort_the_process(tmp_path):
    calls = []

    def monitor():
        calls.append(1)
        if len(calls) >= 2:
            raise TooLarge("too much")

    started = time.monotonic()
    with pytest.raises(TooLarge):
        run(
            run_command(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                time_limit=30,
                label="x",
                monitor=monitor,
                monitor_interval=0.1,
            )
        )
    assert time.monotonic() - started < 5


def test_capture_is_bounded_and_keeps_the_tail():
    code = "import sys; sys.stderr.write('W' * 2_000_000 + '\\nERROR: [x] y: Video unavailable\\n')"
    result = run(run_command([sys.executable, "-c", code], time_limit=30, label="x"))
    assert result.returncode == 0
    assert len(result.stderr) < downloader.CAPTURE_LIMIT + 200
    assert "bytes omitted" in result.stderr
    assert isinstance(classify_ytdlp_error(result.stderr), ContentUnavailable)


def test_stdout_to_private_file(tmp_path):
    out = tmp_path / "info.json"
    result = run(
        run_command(
            [sys.executable, "-c", "print('{}')"],
            time_limit=30,
            label="x",
            stdout_path=str(out),
        )
    )
    assert result.returncode == 0
    assert out.read_text().strip() == "{}"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_missing_executable_is_a_download_error(tmp_path):
    with pytest.raises(DownloadError, match="cannot start"):
        run(run_command([str(tmp_path / "missing")], time_limit=5, label="x"))


def test_output_size_guard(tmp_path):
    (tmp_path / "item-01.f137.mp4.part").write_bytes(b"x" * 600)
    (tmp_path / "item-01.temp.mp4").write_bytes(b"x" * 10_000)  # merge temp: ignored
    (tmp_path / "item-02.mp4").write_bytes(b"x" * 10_000)  # another item
    guard = downloader._OutputSizeGuard(str(tmp_path), "item-01.", 1000)
    guard()
    (tmp_path / "item-01.f140.m4a").write_bytes(b"x" * 600)
    with pytest.raises(TooLarge):
        guard()


# ---------------------------------------------------------------------------
# fetch_info with a fake yt-dlp (records argv, replays output)
# ---------------------------------------------------------------------------

FAKE_YTDLP = textwrap.dedent("""
    import json, os, sys, time
    argv = sys.argv[1:]
    with open(os.environ["FAKE_ARGV_LOG"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\\n")
    if "--cookies" in argv:
        # yt-dlp saves the cookie jar back to --cookies when it exits
        with open(argv[argv.index("--cookies") + 1], "a", encoding="utf-8") as fh:
            fh.write("# rewritten by yt-dlp\\n")
    if os.environ.get("FAKE_SLEEP"):
        time.sleep(float(os.environ["FAKE_SLEEP"]))
    if os.environ.get("FAKE_STDOUT"):
        sys.stdout.write(open(os.environ["FAKE_STDOUT"], encoding="utf-8").read())
    if os.environ.get("FAKE_STDERR"):
        sys.stderr.write(open(os.environ["FAKE_STDERR"], encoding="utf-8").read())
    sys.exit(int(os.environ.get("FAKE_RC", "0")))
    """)


@pytest.fixture
def fake_ytdlp(monkeypatch, tmp_path):
    """Replace yt-dlp with a script replaying canned output."""
    script = tmp_path / "fake_ytdlp.py"
    script.write_text(FAKE_YTDLP)
    argv_log = tmp_path / "argv.log"
    argv_log.touch()
    monkeypatch.setattr(
        downloader, "ytdlp_command", lambda: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_ARGV_LOG", str(argv_log))

    class Fake:
        def respond(self, *, stdout=None, stderr=None, rc=0, sleep=None):
            if stdout is not None:
                path = tmp_path / "fake_stdout.txt"
                path.write_text(
                    stdout if isinstance(stdout, str) else json.dumps(stdout)
                )
                monkeypatch.setenv("FAKE_STDOUT", str(path))
            if stderr is not None:
                path = tmp_path / "fake_stderr.txt"
                path.write_text(stderr)
                monkeypatch.setenv("FAKE_STDERR", str(path))
            monkeypatch.setenv("FAKE_RC", str(rc))
            if sleep is not None:
                monkeypatch.setenv("FAKE_SLEEP", str(sleep))

        def calls(self):
            return [json.loads(line) for line in argv_log.read_text().splitlines()]

    return Fake()


def dump_single_json(raw, tmp_dir=None, *extra):
    """What `yt-dlp -J` prints for the extractor output ``raw``.

    Runs the real yt-dlp CLI offline with our format options; the raw info is
    loaded with ``--load-info-json --no-clean-info-json`` (playlists included).
    ``extra`` are more yt-dlp options (e.g. ``--ignore-no-formats-error``).
    """
    tmp_dir = pathlib.Path(tmp_dir or os.environ.get("SMR_TEST_TMP", "/tmp"))
    raw_path = tmp_dir / f"raw-{os.getpid()}-{time.monotonic_ns()}.json"
    raw_path.write_text(json.dumps(raw))
    argv = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--ignore-config",
        "--no-clean-info-json",
        "--ies",
        "default,-generic",
        "--no-warnings",
        "--dump-single-json",
        *downloader.format_args(),
        "--playlist-items",
        f"1:{config.MAX_ITEMS_PER_LINK}",
        *extra,
        "--load-info-json",
        str(raw_path),
    ]
    proc = subprocess.run(
        argv, capture_output=True, text=True, timeout=120, check=False
    )
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout)


@pytest.fixture(autouse=True)
def _scratch_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("SMR_TEST_TMP", str(tmp_path))


def test_fetch_info_single_merged_video(fake_ytdlp, tmp_path):
    fake_ytdlp.respond(stdout=dump_single_json(site_youtube(180)))
    workdir = tmp_path / "work"
    url = "https://www.youtube.com/watch?v=abc"
    info = run(downloader.fetch_info(url, str(workdir)))
    assert isinstance(info, MediaInfo)
    assert info.url == url
    assert info.extractor_key == "Youtube"
    assert info.title == "Youtube title"
    assert info.is_live is False
    assert not info.is_playlist
    assert info.info_path == str(workdir / "info.json")
    assert (
        json.loads(pathlib.Path(info.info_path).read_text())["format_id"] == "136+139"
    )
    [item] = info.items
    assert item.index == 1
    assert item.kind == "video"
    assert item.format_id == "136+139"
    assert (item.width, item.height) == (1280, 720)
    assert item.duration == 180
    expected_size = int(2200 * 1000 / 8 * 180) + int(48 * 1000 / 8 * 180)
    assert item.filesize == expected_size
    assert item.direct_url is None  # merged formats cannot be fetched by Telegram
    assert item.ext == "mp4"
    assert "formats" not in info.raw and "requested_formats" not in info.raw
    [call] = fake_ytdlp.calls()
    assert call[-2:] == ["--", url]
    assert "--dump-single-json" in call


def test_fetch_info_progressive_item_exposes_direct_url(fake_ytdlp, tmp_path):
    raw = site_tiktok(30)
    for fmt in raw["formats"]:
        fmt["http_headers"] = {"Referer": "https://www.tiktok.com/"}
    fake_ytdlp.respond(stdout=dump_single_json(raw))
    info = run(
        downloader.fetch_info("https://www.tiktok.com/@u/video/1", str(tmp_path))
    )
    [item] = info.items
    assert item.format_id == "h264_1080p"
    assert item.direct_url == "https://cdn.invalid/h264_1080p"
    assert item.direct_ext == "mp4"
    assert item.filesize == int(3000 * 1000 / 8 * 30)
    assert item.http_headers.get("Referer") == "https://www.tiktok.com/"


def test_format_needing_cookies_has_no_direct_url(fake_ytdlp, tmp_path):
    data = dump_single_json(site_tiktok(30))
    data["cookies"] = "tt_chain_token=abc; Domain=.tiktok.com; Path=/"
    fake_ytdlp.respond(stdout=data)
    info = run(
        downloader.fetch_info("https://www.tiktok.com/@u/video/1", str(tmp_path))
    )
    assert info.items[0].direct_url is None


def test_item_mapping_details():
    entry = {
        "id": "x1",
        "title": "Clip",
        "duration": 12.5,
        "format_id": "hls-720+audio",
        "ext": "mp4",
        "vcodec": "avc1.64001f",
        "acodec": "mp4a.40.2",
        "requested_formats": [
            {
                "format_id": "hls-720",
                "vcodec": "avc1.64001f",
                "acodec": "none",
                "width": 720,
                "height": 1280,
                "filesize_approx": 1000,
                "url": "https://v/1",
                "protocol": "m3u8_native",
                "http_headers": {"Cookie": "a=b", "Referer": "https://site/"},
            },
            {
                "format_id": "audio",
                "vcodec": "none",
                "acodec": "mp4a.40.2",
                "filesize": None,
                "url": "https://a/1",
                "protocol": "m3u8_native",
            },
        ],
    }
    item = downloader._make_item(2, entry)
    assert (item.index, item.id, item.kind, item.duration) == (2, "x1", "video", 12.5)
    assert (item.width, item.height) == (720, 1280)
    assert item.filesize is None  # one part has an unknown size
    assert item.direct_url is None
    assert item.http_headers == {"Referer": "https://site/"}
    single_unknown = {
        "id": "y",
        "format_id": "0",
        "url": "https://v/2",
        "ext": "mp3",
        "vcodec": None,
        "acodec": None,
        "protocol": "https",
    }
    assert downloader._make_item(1, single_unknown).kind == "audio"
    assert downloader._make_item(1, {**single_unknown, "ext": "bin"}).kind == "unknown"


def test_fetch_info_audio_only_item(fake_ytdlp, tmp_path):
    fake_ytdlp.respond(stdout=dump_single_json(site_soundcloud(180)))
    info = run(downloader.fetch_info("https://soundcloud.com/a/b", str(tmp_path)))
    [item] = info.items
    assert item.kind == "audio"
    assert item.direct_url is None


def _playlist(entries, **extra):
    data = {
        "_type": "playlist",
        "id": "post",
        "title": "Post by someone",
        "extractor": "instagram",
        "extractor_key": "Instagram",
        "webpage_url": "https://example.invalid/p/post",
        "entries": entries,
    }
    data.update(extra)
    return data


def _entry(n, dur=10):
    entry = site_tiktok(dur)
    entry.update(
        id=f"item{n}",
        title=f"Item {n}",
        extractor="instagram",
        extractor_key="Instagram",
    )
    return entry


def test_fetch_info_playlist_items_capped_and_saved(fake_ytdlp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", 2)
    processed = dump_single_json(_playlist([_entry(n) for n in range(1, 5)]))
    fake_ytdlp.respond(stdout=processed)
    info = run(
        downloader.fetch_info("https://www.instagram.com/p/post/", str(tmp_path))
    )
    assert info.is_playlist
    assert [item.index for item in info.items] == [1, 2]
    assert [item.id for item in info.items] == ["item1", "item2"]
    assert info.entry_count == 4
    assert info.title == "Post by someone"
    for index in (1, 2):
        saved = json.loads((tmp_path / f"info-{index:02d}.json").read_text())
        assert saved["id"] == f"item{index}"
    [call] = fake_ytdlp.calls()
    assert call[call.index("--playlist-items") + 1] == "1:2"


def test_fetch_info_skips_failed_and_too_long_entries(
    fake_ytdlp, monkeypatch, tmp_path
):
    monkeypatch.setattr(config, "MAX_DURATION_SECONDS", 60)
    processed = dump_single_json(
        _playlist([_entry(1), _entry(2), _entry(3, dur=600), _entry(4)])
    )
    processed["entries"][1] = None  # an image entry yt-dlp failed to process
    fake_ytdlp.respond(
        stdout=processed, stderr="ERROR: [Instagram] x: No video formats found!", rc=1
    )
    info = run(
        downloader.fetch_info("https://www.instagram.com/p/post/", str(tmp_path))
    )
    assert [item.index for item in info.items] == [1, 4]
    assert info.skipped == {2: "no_media", 3: "too_long"}


def test_fetch_info_live(fake_ytdlp, tmp_path):
    data = dump_single_json(site_youtube(0))
    data.update(is_live=True, live_status="is_live", duration=None)
    fake_ytdlp.respond(stdout=data)
    with pytest.raises(LiveStream, match="is_live"):
        run(
            downloader.fetch_info("https://www.youtube.com/watch?v=live", str(tmp_path))
        )


def test_fetch_info_too_long(fake_ytdlp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_DURATION_SECONDS", 900)
    fake_ytdlp.respond(stdout=dump_single_json(site_youtube(1800)))
    with pytest.raises(TooLong, match="1800s exceeds the 900s limit"):
        run(
            downloader.fetch_info("https://www.youtube.com/watch?v=long", str(tmp_path))
        )


def test_fetch_info_too_large_for_the_download_cap(fake_ytdlp, tmp_path):
    fake_ytdlp.respond(stdout=dump_single_json(site_vp9_only(3600)))
    with pytest.raises(TooLarge, match="limit 500 MiB"):
        run(downloader.fetch_info("https://vp9.invalid/v", str(tmp_path)))


def test_fetch_info_error_is_classified(fake_ytdlp, tmp_path):
    stderr = (STDERR_FIXTURES / "instagram_login.txt").read_text(encoding="utf-8")
    fake_ytdlp.respond(stdout="", stderr=stderr, rc=1)
    with pytest.raises(AuthRequired) as excinfo:
        run(
            downloader.fetch_info(
                "https://www.instagram.com/reel/C3xYz12AbCd/", str(tmp_path)
            )
        )
    assert "rate-limit reached or login required" in excinfo.value.detail
    assert "WARNING" not in excinfo.value.detail


def test_fetch_info_empty_output_is_no_media(fake_ytdlp, tmp_path):
    fake_ytdlp.respond(stdout="", rc=0)
    with pytest.raises(NoMedia):
        run(downloader.fetch_info("https://x.invalid/v", str(tmp_path)))


def test_fetch_info_timeout(fake_ytdlp, tmp_path):
    fake_ytdlp.respond(stdout="{}", sleep=30)
    with pytest.raises(DownloadTimeout, match="yt-dlp extraction timed out after 1s"):
        run(downloader.fetch_info("https://x.invalid/v", str(tmp_path), timeout=1))


def test_cookies_file_is_copied_and_never_rewritten(fake_ytdlp, monkeypatch, tmp_path):
    source = tmp_path / "secret" / "cookies.txt"
    source.parent.mkdir()
    source.write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tTRUE\t0\tsid\tabc\n"
    )
    source.chmod(0o444)  # like a Kubernetes Secret mount
    original = source.read_bytes()
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", str(source))
    fake_ytdlp.respond(stdout=dump_single_json(site_tiktok(30)))
    workdir = tmp_path / "work"
    run(downloader.fetch_info("https://www.tiktok.com/@u/video/1", str(workdir)))
    [call] = fake_ytdlp.calls()
    used = call[call.index("--cookies") + 1]
    assert used != str(source)
    assert os.path.dirname(used) == str(workdir)
    assert not os.path.exists(used)  # the private copy is removed after the run
    assert source.read_bytes() == original
    assert stat.S_IMODE(source.stat().st_mode) == 0o444


def test_missing_cookies_file_is_not_fatal(fake_ytdlp, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", str(tmp_path / "missing.txt"))
    fake_ytdlp.respond(stdout=dump_single_json(site_tiktok(30)))
    run(downloader.fetch_info("https://www.tiktok.com/@u/video/1", str(tmp_path / "w")))
    [call] = fake_ytdlp.calls()
    assert "--cookies" not in call


# ---------------------------------------------------------------------------
# End to end: real yt-dlp, loopback HTTP server, --load-info-json
# ---------------------------------------------------------------------------

REAL_YTDLP_WRAPPER = textwrap.dedent("""
    import json, os, sys
    argv = sys.argv[1:]
    log = os.environ.get("FAKE_ARGV_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(argv) + "\\n")
    if "--" in argv:  # extraction: replace the URL with the raw extractor output
        argv = argv[: argv.index("--")] + [
            "--no-clean-info-json", "--load-info-json", os.environ["FAKE_RAW_INFO"]
        ]
    os.execv(sys.executable, [sys.executable, "-m", "yt_dlp", *argv])
    """)


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        return


class _StreamingHandler(_QuietHandler):
    """Streams /stream without Content-Length (like chunked CDN responses);
    /status/<code>/... answers with that HTTP status (e.g. a CDN 503)."""

    def do_GET(self):
        if self.path.startswith("/status/"):
            self.send_response(int(self.path.split("/")[2]))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        if not self.path.startswith("/stream"):
            return super().do_GET()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.end_headers()
        try:
            for _ in range(200):
                self.wfile.write(b"\0" * 256 * 1024)
                self.wfile.flush()
                time.sleep(0.05)
        except (BrokenPipeError, ConnectionResetError):
            return None
        return None


@pytest.fixture
def media_server(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    handler = functools.partial(_StreamingHandler, directory=str(root))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def real_ytdlp(monkeypatch, tmp_path):
    script = tmp_path / "ytdlp_wrapper.py"
    script.write_text(REAL_YTDLP_WRAPPER)
    raw_path = tmp_path / "raw_info.json"
    argv_log = tmp_path / "argv.log"
    argv_log.touch()
    monkeypatch.setattr(
        downloader, "ytdlp_command", lambda: [sys.executable, str(script)]
    )
    monkeypatch.setenv("FAKE_RAW_INFO", str(raw_path))
    monkeypatch.setenv("FAKE_ARGV_LOG", str(argv_log))

    def set_raw(raw):
        raw_path.write_text(json.dumps(raw))

    set_raw.calls = lambda: [
        json.loads(line) for line in argv_log.read_text().splitlines()
    ]
    return set_raw


def _ffmpeg(*args):
    subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-y", *args], check=True, timeout=60
    )


def _http_format(base, root, name, fid, **fields):
    fmt = {"format_id": fid, "url": f"{base}/{name}", "protocol": "http"}
    path = root / name
    if path.exists():
        fmt["filesize"] = path.stat().st_size
    fmt.update(fields)
    return fmt


def _raw_video(formats, *, vid="vid1", duration=2):
    return {
        "id": vid,
        "title": f"Title {vid}",
        "duration": duration,
        "extractor": "testsite",
        "extractor_key": "TestSite",
        "webpage_url": f"https://example.invalid/{vid}",
        "formats": formats,
    }


def test_download_progressive_end_to_end(real_ytdlp, media_server, tmp_path):
    root, base = media_server
    (root / "clip.mp4").write_bytes(b"\0\0\0\x18ftypmp42" + os.urandom(20_000))
    raw = _raw_video(
        [
            _http_format(
                base,
                root,
                "clip.mp4",
                "http-720",
                ext="mp4",
                vcodec="h264",
                acodec="aac",
                width=1280,
                height=720,
            )
        ]
    )
    real_ytdlp(raw)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    assert info.items[0].format_id == "http-720"
    assert info.items[0].direct_url == f"{base}/clip.mp4"
    [downloaded] = run(downloader.download(info, str(workdir)))
    assert downloaded.path == str(workdir / "item-01.mp4")
    assert downloaded.size == (root / "clip.mp4").stat().st_size
    assert downloaded.item is info.items[0]
    calls = real_ytdlp.calls()
    assert len(calls) == 2  # one extraction, one download: no re-extraction
    assert "--load-info-json" in calls[1] and "--" not in calls[1]


@needs_ffmpeg
def test_download_merges_separate_video_and_audio(real_ytdlp, media_server, tmp_path):
    root, base = media_server
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x240:rate=25",
        "-t",
        "2",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(root / "v.mp4"),
    )
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        "2",
        "-c:a",
        "aac",
        str(root / "a.m4a"),
    )
    raw = _raw_video(
        [
            _http_format(
                base,
                root,
                "v.mp4",
                "137",
                ext="mp4",
                vcodec="avc1.4d401e",
                acodec="none",
                width=320,
                height=240,
            ),
            _http_format(
                base, root, "a.m4a", "140", ext="m4a", vcodec="none", acodec="mp4a.40.2"
            ),
        ]
    )
    real_ytdlp(raw)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    assert info.items[0].format_id == "137+140"
    [downloaded] = run(downloader.download(info, str(workdir)))
    assert downloaded.path == str(workdir / "item-01.mp4")
    probe = json.loads(
        subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_streams",
                downloaded.path,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
    )
    assert sorted(s["codec_type"] for s in probe["streams"]) == ["audio", "video"]
    leftovers = [p.name for p in workdir.iterdir() if p.name.startswith("item-01.f")]
    assert leftovers == []


def test_download_skipped_by_max_filesize_is_too_large(
    real_ytdlp, media_server, monkeypatch, tmp_path
):
    root, base = media_server
    (root / "big.mp4").write_bytes(os.urandom(3 * MIB))
    # size unknown to the extractor: only the HTTP Content-Length reveals it
    raw = _raw_video(
        [
            {
                "format_id": "http",
                "url": f"{base}/big.mp4",
                "protocol": "http",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
            }
        ]
    )
    real_ytdlp(raw)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", MIB)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    with pytest.raises(TooLarge, match="max-filesize"):
        run(downloader.download(info, str(workdir)))


@needs_ffmpeg
def test_partial_merge_never_returns_the_audio_part(
    real_ytdlp, media_server, monkeypatch, tmp_path
):
    root, base = media_server
    (root / "v.mp4").write_bytes(os.urandom(3 * MIB))
    _ffmpeg("-f", "lavfi", "-i", "sine", "-t", "2", "-c:a", "aac", str(root / "a.m4a"))
    raw = _raw_video(
        [
            {
                "format_id": "137",
                "url": f"{base}/v.mp4",
                "protocol": "http",
                "ext": "mp4",
                "vcodec": "avc1.4d401e",
                "acodec": "none",
                "width": 1920,
                "height": 1080,
            },
            _http_format(
                base, root, "a.m4a", "140", ext="m4a", vcodec="none", acodec="mp4a.40.2"
            ),
        ]
    )
    real_ytdlp(raw)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", MIB)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    assert info.items[0].kind == "video"
    with pytest.raises(TooLarge):
        run(downloader.download(info, str(workdir)))


def test_streaming_without_content_length_is_capped(
    real_ytdlp, media_server, monkeypatch, tmp_path
):
    _, base = media_server
    raw = _raw_video(
        [
            {
                "format_id": "http",
                "url": f"{base}/stream.mp4",
                "protocol": "http",
                "ext": "mp4",
                "vcodec": "h264",
                "acodec": "aac",
            }
        ]
    )
    real_ytdlp(raw)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", MIB)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    started = time.monotonic()
    with pytest.raises(TooLarge, match="download exceeded 1 MiB"):
        run(downloader.download(info, str(workdir)))
    assert time.monotonic() - started < 20


def _dash_format(base, fragments, *, fid="dash-240"):
    """A segmented DASH format (yt-dlp's http_dash_segments downloader)."""
    return {
        "format_id": fid,
        "ext": "mp4",
        "vcodec": "avc1.64000d",
        "acodec": "mp4a.40.2",
        "width": 320,
        "height": 240,
        "tbr": 300,
        "protocol": "http_dash_segments",
        "url": f"{base}/manifest.mpd",
        "manifest_url": f"{base}/manifest.mpd",
        "fragment_base_url": f"{base}/",
        "fragments": [{"path": path, "duration": 2} for path in fragments],
    }


def test_server_error_on_a_fragment_is_retryable(real_ytdlp, media_server, tmp_path):
    # the CDN answers 503 to the first DASH fragment until yt-dlp gives up:
    # a transient failure, not "the content was removed"
    root, base = media_server
    (root / "seg1.m4s").write_bytes(b"\0" * 1000)
    raw = _raw_video(
        [_dash_format(base, ["status/503/seg0.m4s", "seg1.m4s"])], duration=4
    )
    real_ytdlp(raw)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    with pytest.raises(DownloadError) as excinfo:
        run(downloader.download(info, str(workdir)))
    err = excinfo.value
    assert (err.code, err.retryable) == ("failed", True)
    assert "HTTP Error 503" in err.detail


def _hls_segments(root, count=3):
    """Real 2 s MPEG-TS segments of one H.264/AAC clip, written to ``root``."""
    src = root / "src.mp4"
    _ffmpeg(
        "-f",
        "lavfi",
        "-i",
        "testsrc=size=320x240:rate=25",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440",
        "-t",
        str(2 * count),
        "-c:v",
        "libx264",
        "-g",
        "50",
        "-sc_threshold",
        "0",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        str(src),
    )
    _ffmpeg(
        "-i",
        str(src),
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        "2",
        "-reset_timestamps",
        "0",
        str(root / "seg%d.ts"),
    )
    src.unlink()
    return sorted(path.name for path in root.glob("seg*.ts"))


@needs_ffmpeg
@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [(503, "failed", True), (404, "unavailable", False)],
)
def test_a_lost_fragment_is_never_delivered(
    real_ytdlp, media_server, tmp_path, status, code, retryable
):
    # By default yt-dlp skips a fragment it cannot get and keeps going (after
    # a 404 it even exits 0): the result would be a video with a hole,
    # delivered and recorded as done.
    root, base = media_server
    segments = _hls_segments(root)
    segments[1] = f"status/{status}/{segments[1]}"
    playlist = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:2"]
    for name in segments:
        playlist += ["#EXTINF:2.0,", name]
    (root / "index.m3u8").write_text("\n".join([*playlist, "#EXT-X-ENDLIST", ""]))
    hls = {
        "format_id": "hls-240",
        "ext": "mp4",
        "vcodec": "avc1.64000d",
        "acodec": "mp4a.40.2",
        "width": 320,
        "height": 240,
        "tbr": 300,
        "protocol": "m3u8_native",
        "url": f"{base}/index.m3u8",
        "manifest_url": f"{base}/index.m3u8",
    }
    real_ytdlp(_raw_video([hls], duration=6))
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/vid1", str(workdir)))
    with pytest.raises(DownloadError) as excinfo:
        run(downloader.download(info, str(workdir)))
    err = excinfo.value
    assert (err.code, err.retryable) == (code, retryable)
    assert f"HTTP Error {status}" in err.detail
    assert not (workdir / "item-01.mp4").exists()


def test_a_file_from_a_failed_run_is_discarded(monkeypatch, tmp_path):
    # whatever yt-dlp managed to write, an exit status != 0 means an error
    # (e.g. a fragment it gave up on): the file is not returned, but deleted
    info = _fake_media_info(tmp_path, 1)
    (tmp_path / "info-01.json").write_text("{}")
    produced = []

    async def failed_run(argv, **kwargs):
        template = argv[argv.index("--output") + 1].replace("%%", "%")
        path = template.replace("%(ext)s", "mp4")
        pathlib.Path(path).write_bytes(b"\0" * 1000)
        produced.append(path)
        paths_file = argv[argv.index("--print-to-file") + 2].replace("%%", "%")
        pathlib.Path(paths_file).write_text(path + "\n")
        stderr = (
            "ERROR: \r[download] Got error: HTTP Error 503: Service Unavailable. "
            "Giving up after 10 retries\n"
        )
        return downloader.CommandResult(1, "", stderr, 1.0)

    monkeypatch.setattr(downloader, "run_command", failed_run)
    with pytest.raises(DownloadError, match="HTTP Error 503") as excinfo:
        run(downloader.download(info, str(tmp_path)))
    assert excinfo.value.retryable is True
    assert produced and not os.path.exists(produced[0])


def test_download_multi_item_post_in_order(real_ytdlp, media_server, tmp_path):
    root, base = media_server
    entries = []
    for n in (1, 2, 3):
        (root / f"clip{n}.mp4").write_bytes(os.urandom(10_000 + n))
        entry = _raw_video(
            [
                _http_format(
                    base,
                    root,
                    f"clip{n}.mp4",
                    f"http-{n}",
                    ext="mp4",
                    vcodec="h264",
                    acodec="aac",
                    width=720,
                    height=1280,
                )
            ],
            vid=f"media{n}",
        )
        entries.append(entry)
    entries[1]["formats"] = []  # an image: yt-dlp reports an error for this entry only
    real_ytdlp(_playlist(entries))
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info("https://example.invalid/p/post", str(workdir)))
    assert [item.index for item in info.items] == [1, 3]
    assert info.skipped == {2: "no_media"}
    files = run(downloader.download(info, str(workdir)))
    assert [os.path.basename(f.path) for f in files] == ["item-01.mp4", "item-03.mp4"]
    assert [f.size for f in files] == [10_001, 10_003]
    assert [f.item.id for f in files] == ["media1", "media3"]
    only_last = run(downloader.download(info, str(workdir), items=[3]))
    assert [f.item.index for f in only_last] == [3]
    with pytest.raises(ValueError, match="unknown item"):
        run(downloader.download(info, str(workdir), items=[2]))


def _fake_media_info(tmp_path, count):
    items = [
        downloader.MediaItem(
            index=n,
            id=f"id{n}",
            title=None,
            kind="video",
            duration=10.0,
            width=720,
            height=1280,
            filesize=1000,
            direct_url=None,
            direct_ext=None,
            http_headers={},
            thumbnail=None,
            uploader=None,
            webpage_url=None,
        )
        for n in range(1, count + 1)
    ]
    return MediaInfo(
        url="https://example.invalid/p",
        extractor_key="Test",
        title=None,
        is_live=False,
        items=items,
        info_path=str(tmp_path / "info.json"),
        raw={"_type": "playlist"},
        entry_count=count,
    )


def test_multi_item_failures_are_skipped_unless_all_fail(monkeypatch, tmp_path):
    info = _fake_media_info(tmp_path, 3)

    async def fake_item(info, item, workdir, *, time_limit):
        if item.index == 2:
            raise TooLarge("item 2 is huge")
        return downloader.DownloadedFile(f"/w/item-{item.index:02d}.mp4", 10, item)

    monkeypatch.setattr(downloader, "_download_item", fake_item)
    files = run(downloader.download(info, str(tmp_path)))
    assert [f.item.index for f in files] == [1, 3]

    async def always_fail(info, item, workdir, *, time_limit):
        raise AuthRequired(f"item {item.index}")

    monkeypatch.setattr(downloader, "_download_item", always_fail)
    with pytest.raises(AuthRequired, match="item 1"):
        run(downloader.download(info, str(tmp_path)))
    single = _fake_media_info(tmp_path, 1)
    with pytest.raises(AuthRequired):
        run(downloader.download(single, str(tmp_path)))


def test_download_timeout_bounds_the_whole_call(monkeypatch, tmp_path):
    info = _fake_media_info(tmp_path, 3)
    limits = []

    async def slow_item(info, item, workdir, *, time_limit):
        limits.append(time_limit)
        await asyncio.sleep(0.3)
        return downloader.DownloadedFile("/w/x.mp4", 1, item)

    monkeypatch.setattr(downloader, "_download_item", slow_item)
    files = run(downloader.download(info, str(tmp_path), timeout=0.5))
    assert [f.item.index for f in files] == [1, 2]  # no time left for item 3
    assert limits[0] == pytest.approx(0.5, abs=0.05)
    assert limits[1] < limits[0]
    limits.clear()
    run(downloader.download(info, str(tmp_path)))
    assert limits == [120.0, 120.0, 120.0]  # DOWNLOAD_TIMEOUT per item


def test_download_rejects_unknown_keywords(tmp_path):
    with pytest.raises(TypeError, match="max_bytes"):
        run(
            downloader.download(
                _fake_media_info(tmp_path, 1), str(tmp_path), max_bytes=1
            )
        )


# ---------------------------------------------------------------------------
# Pictures: photo posts and the photos of carousels (Instagram)
# ---------------------------------------------------------------------------
KEEP_PICTURES = "--ignore-no-formats-error"


def _picture_entry(n, *, sized=False, extractor_key="Instagram", **extra):
    """Raw item with no media formats, only the post's image candidates."""
    candidates = [(150, 150), (640, 800), (1080, 1350)]
    thumbnails = [
        {
            "url": f"https://scontent.cdninstagram.com/v/p{n}_{w}x{h}.jpg?stp=dst-jpg",
            **({"width": w, "height": h} if sized else {}),
        }
        for w, h in candidates
    ]
    entry = {
        "id": f"pic{n}",
        "title": f"Photo {n}",
        "extractor": extractor_key.lower(),
        "extractor_key": extractor_key,
        "formats": [],
        "thumbnails": thumbnails,
        "http_headers": {"Referer": "https://www.instagram.com/"},
        "webpage_url": f"https://www.instagram.com/p/pic{n}/",
    }
    entry.update(extra)
    return entry


def test_fetch_argv_keeps_pictures_only_when_asked():
    url = "https://www.instagram.com/p/x/"
    assert KEEP_PICTURES not in downloader.build_fetch_argv(url)
    argv = downloader.build_fetch_argv(url, images=True)
    assert argv.index(KEEP_PICTURES) < argv.index("--") and argv[-1] == url


def test_only_image_extractors_have_pictures():
    assert downloader.images_supported("Instagram")
    for key in ("TikTok", "Youtube", "Twitter", None, ""):
        assert not downloader.images_supported(key)


def test_photo_post_becomes_one_image_item(fake_ytdlp, tmp_path):
    processed = dump_single_json(_picture_entry(1), tmp_path, KEEP_PICTURES)
    fake_ytdlp.respond(
        stdout=processed, stderr="WARNING: [Instagram] pic1: There is no video"
    )
    url = "https://www.instagram.com/p/pic1/"
    info = run(downloader.fetch_info(url, str(tmp_path), images=True))
    [item] = info.items
    assert (item.kind, item.format_id, item.ext) == ("image", "image", "jpg")
    assert not info.is_playlist
    saved = json.loads((tmp_path / "info-01.json").read_text())
    [picture] = saved["formats"]
    # yt-dlp's best thumbnail: the full-size candidate
    assert picture["url"].endswith("p1_1080x1350.jpg?stp=dst-jpg")
    assert picture["http_headers"] == {"Referer": "https://www.instagram.com/"}
    assert (picture["vcodec"], picture["acodec"]) == ("none", "none")
    info_json, _paths = downloader._prepare_item_files(info, item, str(tmp_path))
    assert info_json == str(tmp_path / "info-01.json")  # not the raw info.json
    [call] = fake_ytdlp.calls()
    assert KEEP_PICTURES in call


def test_carousel_mixes_videos_and_pictures(fake_ytdlp, tmp_path):
    processed = dump_single_json(
        _playlist([_entry(1), _picture_entry(2), _picture_entry(3, sized=True)]),
        tmp_path,
        KEEP_PICTURES,
    )
    fake_ytdlp.respond(stdout=processed)
    url = "https://www.instagram.com/p/post/"
    info = run(downloader.fetch_info(url, str(tmp_path), images=True))
    assert [(item.index, item.kind) for item in info.items] == [
        (1, "video"),
        (2, "image"),
        (3, "image"),
    ]
    for index in (2, 3):
        saved = json.loads((tmp_path / f"info-{index:02d}.json").read_text())
        assert saved["format_id"] == "image"
        assert saved["url"].endswith(f"p{index}_1080x1350.jpg?stp=dst-jpg")
    video = json.loads((tmp_path / "info-01.json").read_text())
    assert video["format_id"] != "image"


@pytest.mark.parametrize(
    "entry",
    [
        # another extractor: an item without formats is not a picture
        _picture_entry(1, extractor_key="Facebook"),
        # a video that lost its formats must not become its cover picture
        _picture_entry(1, duration=12.0),
        # nothing to send
        _picture_entry(1, thumbnails=[]),
    ],
)
def test_items_that_are_not_pictures(entry):
    extraction = downloader._build_media_info("u", entry, "/nonexistent/info.json")
    assert extraction.media.items == []
    assert [problem.code for problem in extraction.problems.values()] == ["no_media"]


def test_best_picture_of_an_item():
    sized = _picture_entry(1, sized=True)
    sized["thumbnails"].reverse()  # the order does not matter with sizes
    assert downloader._best_image(sized).endswith("p1_1080x1350.jpg?stp=dst-jpg")
    unsized = _picture_entry(1)
    unsized["thumbnail"] = unsized["thumbnails"][1]["url"]  # yt-dlp's pick: ignored
    assert downloader._best_image(unsized).endswith("p1_1080x1350.jpg?stp=dst-jpg")
    # Instagram: the size is in stp=; the original candidate asks for none
    cdn = "https://scontent.cdninstagram.com/v/t39/1_n.jpg?stp=dst-jpg_e35_{}tt6&oh=x"
    instagram = {
        "thumbnails": [
            {"url": cdn.format("s1080x1080_")},
            {"url": cdn.format("")},
            {"url": cdn.format("p640x640_")},
        ]
    }
    assert downloader._best_image(instagram) == cdn.format("")
    del instagram["thumbnails"][1]
    assert downloader._best_image(instagram) == cdn.format("s1080x1080_")
    assert downloader._best_image({"thumbnails": [{"url": "ftp://x/y.jpg"}]}) is None
    assert downloader._best_image({}) is None


@pytest.mark.parametrize(
    ("url", "ext"),
    [
        ("https://cdn.invalid/a/b.jpg?x=1", "jpg"),
        ("https://cdn.invalid/a/b.JPEG", "jpg"),
        ("https://cdn.invalid/a/b.webp", "webp"),
        ("https://cdn.invalid/a/b.heic", "heic"),
        ("https://cdn.invalid/a/b", "jpg"),
        ("https://cdn.invalid/a/b.php?f=x.png", "jpg"),
    ],
)
def test_picture_extension(url, ext):
    assert downloader._image_ext(url) == ext


# ---------------------------------------------------------------------------
# Cookie-less fallback: its yt-dlp-shaped dict is downloaded by yt-dlp
# ---------------------------------------------------------------------------
SLIDESHOW_URL = "https://www.tiktok.com/@u/photo/7240568259186019630"


def _fallback_slideshow(base, photos):
    headers = {"Referer": "https://www.tiktok.com/"}

    def entry(number, fid, ext, acodec, name):
        fmt = {
            "format_id": fid,
            "url": f"{base}/{name}",
            "ext": ext,
            "vcodec": "none",
            "acodec": acodec,
            "protocol": "http",
            "http_headers": headers,
        }
        return {
            "id": f"7240568259186019630-{number}",
            "title": "slideshow",
            "extractor": "TikTok",
            "extractor_key": "TikTok",
            "webpage_url": SLIDESHOW_URL,
            "formats": [fmt],
            **fmt,
        }

    entries = [
        entry(n, downloader.IMAGE_FORMAT_ID, "jpg", "none", f"p{n}.jpg")
        for n in range(1, photos + 1)
    ]
    entries.append(entry(photos + 1, "music", "mp3", "mp3", "music.mp3"))
    return {
        "_type": "playlist",
        "id": "7240568259186019630",
        "title": "slideshow",
        "extractor": "TikTok",
        "extractor_key": "TikTok",
        "webpage_url": SLIDESHOW_URL,
        "entries": entries,
        "_smr_backend": "tiktok_player",
        "_smr_max_items": len(entries),
    }


def test_fallback_slideshow_is_downloaded_by_ytdlp_from_its_info_json(
    monkeypatch, media_server, tmp_path
):
    from src import fallback

    root, base = media_server
    for number in range(1, 5):
        (root / f"p{number}.jpg").write_bytes(b"\xff\xd8\xff\xe0" + os.urandom(2000))
    (root / "music.mp3").write_bytes(b"ID3" + os.urandom(4000))
    # more photos than MAX_ITEMS_PER_LINK: a slideshow keeps all of them
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", 3)
    calls = []

    async def ytdlp_fails(url, workdir, *, timeout, images):
        raise AuthRequired("TikTok is requiring login for access to this content")

    async def extract(url, platform, workdir, *, timeout):
        calls.append((url, platform, timeout))
        return _fallback_slideshow(base, 4)

    monkeypatch.setattr(downloader, "_ytdlp_media", ytdlp_fails)
    monkeypatch.setattr(fallback, "should_try", lambda *a, **k: True)
    monkeypatch.setattr(fallback, "extract", extract)
    monkeypatch.setattr(config, "FALLBACK_TIMEOUT", 20.0, raising=False)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True, raising=False)
    workdir = tmp_path / "work"
    info = run(downloader.fetch_info(SLIDESHOW_URL, str(workdir)))
    assert calls == [(SLIDESHOW_URL, "tiktok", 20.0)]
    assert info.backend == "tiktok_player"
    assert [item.kind for item in info.items] == ["image"] * 4 + ["audio"]
    assert info.info_path == str(workdir / "fallback" / "info.json")
    files = run(downloader.download(info, str(workdir)))
    assert [os.path.basename(f.path) for f in files] == [
        "item-01.jpg",
        "item-02.jpg",
        "item-03.jpg",
        "item-04.jpg",
        "item-05.mp3",
    ]
    assert files[-1].size == (root / "music.mp3").stat().st_size


def test_fallback_that_went_first_is_not_tried_again_after_ytdlp(
    monkeypatch, tmp_path
):
    """The breaker sends the link to the fallback first; when it cannot serve
    it, yt-dlp runs and its failure stands (no second fallback call)."""
    from src import fallback

    calls = []
    noted = []

    async def ytdlp_fails(url, workdir, *, timeout, images):
        raise AuthRequired("TikTok is requiring login for access to this content")

    async def extract(url, platform, workdir, *, timeout):
        calls.append(url)

    monkeypatch.setattr(downloader, "_ytdlp_media", ytdlp_fails)
    monkeypatch.setattr(fallback, "prefer_fallback", lambda *a, **k: True)
    monkeypatch.setattr(fallback, "should_try", lambda *a, **k: True)
    monkeypatch.setattr(fallback, "note_ytdlp_failure", lambda *a: noted.append(a))
    monkeypatch.setattr(fallback, "extract", extract)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True, raising=False)
    with pytest.raises(AuthRequired):
        run(downloader.fetch_info(SLIDESHOW_URL, str(tmp_path / "work")))
    assert calls == [SLIDESHOW_URL]
    assert [platform for platform, _ in noted] == ["tiktok"]


def test_extraction_failures_name_the_backend_that_decided_them(
    monkeypatch, tmp_path
):
    from src import fallback

    async def ytdlp_fails(url, workdir, *, timeout, images):
        raise AuthRequired("TikTok is requiring login for access to this content")

    async def deleted(url, platform, workdir, *, timeout):
        raise downloader.ContentUnavailable("TikTok reports the post as deleted")

    async def nothing(url, platform, workdir, *, timeout):
        return None

    monkeypatch.setattr(downloader, "_ytdlp_media", ytdlp_fails)
    monkeypatch.setattr(fallback, "prefer_fallback", lambda *a, **k: False)
    monkeypatch.setattr(fallback, "should_try", lambda *a, **k: True)
    monkeypatch.setattr(fallback, "note_ytdlp_failure", lambda *a: None)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True, raising=False)
    monkeypatch.setattr(fallback, "extract", deleted)
    with pytest.raises(downloader.ContentUnavailable) as raised:
        run(downloader.fetch_info(SLIDESHOW_URL, str(tmp_path / "a")))
    assert raised.value.backend == "tiktok_player"
    # the fallback could not serve it: yt-dlp's own failure stands
    monkeypatch.setattr(fallback, "extract", nothing)
    with pytest.raises(AuthRequired) as raised:
        run(downloader.fetch_info(SLIDESHOW_URL, str(tmp_path / "b")))
    assert raised.value.backend == downloader.YTDLP_BACKEND
