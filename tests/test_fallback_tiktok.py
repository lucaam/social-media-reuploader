"""``tiktok_player`` parser on the fixtures (no network).

The fixtures in ``tests/fixtures/fallback/`` are answers of TikTok's player
API and Instagram's pages captured in December 2026 for public test posts,
reduced and anonymised: users, captions, music and the signed media URLs
are replaced (each URL keeps its CDN host and the shape of its path, the
signatures are gone), the structure is the real one.
"""

from __future__ import annotations

import copy
import json
import random
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from src import config, downloader
from src.fallback import _net, tiktok

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fallback"
VIDEO_ID = "6742501081818877190"
MIXED_ID = "7449708266168274208"
SLIDESHOW_ID = "7240568259186019630"
SLIDESHOW2_ID = "7553302113757990166"
MIB = 1024 * 1024


def load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def host(url: str) -> str:
    return urlsplit(url).hostname or ""


@pytest.fixture(autouse=True)
def limits(monkeypatch):
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 50 * MIB)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", 500 * MIB)
    monkeypatch.setattr(config, "TRANSCODE_MAX_SIDE", 1280)
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", None)


# ---------------------------------------------------------------------------
# URLs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://www.tiktok.com/@a.b_c/video/6742501081818877190",
            (VIDEO_ID, "video"),
        ),
        (
            "https://www.tiktok.com/@a/video/6742501081818877190?lang=it",
            (VIDEO_ID, "video"),
        ),
        ("https://www.tiktok.com/@/photo/7240568259186019630", (SLIDESHOW_ID, "photo")),
        ("https://tiktok.com/@x/photo/7240568259186019630/", (SLIDESHOW_ID, "photo")),
        ("https://www.tiktok.com/embed/v2/6742501081818877190", (VIDEO_ID, "video")),
        ("https://www.tiktok.com/player/v1/6742501081818877190", (VIDEO_ID, "video")),
        ("https://m.tiktok.com/v/6742501081818877190.html", (VIDEO_ID, "video")),
        ("https://www.tiktok.com/share/video/6742501081818877190", (VIDEO_ID, "video")),
        ("https://vm.tiktok.com/ZMabc/", None),
        ("https://www.tiktok.com/@a", None),
        ("https://evil.test/@a/video/6742501081818877190", None),
        ("https://www.tiktok.com.evil.test/@a/video/6742501081818877190", None),
        ("https://www.tiktok.com/@a/video/12", None),
        (None, None),
    ],
)
def test_item_of(url, expected):
    assert tiktok.item_of(url) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://vm.tiktok.com/ZMabc123/", True),
        ("https://vt.tiktok.com/ZSabc123", True),
        ("https://www.tiktok.com/t/ZTabc123/", True),
        ("https://vm.tiktok.com/", False),
        ("https://vm.tiktok.com/a/b/c", False),
        ("https://www.tiktok.com/@a/video/6742501081818877190", False),
        ("https://vm.tiktok.com.evil.test/ZMabc/", False),
        (42, False),
    ],
)
def test_is_short_link(url, expected):
    assert tiktok.is_short_link(url) is expected


# ---------------------------------------------------------------------------
# Videos
# ---------------------------------------------------------------------------
def test_video_with_h264_and_h265_profiles_uses_h264():
    info = tiktok.build_info(load("tiktok_video_h264_h265.json"), MIXED_ID)
    assert info["extractor_key"] == "TikTok"
    assert info["_smr_backend"] == "tiktok_player"
    assert "_type" not in info
    # only the H.264 profiles are offered (worst to best), never H.265
    assert [f["format_id"] for f in info["formats"]] == ["lower_540_0", "normal_540_0"]
    assert {f["vcodec"] for f in info["formats"]} == {"h264"}
    # the largest H.264 profile within the budget is the chosen one
    assert info["format_id"] == "normal_540_0"
    assert (info["width"], info["height"], info["filesize"]) == (576, 1024, 769535)
    assert (info["vcodec"], info["acodec"], info["ext"]) == ("h264", "aac", "mp4")
    # the v19-webapp-prime URL (plain GET, Telegram can fetch it) is the one used
    assert host(info["url"]) == "v19-webapp-prime.tiktok.com"
    assert info["http_headers"]["Referer"] == "https://www.tiktok.com/"
    assert info["duration"] == 11.0
    assert info["uploader"] == "example_creator"
    assert (
        info["webpage_url"]
        == f"https://www.tiktok.com/@example_creator/video/{MIXED_ID}"
    )
    assert info["title"] == "Descrizione di prova 2 #fyp"
    assert _net.media_url_allowed("tiktok", info["thumbnail"])
    json.dumps(info)  # written as info.json by the downloader


