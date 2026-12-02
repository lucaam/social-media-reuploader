"""Regression tests of the delivery fixes (round two).

Real SQLite database (one temp file per test); fakes replace yt-dlp
(``downloader.fetch_info``/``download``), ffmpeg (``media.*``) and the
Telegram Bot API (``telegram_api.*``), as in tests/test_worker.py. The
fallback integration of ``downloader.fetch_info`` is tested by patching
``downloader._ytdlp_media`` and the ``src.fallback`` policy. No network.
"""

import asyncio
import logging
import os
import re
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

import pytest

from src import (
    bot,
    config,
    db,
    downloader,
    fallback,
    media,
    messages,
    pipeline,
    telegram_api,
    worker,
)
from src.downloader import (
    AuthRequired,
    ContentUnavailable,
    DownloadedFile,
    MediaInfo,
    MediaItem,
    NoMedia,
    TooLong,
    classify_ytdlp_error,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TOKEN = "123456:TEST-token-for-the-delivery-tests-00"
MIB = 1024 * 1024
URL = "https://www.instagram.com/p/AAA/"
DIRECT = "https://video.twimg.com/ext_tw_video/1/pu/vid/1280x720/a.mp4"
UPLOADS = (
    "send_video",
    "send_audio",
    "send_document",
    "send_photo",
    "send_media_group",
)
NO_ACCOUNT = (
    "{} richiede l'accesso con un account per scaricare questo contenuto "
    "e il bot non ne ha uno configurato."
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeTelegram:
    METHODS = (*UPLOADS, "send_message", "set_message_reaction", "delete_message")

    def __init__(self):
        self.calls = []
        self.answers = defaultdict(list)
        self._next_id = 900

    def install(self, monkeypatch):
        for method in self.METHODS:
            monkeypatch.setattr(telegram_api, method, self._fake(method))
        monkeypatch.setattr(telegram_api, "edit_message_text", self._fake("edit"))

    def _fake(self, method):
        async def call(token, chat_id, *args, **kwargs):
            assert token == TOKEN
            self.calls.append((method, chat_id, args, kwargs))
            if self.answers[method]:
                return self.answers[method].pop(0)
            if method in ("set_message_reaction", "delete_message", "edit"):
                return {"ok": True, "result": True}
            if method == "send_media_group":
                return {"ok": True, "result": [self._message() for _ in args[0]]}
            return {"ok": True, "result": self._message()}

        return call

    def _message(self):
        self._next_id += 1
        return {"message_id": self._next_id}

    def of(self, *methods):
        return [call for call in self.calls if call[0] in methods]

    def reactions(self, message_id=None):
        return [
            call[2][1]
            for call in self.of("set_message_reaction")
            if message_id is None or call[2][0] == message_id
        ]

    def texts(self):
        return [call[2][0] for call in self.of("send_message")]

    def captions(self):
        return [call[3].get("caption") for call in self.of(*UPLOADS[:-1])] + [
            entry.get("caption")
            for call in self.of("send_media_group")
            for entry in call[2][0]
        ]


def make_item(index=1, kind="video", **overrides):
    values = {
        "index": index,
        "id": f"id{index}",
        "title": f"title {index}",
        "kind": kind,
        "duration": 12.0,
        "width": 1080,
        "height": 1920,
        "filesize": 2 * MIB,
        "direct_url": None,
        "direct_ext": None,
        "http_headers": {},
        "thumbnail": None,
        "uploader": "someone",
        "webpage_url": None,
    }
    values.update(overrides)
    return MediaItem(**values)


class FakeSite:
    def __init__(self):
        self.items = [make_item(1)]
        self.extractor_key = "Instagram"
        self.entry_count = None
        self.skipped = {}
        self.backend = downloader.YTDLP_BACKEND
        self.fetch_errors = []

    async def fetch_info(self, url, workdir, *, timeout=None, images=False):
        if self.fetch_errors:
            raise self.fetch_errors.pop(0)
        return MediaInfo(
            url=url,
            extractor_key=self.extractor_key,
            title="title",
            is_live=False,
            items=list(self.items),
            info_path=os.path.join(workdir, "info.json"),
            raw={},
            entry_count=self.entry_count or len(self.items),
            skipped=dict(self.skipped),
            backend=self.backend,
        )

    async def download(self, info, workdir, *, items=None, timeout=None):
        files = []
        for item in info.items:
            ext = {"image": "jpg", "audio": "mp3"}.get(item.kind, "mp4")
            path = os.path.join(workdir, f"item-{item.index:02d}.{ext}")
            await asyncio.to_thread(Path(path).write_bytes, b"\0" * 1000)
            files.append(DownloadedFile(path, 1000, item))
        return files


class FakeMedia:
    def __init__(self):
        self.errors = {}

    def _probe(self, *, video, audio, size):
        return media.ProbeResult(
            has_video=video,
            has_audio=audio,
            duration=12.0 if audio else None,
            width=720,
            height=1280,
            display_width=720,
            display_height=1280,
            vcodec="h264" if video else None,
            acodec="aac" if audio else None,
            container="mp4",
            size=size,
            rotation=0,
        )

    async def prepare_for_telegram(
        self, path, workdir, *, max_bytes, probe_result=None
    ):
        index = int(os.path.basename(path)[5:7])
        if index in self.errors:
            raise self.errors[index]
        video = not path.endswith(".mp3")
        probe = self._probe(video=video, audio=True, size=1000)
        return media.PreparedMedia(path, probe, False, "none", 1000)

    async def prepare_image(self, path, workdir):
        probe = self._probe(video=True, audio=False, size=1000)
        return media.PreparedMedia(path, probe, False, "none", 1000)

    async def make_thumbnail(self, path, out_dir, *, duration=None):
        return None


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    db.init_db()
    for name, value in {
        "TMP_DIR": str(tmp_path / "work"),
        "KEEP_DOWNLOADED_FILES": False,
        "TELEGRAM_SERVER_FETCH": True,
        "TELEGRAM_URL_FETCH_MAX_SIZE": 20 * MIB,
        "TELEGRAM_MAX_FILE_SIZE": 50 * MIB,
        "WORKER_MAX_ATTEMPTS": 3,
        "WORKER_RETRY_BACKOFF_SECONDS": 30,
        "WORKER_GENERATE_THUMBNAIL": False,
        "MAX_DURATION_SECONDS": 3600,
        "YTDLP_COOKIES_PATH": None,
        "YTDLP_COOKIES": None,
        "YTDLP_COOKIES_FROM_BROWSER": None,
    }.items():
        monkeypatch.setattr(config, name, value, raising=False)
    tg = FakeTelegram()
    tg.install(monkeypatch)
    site = FakeSite()
    monkeypatch.setattr(downloader, "fetch_info", site.fetch_info)
    monkeypatch.setattr(downloader, "download", site.download)
    fake_media = FakeMedia()
    monkeypatch.setattr(media, "prepare_for_telegram", fake_media.prepare_for_telegram)
    monkeypatch.setattr(media, "prepare_image", fake_media.prepare_image)
    monkeypatch.setattr(media, "make_thumbnail", fake_media.make_thumbnail)
    return SimpleNamespace(tg=tg, site=site, media=fake_media, tmp=tmp_path)


def run(coro):
    return asyncio.run(coro)


def new_request(
    chat_id=42,
    url=URL,
    *,
    chat_type="private",
    message_id=7,
    description="guarda che bello",
    provider="Instagram",
    site=None,
    **fields,
):
    return db.create_request(
        chat_id,
        url,
        normalized_url=url,
        provider=provider,
        site=site or (provider or "").lower() or None,
        chat_type=chat_type,
        original_message_id=message_id,
        description=description,
        **fields,
    )


def force(request_id, **columns):
    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.write() as conn:
        conn.execute(
            f"UPDATE requests SET {sets} WHERE id = ?", (*columns.values(), request_id)
        )


def process_id(request_id):
    row = db.claim_request(request_id)
    assert row is not None
    result = run(pipeline.process(TOKEN, row, pipeline.JobState.from_row(row)))
    return result, db.get_request(request_id)


def process_new(**kwargs):
    return process_id(new_request(**kwargs))


# ---------------------------------------------------------------------------
# DELIVERY-2: a server-side URL fetch records what Telegram stored
# ---------------------------------------------------------------------------
def server_fetch_item():
    # yt-dlp's estimate for X's http-2176 (tbr x duration): about 3x too large
    return make_item(1, direct_url=DIRECT, filesize=4_212_736)


@pytest.mark.parametrize("field", ["video", "animation", "document"])
def test_server_fetch_stores_the_size_telegram_reports(env, field):
    env.site.items = [server_fetch_item()]
    answer = {"message_id": 77, field: {"file_id": "f", "file_size": 1_404_023}}
    env.tg.answers["send_video"].append({"ok": True, "result": answer})
    result, row = process_new()
    assert result.method == "server_fetch"
    assert result.bytes_sent == 1_404_023
    assert row["original_size"] == row["final_size"] == 1_404_023
    assert row["sent_message_id"] == 77


def test_server_fetch_without_a_reported_size_stores_no_size(env):
    env.site.items = [server_fetch_item()]
    env.tg.answers["send_video"].append({"ok": True, "result": {"message_id": 78}})
    result, row = process_new()
    assert result.method == "server_fetch"
    assert result.bytes_sent == 0
    assert row["original_size"] is None and row["final_size"] is None
    assert row["status"] == "done"


# ---------------------------------------------------------------------------
# DELIVERY-3: a login wall without cookies is not called "private"
# ---------------------------------------------------------------------------
def test_login_wall_without_cookies_names_the_site(env):
    env.site.fetch_errors.append(AuthRequired("TikTok is requiring login"))
    _, row = process_new(url="https://www.tiktok.com/@u/video/1", provider="TikTok")
    assert row["error_code"] == "auth_required"
    assert row["site"] == "tiktok"
    assert env.tg.texts() == [NO_ACCOUNT.format("TikTok")]


def test_login_wall_of_reddit_without_cookies(env):
    env.site.fetch_errors.append(AuthRequired("Account authentication is required"))
    process_new(url="https://www.reddit.com/r/a/comments/6rrwyj/x/", provider="Reddit")
    assert env.tg.texts() == [NO_ACCOUNT.format("Reddit")]


def test_login_wall_of_an_unknown_site_says_questo_sito(env):
    env.site.fetch_errors.append(AuthRequired("login required"))
    request_id = new_request()
    force(request_id, site=None)
    process_id(request_id)
    assert env.tg.texts() == [NO_ACCOUNT.format("Questo sito")]


def test_login_wall_with_cookies_keeps_the_private_text(env, monkeypatch):
    cookies = env.tmp / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", str(cookies))
    env.site.fetch_errors.append(AuthRequired("This account is private"))
    process_new()
    assert env.tg.texts() == [messages.failure("auth_required")]
    assert "privato" in env.tg.texts()[0]


def test_unreadable_cookies_count_as_no_account(env, monkeypatch):
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", str(env.tmp / "missing.txt"))
    assert not downloader.cookies_configured()
    env.site.fetch_errors.append(AuthRequired("login required"))
    process_new()
    assert env.tg.texts() == [NO_ACCOUNT.format("Instagram")]
    monkeypatch.setattr(config, "YTDLP_COOKIES_FROM_BROWSER", "firefox")
    assert downloader.cookies_configured()


def test_docs_say_reddit_and_tiktok_need_cookies():
    text = (REPO_ROOT / "docs" / "deploy.md").read_text(encoding="utf-8")
    assert re.search(r"Reddit[^\n]*TikTok|TikTok[^\n]*Reddit", text)


# ---------------------------------------------------------------------------
# DELIVERY-4: partial posts say what is missing
# ---------------------------------------------------------------------------
def test_post_with_more_entries_than_delivered_gets_the_note(env):
    env.site.items = [make_item(i) for i in range(1, 11)]
    env.site.entry_count = 12
    process_new()
    [album] = env.tg.of("send_media_group")
    first = album[2][0][0]["caption"]
    assert first == "guarda che bello\n\nInviati 10 di 12 elementi"
    assert all("caption" not in entry for entry in album[2][0][1:])


def test_item_that_fails_to_convert_is_counted_as_missing(env):
    env.site.items = [make_item(i) for i in range(1, 4)]
    env.media.errors[2] = downloader.ConversionFailed("broken")
    process_new()
    [album] = env.tg.of("send_media_group")
    assert len(album[2][0]) == 2
    assert album[2][0][0]["caption"].endswith("Inviati 2 di 3 elementi")


def test_items_skipped_while_extracting_are_counted(env):
    env.site.items = [make_item(1)]
    env.site.skipped = {2: "no_media"}
    process_new(description=None)
    [send] = env.tg.of("send_video")
    assert send[3]["caption"] == "Inviato 1 di 2 elementi"


def test_complete_post_has_no_note(env):
    env.site.items = [make_item(i) for i in range(1, 4)]
    process_new()
    [album] = env.tg.of("send_media_group")
    assert album[2][0][0]["caption"] == "guarda che bello"


def test_partial_note_is_never_cut(env):
    env.site.items = [make_item(i) for i in range(1, 3)]
    env.site.entry_count = 5
    process_new(description="x" * 2000)
    [album] = env.tg.of("send_media_group")
    caption = album[2][0][0]["caption"]
    assert caption.endswith("\n\nInviati 2 di 5 elementi")
    assert len(caption) <= messages.CAPTION_LIMIT


def test_partial_note_is_on_a_server_fetch_too(env):
    env.site.items = [server_fetch_item()]
    env.site.entry_count = 3
    process_new()
    [send] = env.tg.of("send_video")
    assert send[3]["caption"].endswith("Inviato 1 di 3 elementi")


def test_partial_and_compression_notes_share_the_caption():
    note = messages.join_notes(
        messages.partial_note(2, 3), messages.compression_note(10 * MIB, 5 * MIB)
    )
    assert note == "Inviati 2 di 3 elementi\nVideo compresso: 10,0 MB → 5,0 MB"
    assert messages.partial_note(3, 3) is None
    assert messages.partial_note(0, 3) is None
    assert messages.join_notes(None, "") is None


# ---------------------------------------------------------------------------
# DELIVERY-6: an expired share link is unavailable, not unsupported
# ---------------------------------------------------------------------------
EXPIRED_SHARE_LINK = (
    "[vm.tiktok] Extracting URL: https://vm.tiktok.com/ZMhvqjqjQ/\n"
    "[vm.tiktok] ZMhvqjqjQ: Downloading webpage\n"
    "ERROR: No suitable extractor found for URL "
    "https://www.tiktok.com/?_r=1&_d=secret&_svg=1\n"
)


def test_share_link_that_redirects_to_a_page_without_media_is_unavailable():
    err = classify_ytdlp_error(
        EXPIRED_SHARE_LINK, returncode=1, url="https://vm.tiktok.com/ZMhvqjqjQ/"
    )
    assert isinstance(err, ContentUnavailable)
    assert err.code == "unavailable"
    assert "secret" not in err.detail  # still redacted
    assert "rimosso" in messages.failure(err.code)


def test_unsupported_url_of_the_request_itself_stays_unsupported():
    stderr = "ERROR: Unsupported URL: https://www.example.com/news/\n"
    for url in ("https://www.example.com/news", "https://example.com/news/", None):
        err = classify_ytdlp_error(stderr, returncode=1, url=url)
        assert err.code == "unsupported", url
    err = classify_ytdlp_error(EXPIRED_SHARE_LINK, returncode=1)
    assert err.code == "unsupported"  # without the request URL: as before


def test_fetch_info_passes_the_request_url_to_the_classification(monkeypatch, tmp_path):
    async def fake_run(argv, **kwargs):
        Path(kwargs["stdout_path"]).write_text("")
        return downloader.CommandResult(1, "", EXPIRED_SHARE_LINK, 0.1)

    monkeypatch.setattr(downloader, "run_command", fake_run)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False, raising=False)
    with pytest.raises(ContentUnavailable):
        run(downloader.fetch_info("https://vm.tiktok.com/ZMhvqjqjQ/", str(tmp_path)))


# ---------------------------------------------------------------------------
# QUEUE-11: Instagram's "rate-limit reached or login required" is retried
# ---------------------------------------------------------------------------
INSTAGRAM_THROTTLE = (
    "ERROR: [Instagram] DRxyz: Requested content is not available, rate-limit "
    "reached or login required. Use --cookies, --cookies-from-browser, "
    "--username and --password, --netrc-cmd, or --netrc (instagram) to provide "
    "account credentials\n"
)


def test_instagram_throttle_is_a_retryable_login_wall():
    err = classify_ytdlp_error(INSTAGRAM_THROTTLE, returncode=1)
    assert isinstance(err, AuthRequired)
    assert err.code == "auth_required"
    assert err.retryable is True
    assert err.retry_after >= 300
    plain = classify_ytdlp_error("ERROR: [Instagram] x: login required\n")
    assert plain.code == "auth_required" and plain.retryable is False
    assert plain.retry_after is None


def test_instagram_throttle_is_retried_then_fails_as_auth_required(env):
    request_id = new_request()
    env.site.fetch_errors.append(classify_ytdlp_error(INSTAGRAM_THROTTLE))
    before = time.time()
    result, row = process_id(request_id)
    assert result.outcome == pipeline.Outcome.RETRY
    assert result.retry_at >= before + 300
    assert row["status"] == "queued"
    assert env.tg.texts() == []
    force(request_id, not_before=None, attempts=2)  # the last attempt is next
    env.site.fetch_errors.append(classify_ytdlp_error(INSTAGRAM_THROTTLE))
    result, row = process_id(request_id)
    assert result.outcome == pipeline.Outcome.FAILED
    assert row["status"] == "failed" and row["error_code"] == "auth_required"
    assert env.tg.texts() == [NO_ACCOUNT.format("Instagram")]


# ---------------------------------------------------------------------------
# INTAKE-10: one reaction for all the links of a message
# ---------------------------------------------------------------------------
def two_links(chat_type="private", chat_id=42):
    first = new_request(chat_id=chat_id, chat_type=chat_type, url=URL)
    second = new_request(
        chat_id=chat_id, chat_type=chat_type, url="https://www.instagram.com/p/BBB/"
    )
    return first, second


def test_success_then_failure_ends_with_the_trophy(env):
    first, second = two_links()
    process_id(first)
    assert env.tg.reactions() == ["👀"]  # the other link is still queued
    env.site.fetch_errors.append(downloader.ContentUnavailable("gone"))
    process_id(second)
    assert env.tg.reactions() == ["👀", "👀", "🏆"]
    assert env.tg.texts() == [messages.failure("unavailable")]  # private: explained


def test_failure_then_success_ends_with_the_trophy(env):
    first, second = two_links(chat_type="group", chat_id=-1001)
    env.site.fetch_errors.append(downloader.ContentUnavailable("gone"))
    process_id(first)
    assert env.tg.reactions() == ["👀"]
    assert env.tg.texts() == []  # group: the other link decides
    process_id(second)
    assert env.tg.reactions() == ["👀", "👀", "🏆"]


def test_all_links_failed_ends_with_the_banana(env):
    first, second = two_links()
    env.site.fetch_errors.extend(
        [downloader.ContentUnavailable("gone"), NoMedia("nothing")]
    )
    process_id(first)
    process_id(second)
    assert env.tg.reactions() == ["👀", "👀", "🍌"]
    assert len(env.tg.texts()) == 2


def test_no_final_reaction_while_a_link_is_still_queued(env):
    first, second = two_links()
    third = new_request(url="https://www.instagram.com/p/CCC/")
    process_id(first)
    env.site.fetch_errors.append(downloader.ContentUnavailable("gone"))
    process_id(second)
    assert env.tg.reactions() == ["👀", "👀"]
    process_id(third)
    assert env.tg.reactions()[-1] == "🏆"


def test_refused_and_cancelled_links_of_the_message_do_not_count(env):
    first, second = two_links()
    force(second, status="cancelled")
    third = new_request(url="https://www.instagram.com/p/CCC/")
    force(third, status="rate_limited")
    process_id(first)
    assert env.tg.reactions() == ["👀", "🏆"]


def test_links_of_other_messages_do_not_count(env):
    new_request(message_id=8)  # queued, another message
    process_new()
    assert env.tg.reactions() == ["👀", "🏆"]


# ---------------------------------------------------------------------------
# Fallback integration in the pipeline
# ---------------------------------------------------------------------------
def test_backend_is_recorded_on_every_attempt(env):
    env.site.backend = "tiktok_player"
    env.site.extractor_key = "TikTok"
    _, row = process_new(url="https://www.tiktok.com/@u/video/1", provider="TikTok")
    assert row["backend"] == "tiktok_player"
    env.site.backend = downloader.YTDLP_BACKEND
    _, row = process_new(url="https://www.tiktok.com/@u/video/2", provider="TikTok")
    assert row["backend"] == "yt-dlp"


def test_fallback_slideshow_is_posted_as_albums_then_the_music(env):
    env.site.extractor_key = "TikTok"
    env.site.backend = "tiktok_player"
    env.site.items = [make_item(i, "image") for i in range(1, 17)]
    env.site.items.append(make_item(17, "audio"))
    _, row = process_new(
        url="https://www.tiktok.com/@u/photo/7240568259186019630", provider="TikTok"
    )
    assert row["status"] == "done"
    groups = [call[2][0] for call in env.tg.of("send_media_group")]
    assert [len(group) for group in groups] == [10, 6, 1]
    assert {entry["type"] for entry in groups[0] + groups[1]} == {"photo"}
    assert groups[2][0]["type"] == "audio"
    assert groups[0][0]["caption"] == "guarda che bello"


def test_ytdlp_slideshow_with_only_the_music_is_still_refused(env):
    env.site.extractor_key = "TikTok"
    env.site.items = [make_item(1, "audio")]
    _, row = process_new(
        url="https://www.tiktok.com/@u/video/7240568259186019630", provider="TikTok"
    )
    assert row["error_code"] == "no_media"
    assert env.tg.texts() == [messages.failure("no_media", slideshow=True)]
    assert row["backend"] == "yt-dlp"


def test_failure_log_line_carries_the_version(env, monkeypatch, caplog):
    monkeypatch.setattr("src.__version__", "9.8.7")
    env.site.fetch_errors.append(downloader.ContentUnavailable("gone"))
    with caplog.at_level(logging.WARNING, logger="src.pipeline"):
        process_new()
    assert any(
        "failed: [unavailable] gone (version 9.8.7)" in record.getMessage()
        for record in caplog.records
    )


# ---------------------------------------------------------------------------
# Fallback integration in downloader.fetch_info
# ---------------------------------------------------------------------------
TIKTOK_URL = "https://www.tiktok.com/@u/video/7059698374567611694"


def tiktok_video_dict(**extra):
    fmt = {
        "format_id": "h264_540p",
        "url": "https://v19-webapp-prime.tiktok.com/video/a.mp4",
        "ext": "mp4",
        "vcodec": "h264",
        "acodec": "aac",
        "width": 576,
        "height": 1024,
        "filesize": 3_000_000,
        "protocol": "https",
        "http_headers": {"Referer": "https://www.tiktok.com/"},
    }
    return {
        "id": "7059698374567611694",
        "title": "video",
        "extractor": "TikTok",
        "extractor_key": "TikTok",
        "webpage_url": TIKTOK_URL,
        "duration": 15,
        "formats": [fmt],
        **{k: fmt[k] for k in ("format_id", "url", "ext", "vcodec", "acodec")},
        "_smr_backend": "tiktok_player",
        **extra,
    }


def ytdlp_audio_only(url, workdir):
    return MediaInfo(
        url=url,
        extractor_key="TikTok",
        title="music",
        is_live=False,
        items=[make_item(1, "audio")],
        info_path=os.path.join(workdir, "info.json"),
        raw={},
    )


class Policy:
    """src.fallback's policy and extract(), recorded."""

    def __init__(self, monkeypatch, *, try_it=True, prefer=False, result=None):
        self.try_it = try_it
        self.prefer = prefer
        self.result = result
        self.should = []
        self.noted = []
        self.extracts = []
        monkeypatch.setattr(fallback, "should_try", self._should_try)
        monkeypatch.setattr(fallback, "prefer_fallback", self._prefer)
        monkeypatch.setattr(fallback, "note_ytdlp_failure", self._note)
        monkeypatch.setattr(fallback, "extract", self._extract)

    def _should_try(self, platform, error, *, cookies_configured, slideshow=False):
        self.should.append((platform, error, cookies_configured, slideshow))
        return self.try_it

    def _prefer(self, platform, *, cookies_configured):
        return self.prefer

    def _note(self, platform, error):
        self.noted.append((platform, error))

    async def _extract(self, url, platform, workdir, *, timeout):
        self.extracts.append((url, platform, workdir, timeout))
        if isinstance(self.result, BaseException):
            raise self.result
        if callable(self.result):
            return await self.result()
        return self.result


@pytest.fixture
def ytdlp(monkeypatch):
    """downloader._ytdlp_media: an error to raise or a MediaInfo factory."""
    state = SimpleNamespace(outcome=None, calls=0)

    async def fake(url, workdir, *, timeout, images):
        state.calls += 1
        if isinstance(state.outcome, BaseException):
            raise state.outcome
        return state.outcome(url, workdir)

    monkeypatch.setattr(downloader, "_ytdlp_media", fake)
    for name, value in {
        "TIKTOK_FALLBACK": True,
        "INSTAGRAM_FALLBACK": True,
        "FALLBACK_TIMEOUT": 20.0,
        "YTDLP_COOKIES_PATH": None,
        "YTDLP_COOKIES": None,
        "YTDLP_COOKIES_FROM_BROWSER": None,
        "MAX_ITEMS_PER_LINK": 10,
        "MAX_DURATION_SECONDS": 3600,
        "MAX_DOWNLOAD_BYTES": 500 * MIB,
    }.items():
        monkeypatch.setattr(config, name, value, raising=False)
    return state


def test_login_wall_is_served_by_the_fallback(monkeypatch, ytdlp, tmp_path, caplog):
    wall = AuthRequired("TikTok is requiring login for access to this content")
    ytdlp.outcome = wall
    policy = Policy(monkeypatch, result=tiktok_video_dict())
    with caplog.at_level(logging.INFO, logger="src.downloader"):
        info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert info.backend == "tiktok_player"
    assert [item.format_id for item in info.items] == ["h264_540p"]
    assert info.items[0].http_headers == {"Referer": "https://www.tiktok.com/"}
    assert policy.should == [("tiktok", wall, False, False)]
    assert policy.noted == [("tiktok", wall)]
    [(url, platform, workdir, timeout)] = policy.extracts
    assert (url, platform, timeout) == (TIKTOK_URL, "tiktok", 20.0)
    assert workdir == str(tmp_path / "fallback")
    assert os.path.isfile(info.info_path)
    assert any(
        "[TikTok via tiktok_player]: 1 item(s)" in record.getMessage()
        for record in caplog.records
    )


def test_fallback_without_an_answer_raises_the_original_error(
    monkeypatch, ytdlp, tmp_path
):
    wall = AuthRequired("login required")
    ytdlp.outcome = wall
    Policy(monkeypatch, result=None)
    with pytest.raises(AuthRequired) as excinfo:
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert excinfo.value is wall


@pytest.mark.parametrize(
    "result", [RuntimeError("bug"), {"_type": "playlist", "entries": []}]
)
def test_broken_or_empty_fallback_answers_keep_the_original_error(
    monkeypatch, ytdlp, tmp_path, result
):
    wall = AuthRequired("login required")
    ytdlp.outcome = wall
    Policy(monkeypatch, result=result)
    with pytest.raises(AuthRequired) as excinfo:
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert excinfo.value is wall


def test_fallback_that_hangs_is_abandoned(monkeypatch, ytdlp, tmp_path):
    wall = AuthRequired("login required")
    ytdlp.outcome = wall
    monkeypatch.setattr(downloader, "FALLBACK_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(config, "FALLBACK_TIMEOUT", 0.0, raising=False)

    async def hang():
        await asyncio.sleep(30)

    Policy(monkeypatch, result=hang)
    started = time.monotonic()
    with pytest.raises(AuthRequired):
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert time.monotonic() - started < 5


def test_deleted_post_reported_by_the_fallback_wins(monkeypatch, ytdlp, tmp_path):
    ytdlp.outcome = AuthRequired("login required")
    Policy(monkeypatch, result=ContentUnavailable("nil_core_data"))
    with pytest.raises(ContentUnavailable):
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))


