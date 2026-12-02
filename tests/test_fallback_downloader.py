"""The fallback's dicts through the downloader, like yt-dlp's own output.

``_build_media_info`` turns them into ``MediaItem``s (video, image and audio
kinds) and the real yt-dlp downloads their formats with ``--load-info-json``
from a loopback HTTP server (the CDN URLs are pointed to it), without
extracting again.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import threading
from pathlib import Path
from typing import ClassVar

import pytest

from src import config, downloader
from src.fallback import instagram, tiktok

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fallback"
URL = "https://www.tiktok.com/@a/video/6742501081818877190"


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 50 * 1024 * 1024)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", 500 * 1024 * 1024)
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", 10)
    monkeypatch.setattr(config, "MAX_DURATION_SECONDS", 3600)
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", None)
    monkeypatch.setattr(config, "YTDLP_PROXY", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES", None)
    monkeypatch.setattr(config, "YTDLP_COOKIES_FROM_BROWSER", None)
    monkeypatch.setattr(config, "YTDLP_IMPERSONATE", None, raising=False)
    monkeypatch.setattr(config, "YTDLP_FORMAT", None, raising=False)


def build(info: dict, tmp_path: Path, url: str = URL) -> downloader._Extraction:
    info_path = tmp_path / downloader.INFO_JSON_NAME
    downloader._write_json(str(info_path), info)
    return downloader._build_media_info(url, info, str(info_path))


# ---------------------------------------------------------------------------
# _build_media_info
# ---------------------------------------------------------------------------
def test_tiktok_video_item(tmp_path):
    info = tiktok.build_info(load("tiktok_video.json"), "6742501081818877190")
    extraction = build(info, tmp_path)
    media = extraction.media
    assert media.extractor_key == "TikTok"
    assert not extraction.problems
    [item] = media.items
    assert item.kind == "video"
    assert item.format_id == "normal_540_0"
    assert (item.width, item.height, item.filesize) == (540, 960, 2748647)
    assert item.duration == 27.0
    # a progressive H.264/AAC MP4: Telegram may fetch it by URL
    assert item.direct_url == info["url"]
    assert item.direct_ext == "mp4"
    assert item.http_headers["Referer"] == "https://www.tiktok.com/"
    assert media.raw.get("_type") is None


def test_tiktok_slideshow_items(tmp_path, monkeypatch):
    info = tiktok.build_info(load("tiktok_slideshow_16.json"), "7240568259186019630")
    # default MAX_ITEMS_PER_LINK: the first 10 photos
    media = build(info, tmp_path).media
    assert [it.kind for it in media.items] == ["image"] * 10
    assert media.entry_count == 17
    # the delivery honours _smr_max_items: every photo and the music
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", info["_smr_max_items"])
    media = build(info, tmp_path).media
    assert [it.kind for it in media.items] == ["image"] * 16 + ["audio"]
    assert media.is_playlist
    assert media.items[-1].format_id == "audio"
    assert media.items[-1].acodec == "mp3"
    assert media.items[0].format_id == downloader.IMAGE_FORMAT_ID
    assert all(it.direct_url is None for it in media.items)
    # every item has its own JSON for the download
    assert (tmp_path / "info-17.json").exists()


@pytest.mark.parametrize(
    ("name", "code", "kind", "kinds"),
    [
        ("instagram_page_photo.html", "DgQWHpclwoG", "p", ["image"]),
        ("instagram_page_reel.html", "DgXP8n6oG3b", "reel", ["video"]),
        ("instagram_page_carousel.html", "BQ0eAlwhDrw", "p", ["video"] * 3),
    ],
)
def test_instagram_page_items(tmp_path, name, code, kind, kinds):
    info = instagram.parse_page(page(name), code, kind)
    extraction = build(info, tmp_path, f"https://www.instagram.com/{kind}/{code}/")
    assert extraction.media.extractor_key == "Instagram"
    assert [it.kind for it in extraction.media.items] == kinds
    assert not extraction.problems


@pytest.mark.parametrize(
    ("name", "code", "kinds"),
    [
        ("instagram_embed_photo.html", "DgQWHpclwoG", ["image"]),
        ("instagram_embed_reel.html", "DgXP8n6oG3b", ["video"]),
        ("instagram_embed_carousel.html", "BQ0eAlwhDrw", ["video"] * 3),
    ],
)
def test_instagram_embed_items(tmp_path, name, code, kinds):
    info = instagram.parse_embed(page(name), code)
    extraction = build(info, tmp_path, f"https://www.instagram.com/p/{code}/")
    assert [it.kind for it in extraction.media.items] == kinds


def test_reel_is_a_direct_url_candidate(tmp_path):
    info = instagram.parse_page(page("instagram_page_reel.html"), "DgXP8n6oG3b", "reel")
    [item] = build(info, tmp_path).media.items
    assert item.direct_url == info["url"]


# ---------------------------------------------------------------------------
# Real yt-dlp, --load-info-json, loopback server
# ---------------------------------------------------------------------------
class _Recorder(http.server.SimpleHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str | None]]] = []

    def do_GET(self):
        type(self).seen.append((self.path, self.headers.get("Referer")))
        return super().do_GET()

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def media_server(tmp_path):
    root = tmp_path / "www"
    root.mkdir()
    handler = functools.partial(_Recorder, directory=str(root))
    _Recorder.seen = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield root, f"http://127.0.0.1:{server.server_address[1]}", _Recorder.seen
    finally:
        server.shutdown()
        server.server_close()


def _point_to(info: dict, base: str, names: dict[str, str]) -> None:
    """Replace the CDN URLs of ``info`` with files of the local server.

    ``names`` maps a format id, or the 1-based entry number, to a file.
    """

    def fix(entry: dict, name: str) -> None:
        for fmt in entry.get("formats") or []:
            fmt["url"] = f"{base}/{names.get(fmt['format_id'], name)}"
        entry["url"] = f"{base}/{names.get(entry['format_id'], name)}"
        entry["thumbnail"] = None

    if info.get("_type") == "playlist":
        for number, entry in enumerate(info["entries"], start=1):
            fix(entry, names[str(number)])
    else:
        fix(info, names["1"])


def test_ytdlp_downloads_a_fallback_video(media_server, tmp_path):
    root, base, seen = media_server
    payload = b"\0\0\0\x18ftypmp42" + os.urandom(30_000)
    for name in ("lowest.mp4", "lower.mp4", "normal.mp4"):
        (root / name).write_bytes(payload if name == "normal.mp4" else b"wrong")
    info = tiktok.build_info(load("tiktok_video.json"), "6742501081818877190")
    _point_to(
        info,
        base,
        {
            "1": "normal.mp4",
            "lowest_540_0": "lowest.mp4",
            "lower_540_0": "lower.mp4",
            "normal_540_0": "normal.mp4",
        },
    )
    for fmt in info["formats"]:
        fmt["filesize"] = (root / fmt["url"].rsplit("/", 1)[1]).stat().st_size
    info["filesize"] = len(payload)
    workdir = tmp_path / "work"
    workdir.mkdir()
    media = build(info, workdir).media
    [downloaded] = asyncio.run(downloader.download(media, str(workdir)))
    assert downloaded.path == str(workdir / "item-01.mp4")
    assert Path(downloaded.path).read_bytes() == payload
    # only the chosen format was fetched, with the Referer of the dict
    assert seen == [("/normal.mp4", "https://www.tiktok.com/")]


def test_ytdlp_downloads_a_fallback_slideshow(media_server, tmp_path, monkeypatch):
    root, base, seen = media_server
    (root / "one.jpg").write_bytes(b"\xff\xd8\xff\xe0" + os.urandom(2000))
    (root / "two.jpg").write_bytes(b"\xff\xd8\xff\xe0" + os.urandom(3000))
    (root / "music.mp3").write_bytes(b"ID3" + os.urandom(4000))
    info = tiktok.build_info(load("tiktok_slideshow_2.json"), "7553302113757990166")
    _point_to(info, base, {"1": "one.jpg", "2": "two.jpg", "3": "music.mp3"})
    monkeypatch.setattr(config, "MAX_ITEMS_PER_LINK", info["_smr_max_items"])
    workdir = tmp_path / "work"
    workdir.mkdir()
    media = build(info, workdir).media
    assert [it.kind for it in media.items] == ["image", "image", "audio"]
    files = asyncio.run(downloader.download(media, str(workdir)))
    assert [os.path.basename(f.path) for f in files] == [
        "item-01.jpg",
        "item-02.jpg",
        "item-03.mp3",
    ]
    assert Path(files[1].path).read_bytes() == (root / "two.jpg").read_bytes()
    assert sorted(path for path, _ in seen) == ["/music.mp3", "/one.jpg", "/two.jpg"]
    assert {referer for _, referer in seen} == {"https://www.tiktok.com/"}