def test_video_choice_honours_the_telegram_budget(monkeypatch):
    # 769535 bytes do not fit, 475784 do: no conversion is needed for the
    # smaller profile
    monkeypatch.setattr(
        config, "TELEGRAM_MAX_FILE_SIZE", 475784 + downloader.CONTAINER_HEADROOM_BYTES
    )
    info = tiktok.build_info(load("tiktok_video_h264_h265.json"), MIXED_ID)
    assert info["format_id"] == "lower_540_0"
    assert info["filesize"] == 475784


def test_video_choice_honours_the_download_limit(monkeypatch):
    budget = 1449097 + downloader.CONTAINER_HEADROOM_BYTES
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 100)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", budget)
    info = tiktok.build_info(load("tiktok_video.json"), VIDEO_ID)
    assert [f["format_id"] for f in info["formats"]] == [
        "lowest_540_0",
        "lower_540_0",
        "normal_540_0",
    ]
    assert info["format_id"] == "lower_540_0"


def test_video_too_large_for_every_budget_gets_the_smallest(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 1000)
    monkeypatch.setattr(config, "MAX_DOWNLOAD_BYTES", 1000)
    info = tiktok.build_info(load("tiktok_video.json"), VIDEO_ID)
    assert info["format_id"] == "lowest_540_0"
    # ... which the downloader refuses as too large, like a yt-dlp result
    extraction = downloader._build_media_info(
        "https://www.tiktok.com/@a/video/1", info, str(tmp_path / "info.json")
    )
    assert not extraction.media.items
    assert isinstance(extraction.problems[1], downloader.TooLarge)


def test_choose_format_prefers_the_max_side():
    formats = [
        {"format_id": "big", "width": 1080, "height": 1920, "filesize": 10},
        {"format_id": "small", "width": 576, "height": 1024, "filesize": 5},
    ]
    assert tiktok.choose_format(formats, budgets=(100,), max_side=1280)[
        "format_id"
    ] == ("small")
    assert tiktok.choose_format(formats, budgets=(100,), max_side=1920)[
        "format_id"
    ] == ("big")
    assert tiktok.choose_format([], budgets=(100,), max_side=1280) is None


# ---------------------------------------------------------------------------
# Slideshows
# ---------------------------------------------------------------------------
def test_slideshow_of_16_photos_and_the_music():
    info = tiktok.build_info(load("tiktok_slideshow_16.json"), SLIDESHOW_ID)
    assert info["_type"] == "playlist"
    assert info["_smr_backend"] == "tiktok_player"
    assert info["extractor_key"] == "TikTok"
    entries = info["entries"]
    assert len(entries) == 17
    assert info["_smr_max_items"] == 17 == info["playlist_count"]
    photos, audio = entries[:16], entries[16]
    for number, photo in enumerate(photos, start=1):
        assert photo["id"] == f"{SLIDESHOW_ID}_{number}"
        assert photo["format_id"] == downloader.IMAGE_FORMAT_ID
        assert (photo["vcodec"], photo["acodec"], photo["ext"]) == (
            "none",
            "none",
            "jpg",
        )
        assert photo["formats"][0]["url"] == photo["url"]
        assert photo["width"] and photo["height"]
        assert _net.media_url_allowed("tiktok", photo["url"])
        assert urlsplit(photo["url"]).path.endswith(".jpeg")
    assert (photos[0]["width"], photos[0]["height"]) == (750, 1000)
    assert audio["id"] == f"{SLIDESHOW_ID}_audio"
    assert (audio["format_id"], audio["ext"]) == (tiktok.AUDIO_FORMAT_ID, "mp3")
    assert (audio["vcodec"], audio["acodec"]) == ("none", "mp3")
    assert host(audio["url"]) == "v45.tiktokcdn-eu.com"
    assert audio["title"] == "suono originale"
    assert info["webpage_url"].endswith(f"/photo/{SLIDESHOW_ID}")
    json.dumps(info)