def test_too_long_post_of_the_fallback_is_refused_as_too_long(
    monkeypatch, ytdlp, tmp_path
):
    ytdlp.outcome = AuthRequired("login required")
    Policy(monkeypatch, result=tiktok_video_dict(duration=7200))
    with pytest.raises(TooLong):
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))


def test_errors_the_policy_refuses_are_raised_without_the_fallback(
    monkeypatch, ytdlp, tmp_path
):
    ytdlp.outcome = ContentUnavailable("removed")
    policy = Policy(monkeypatch, try_it=False, result=tiktok_video_dict())
    with pytest.raises(ContentUnavailable):
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert policy.extracts == []


def test_other_sites_never_reach_the_fallback(monkeypatch, ytdlp, tmp_path):
    ytdlp.outcome = AuthRequired("Sign in to confirm you're not a bot")
    policy = Policy(monkeypatch, result=tiktok_video_dict())
    with pytest.raises(AuthRequired):
        run(downloader.fetch_info("https://www.youtube.com/watch?v=x", str(tmp_path)))
    assert policy.should == [] and policy.noted == [] and policy.extracts == []


def test_breaker_tries_the_fallback_before_ytdlp(monkeypatch, ytdlp, tmp_path):
    ytdlp.outcome = AuthRequired("login required")
    policy = Policy(monkeypatch, prefer=True, result=tiktok_video_dict())
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert info.backend == "tiktok_player"
    assert ytdlp.calls == 0 and len(policy.extracts) == 1