def test_slideshow_of_two_photos():
    info = tiktok.build_info(load("tiktok_slideshow_2.json"), SLIDESHOW2_ID)
    kinds = [e["format_id"] for e in info["entries"]]
    assert kinds == ["image", "image", "audio"]
    assert info["_smr_max_items"] == 3
    # an empty description: a neutral title
    assert info["title"] == f"TikTok {SLIDESHOW2_ID}"


def test_slideshow_without_music_has_only_photos():
    data = load("tiktok_slideshow_2.json")
    data["items"][0]["video_info"] = {}
    info = tiktok.build_info(data, SLIDESHOW2_ID)
    assert [e["format_id"] for e in info["entries"]] == ["image", "image"]
    assert info["_smr_max_items"] == 2


def test_nil_core_data_is_content_unavailable():
    with pytest.raises(downloader.ContentUnavailable) as caught:
        tiktok.build_info(load("tiktok_nil_core_data.json"), "7000000000000000001")
    assert "nil_core_data" in caught.value.detail


def test_other_result_codes_are_failures():
    data = load("tiktok_nil_core_data.json")
    data["results"][0]["code"] = "embed_banned"
    with pytest.raises(_net.Failure) as caught:
        tiktok.build_info(data, "7000000000000000001")
    assert caught.value.code == "api_embed_banned"


def test_an_item_for_another_id_is_not_used():
    with pytest.raises(_net.Failure):
        tiktok.build_info(load("tiktok_video.json"), "6742501081818877191")


# ---------------------------------------------------------------------------
# Allowlist and defensive parsing
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://evil.test/video.mp4",
        "http://v19-webapp-prime.tiktok.com/video/x",
        "https://v19-webapp-prime.tiktok.com.evil.test/video/x",
        "https://www.tiktok.com/aweme/v1/play/?video_id=x",
        "https://user:pw@v19-webapp-prime.tiktok.com/video/x",
        "https://v19-webapp-prime.tiktok.com:8443/video/x",
        "https://tiktokcdn-eu.com.evil.test/x",
        # lookalike registrable domains (SEC-3): only -eu and -us are TikTok's
        "https://evil.tiktokcdn-attacker.com/x",
        "https://a.tiktokcdn-xyzabc.com/x",
        "https://p16-sign.tiktokcdn-uk.com/x",
        "https://p16-sign.tiktokcdn--eu.com/x",
        "https://p16-sign.eviltiktokcdn.com/x",
        "https://127.0.0.1/x",
        "javascript:alert(1)",
        "https://v19-webapp-prime.tiktok.com/video/x\nHost: evil",
    ],
)
def test_media_urls_outside_the_allowlist_are_refused(url):
    assert not _net.media_url_allowed("tiktok", url)
    data = load("tiktok_video.json")
    for profile in data["items"][0]["video_info"]["profiles"]:
        profile["play_addr"]["url_list"] = [url]
    with pytest.raises(_net.Failure) as caught:
        tiktok.build_info(data, VIDEO_ID)
    assert caught.value.code == "no_h264"