def test_breaker_falls_back_to_ytdlp_when_the_fallback_fails(
    monkeypatch, ytdlp, tmp_path
):
    ytdlp.outcome = ytdlp_audio_only
    policy = Policy(monkeypatch, prefer=True, try_it=False, result=None)
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert info.backend == "yt-dlp"
    assert ytdlp.calls == 1 and len(policy.extracts) == 1


def slideshow_dict(photos):
    def entry(number, fid, ext, acodec):
        fmt = {
            "format_id": fid,
            "url": f"https://p16-sign.tiktokcdn-eu.com/{number}.{ext}",
            "ext": ext,
            "vcodec": "none",
            "acodec": acodec,
            "protocol": "https",
        }
        return {"id": f"s-{number}", "title": "s", "formats": [fmt], **fmt}

    entries = [
        entry(n, downloader.IMAGE_FORMAT_ID, "jpg", "none") for n in range(photos)
    ]
    entries.append(entry(photos, "music", "mp3", "mp3"))
    return {
        "_type": "playlist",
        "id": "7240568259186019630",
        "extractor_key": "TikTok",
        "entries": entries,
        "_smr_backend": "tiktok_player",
        "_smr_max_items": len(entries),
    }


def test_ytdlp_slideshow_music_is_replaced_by_the_photos(monkeypatch, ytdlp, tmp_path):
    ytdlp.outcome = ytdlp_audio_only
    policy = Policy(monkeypatch, result=slideshow_dict(16))
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert policy.should == [("tiktok", None, False, True)]
    assert info.backend == "tiktok_player"
    assert len(info.items) == 17  # every photo, beyond MAX_ITEMS_PER_LINK
    assert [item.kind for item in info.items] == ["image"] * 16 + ["audio"]
    assert info.entry_count == 17 and info.skipped == {}


def test_a_lower_max_items_per_link_does_not_cut_a_slideshow(
    monkeypatch, ytdlp, tmp_path
):
    # documented (README, usage.md, configuration.md): slideshows are always
    # posted whole, photos and music, whatever MAX_ITEMS_PER_LINK says
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", 2)
    ytdlp.outcome = ytdlp_audio_only
    Policy(monkeypatch, result=slideshow_dict(16))
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert [item.kind for item in info.items] == ["image"] * 16 + ["audio"]


def test_slideshow_items_are_capped(monkeypatch, ytdlp, tmp_path):
    ytdlp.outcome = ytdlp_audio_only
    Policy(monkeypatch, result=slideshow_dict(40))
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert len(info.items) == downloader.MAX_SLIDESHOW_ITEMS


def test_ytdlp_slideshow_music_stays_when_the_fallback_cannot_help(
    monkeypatch, ytdlp, tmp_path
):
    ytdlp.outcome = ytdlp_audio_only
    Policy(monkeypatch, result=None)
    info = run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert info.backend == "yt-dlp"
    assert [item.kind for item in info.items] == ["audio"]


def test_disabled_platform_never_reaches_the_fallback(monkeypatch, ytdlp, tmp_path):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    ytdlp.outcome = AuthRequired("login required")
    policy = Policy(monkeypatch, prefer=True, result=tiktok_video_dict())
    with pytest.raises(AuthRequired):
        run(downloader.fetch_info(TIKTOK_URL, str(tmp_path)))
    assert policy.extracts == [] and policy.should == []