@pytest.mark.parametrize(
    "url",
    [
        "https://v16-webapp-prime.tiktok.com/video/x",
        "https://v19-webapp-prime.tiktok.com/video/x",
        "https://p16-common-sign.tiktokcdn-eu.com/x.jpeg",
        "https://p19-common-sign.tiktokcdn-us.com/x.jpeg",
        "https://v45.tiktokcdn-eu.com/x/",
        "https://v16-ies-music.tiktokcdn-us.com/x",
        "https://v19.tiktokcdn-us.com/x",
        "https://v16-webapp.tiktokcdn-eu.com/x",
        "https://p16-sign.tiktokcdn.com/x",
    ],
)
def test_cdn_hosts_of_the_fixtures_are_allowed(url):
    assert _net.media_url_allowed("tiktok", url)
    assert not _net.media_url_allowed("instagram", url)


def test_disallowed_urls_are_skipped_not_fatal():
    data = load("tiktok_slideshow_2.json")
    images = data["items"][0]["image_post_info"]["images"]
    images[0]["display_image"]["url_list"] = ["https://evil.test/a.jpeg"]
    info = tiktok.build_info(data, SLIDESHOW2_ID)
    assert [e["id"] for e in info["entries"]] == [
        f"{SLIDESHOW2_ID}_2",
        f"{SLIDESHOW2_ID}_audio",
    ]
    for image in images:
        image["display_image"]["url_list"] = ["https://evil.test/a.jpeg"]
    with pytest.raises(_net.Failure):
        tiktok.build_info(data, SLIDESHOW2_ID)


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        "text",
        {"status_code": 10201, "items": []},
        {"status_code": 0, "items": "x"},
        {"status_code": 0, "items": [{"id_str": VIDEO_ID, "video_info": "x"}]},
        {
            "status_code": 0,
            "items": [{"id_str": VIDEO_ID, "video_info": {"profiles": 3}}],
        },
        {
            "status_code": 0,
            "items": [
                {
                    "id_str": VIDEO_ID,
                    "video_info": {
                        "profiles": [
                            {"codec_type": "h264", "play_addr": {"url_list": [1]}}
                        ]
                    },
                }
            ],
        },
        {
            "status_code": 0,
            "items": [{"id_str": VIDEO_ID, "image_post_info": {"images": [1]}}],
        },
    ],
)
def test_malformed_answers_are_failures(data):
    with pytest.raises(_net.Failure):
        tiktok.build_info(data, VIDEO_ID)


def _mutations(rng: random.Random, node, depth=0):
    """Yield copies of ``node`` with one value replaced by junk."""
    junk = [None, 0, -1, 1.5, float("nan"), True, "", "x", [], {}, [None], {"a": 1}]
    paths = []

    def walk(value, path):
        paths.append(path)
        if isinstance(value, dict):
            for key, child in value.items():
                walk(child, (*path, key))
        elif isinstance(value, list):
            for index, child in enumerate(value[:3]):
                walk(child, (*path, index))

    walk(node, ())
    for path in rng.sample(paths, min(len(paths), 300)):
        mutated = copy.deepcopy(node)
        if not path:
            continue
        target = mutated
        for key in path[:-1]:
            target = target[key]
        target[path[-1]] = rng.choice(junk)
        yield mutated


@pytest.mark.parametrize(
    ("name", "item_id"),
    [
        ("tiktok_video_h264_h265.json", MIXED_ID),
        ("tiktok_slideshow_16.json", SLIDESHOW_ID),
        ("tiktok_nil_core_data.json", "7000000000000000001"),
    ],
)
def test_mutated_answers_never_crash(name, item_id):
    rng = random.Random(1234)
    for mutated in _mutations(rng, load(name)):
        try:
            info = tiktok.build_info(mutated, item_id)
        except (_net.Failure, downloader.ContentUnavailable):
            continue
        json.dumps(info)
        urls = [info.get("url")] + [e.get("url") for e in info.get("entries", [])]
        assert all(_net.media_url_allowed("tiktok", u) for u in urls if u is not None)