def test_cookies_are_passed_to_the_policy(monkeypatch, ytdlp, tmp_path):
    cookies = tmp_path / "cookies.txt"
    cookies.write_text("# Netscape HTTP Cookie File\n")
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", str(cookies))
    wall = AuthRequired("login required")
    ytdlp.outcome = wall
    policy = Policy(monkeypatch, try_it=False)
    with pytest.raises(AuthRequired):
        run(downloader.fetch_info(URL, str(tmp_path)))
    assert policy.should == [("instagram", wall, True, False)]


# ---------------------------------------------------------------------------
# Texts for the queue package
# ---------------------------------------------------------------------------
def test_texts_of_interrupted_and_cancelled_requests():
    assert messages.failure("interrupted") == (
        "Non sono riuscito a elaborare questo contenuto: il bot si è riavviato "
        "più volte durante il lavoro. Riprova più tardi."
    )
    assert messages.failure("cancelled") == (
        "Richiesta annullata dall'amministratore del bot."
    )


# ---------------------------------------------------------------------------
# OPS-5: the shutdown fits the pod's grace period
# ---------------------------------------------------------------------------
def test_chart_leaves_the_shutdown_time_the_bot_needs():
    template = (
        REPO_ROOT / "charts/social-media-reuploader/templates/deployment.yaml"
    ).read_text(encoding="utf-8")
    match = re.search(r"max 0 \(sub \$grace (\d+)\)", template)
    assert match, "WORKER_SHUTDOWN_TIMEOUT is no longer derived from the grace"
    margin = int(match.group(1))
    # after WORKER_SHUTDOWN_TIMEOUT: handlers drained, cancelled jobs put their
    # rows back, pending notices, background tasks (all sequential)
    after = (
        bot.HANDLER_DRAIN_SECONDS
        + worker.CANCEL_GRACE_SECONDS
        + worker.NOTICE_GRACE_SECONDS
        + worker.CANCEL_GRACE_SECONDS
    )
    assert after <= margin == 45
    for grace in (60, 180, 300):  # small, medium, large
        assert max(0, grace - margin) + after <= grace
