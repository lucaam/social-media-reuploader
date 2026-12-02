"""``instagram_page`` / ``instagram_embed`` parsers on the fixtures (no network).

The fixtures are reduced, anonymised copies of the pages of three public test
posts (a photo, a reel, a carousel of three videos): see
``tests/test_fallback_tiktok.py``.
"""

from __future__ import annotations

import json
import random
import re
from pathlib import Path

import pytest

from src import config, downloader
from src.fallback import _net, instagram
from tests.test_fallback_tiktok import _mutations

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "fallback"
PHOTO, REEL, CAROUSEL = "DgQWHpclwoG", "DgXP8n6oG3b", "BQ0eAlwhDrw"


def page(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@pytest.fixture(autouse=True)
def plain(monkeypatch):
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", None)


def urls_of(info: dict) -> list[str]:
    entries = info.get("entries") or [info]
    return [e["url"] for e in entries] + [
        f["url"] for e in entries for f in e.get("formats") or []
    ]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.instagram.com/p/DgQWHpclwoG/", (PHOTO, "p")),
        ("https://www.instagram.com/p/DgQWHpclwoG/?img_index=1", (PHOTO, "p")),
        ("https://instagram.com/reel/DgXP8n6oG3b", (REEL, "reel")),
        ("https://www.instagram.com/reels/DgXP8n6oG3b/", (REEL, "reel")),
        ("https://www.instagram.com/tv/BQ0eAlwhDrw/", (CAROUSEL, "tv")),
        ("https://www.instagram.com/some.user/p/BQ0eAlwhDrw/", (CAROUSEL, "p")),
        ("https://m.instagram.com/p/BQ0eAlwhDrw/", (CAROUSEL, "p")),
        ("http://instagr.am/p/BQ0eAlwhDrw/", (CAROUSEL, "p")),
        ("https://www.instagram.com/some.user/", None),
        ("https://www.instagram.com/stories/user/123/", None),
        ("https://www.instagram.com.evil.test/p/BQ0eAlwhDrw/", None),
        ("ftp://www.instagram.com/p/BQ0eAlwhDrw/", None),
        (None, None),
    ],
)
def test_post_of(url, expected):
    assert instagram.post_of(url) == expected


# ---------------------------------------------------------------------------
# Post page
# ---------------------------------------------------------------------------
def test_page_photo():
    info = instagram.parse_page(page("instagram_page_photo.html"), PHOTO, "p")
    assert info["_smr_backend"] == "instagram_page"
    assert info["extractor_key"] == "Instagram"
    assert "_type" not in info
    assert info["format_id"] == downloader.IMAGE_FORMAT_ID
    assert (info["vcodec"], info["acodec"], info["ext"]) == ("none", "none", "jpg")
    # the candidate without a size in its URL is the original (1080x1350)
    assert (info["width"], info["height"]) == (1080, 1350)
    assert "stp=dst-jpg_e35_tt6" in info["url"]
    assert info["uploader"] == "example_user"
    assert info["title"] == "Post by example_user"
    assert info["description"] == "Didascalia di prova 📷"
    assert info["webpage_url"] == f"https://www.instagram.com/p/{PHOTO}/"
    assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))
    json.dumps(info)


def test_page_reel():
    info = instagram.parse_page(page("instagram_page_reel.html"), REEL, "reel")
    assert info["_smr_backend"] == "instagram_page"
    assert info["format_id"] == "v101"  # the first (best) video version
    assert info["ext"] == "mp4"
    assert info["vcodec"] is None and info["acodec"] is None  # unknown, has audio
    assert info["title"] == "Video by example_user"
    assert info["webpage_url"] == f"https://www.instagram.com/reel/{REEL}/"
    assert _net.media_url_allowed("instagram", info["thumbnail"])
    assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


def test_page_carousel_of_three_videos():
    info = instagram.parse_page(page("instagram_page_carousel.html"), CAROUSEL, "p")
    assert info["_type"] == "playlist"
    assert info["_smr_backend"] == "instagram_page"
    assert "_smr_max_items" not in info
    entries = info["entries"]
    assert [e["id"] for e in entries] == [
        "1455917388444111830",
        "1455917472833528275",
        "1455917492202657669",
    ]
    for entry in entries:
        assert entry["format_id"] == "v101"
        assert entry["acodec"] == "none"  # has_audio is false
        assert entry["extractor_key"] == "Instagram"
    assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


def test_page_of_another_post_is_not_used():
    with pytest.raises(_net.Failure) as caught:
        instagram.parse_page(page("instagram_page_photo.html"), "Zzzzzzzzzzz", "p")
    assert caught.value.code == "no_data"


def test_gated_page_is_a_failure():
    text = page("instagram_page_photo.html")
    gated = re.sub(
        r'"if_not_gated_logged_out": \{.*\}, "gating_ruling"',
        '"if_not_gated_logged_out": null, "gating_ruling"',
        text,
        flags=re.DOTALL,
    )
    assert gated != text
    with pytest.raises(_net.Failure) as caught:
        instagram.parse_page(gated, PHOTO, "p")
    assert caught.value.code == "gated"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "<html><body>Accedi</body></html>",
        '<script type="application/json">{"xig_polaris_media": 5}</script>',
        '<script type="application/json">[[[[[[[[[[[[[[["xig_polaris_media"</script>',
        '<script type="application/json">' + "[" * 100000 + "</script>",
        "<script type='application/json'>{\"xig_polaris_media\": {}}</script><<<>>",
    ],
)
def test_page_without_usable_data_is_a_failure(text):
    with pytest.raises(_net.Failure):
        instagram.parse_page(text, PHOTO, "p")


def test_page_media_outside_the_allowlist_is_refused():
    text = page("instagram_page_reel.html")
    evil = re.sub(
        r"https://scontent-[a-z0-9-]+\.cdninstagram\.com", "https://evil.test", text
    )
    with pytest.raises(_net.Failure) as caught:
        instagram.parse_page(evil, REEL, "reel")
    assert caught.value.code == "no_media"


# ---------------------------------------------------------------------------
# Embed page
# ---------------------------------------------------------------------------
def test_embed_photo_from_the_srcset():
    info = instagram.parse_embed(page("instagram_embed_photo.html"), PHOTO)
    assert info["_smr_backend"] == "instagram_embed"
    assert info["format_id"] == downloader.IMAGE_FORMAT_ID
    assert info["width"] == 1080  # the largest srcset entry
    assert info["uploader"] == "example_user"
    assert info["id"] == "4039826148313991686"
    assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


def test_embed_reel():
    info = instagram.parse_embed(page("instagram_embed_reel.html"), REEL)
    assert info["_smr_backend"] == "instagram_embed"
    assert info["format_id"] == "video"
    assert (info["width"], info["height"]) == (640, 1136)
    assert info["duration"] == 40.8
    assert info["description"] == "Didascalia di prova 🎬"
    assert info["webpage_url"] == f"https://www.instagram.com/reel/{REEL}/"
    assert _net.media_url_allowed("instagram", info["url"])


def test_embed_carousel():
    info = instagram.parse_embed(page("instagram_embed_carousel.html"), CAROUSEL)
    assert info["_type"] == "playlist"
    assert [e["format_id"] for e in info["entries"]] == ["video"] * 3
    assert [(e["width"], e["height"]) for e in info["entries"]] == [(720, 720)] * 3
    assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


def test_embed_cover_of_a_video_is_never_a_photo():
    # contextJSON missing on a video's embed page: the srcset is its cover
    text = page("instagram_embed_reel.html")
    nulled = re.sub(r'"contextJSON":"(?:[^"\\]|\\.)*"', '"contextJSON":null', text)
    assert nulled != text
    with pytest.raises(_net.Failure):
        instagram.parse_embed(nulled, REEL)
    # ... even when the box claims to be a photo of the requested code but
    # its link points to the reel
    claimed = nulled.replace(
        'data-media-type="GraphVideo"', 'data-media-type="GraphImage"'
    )
    with pytest.raises(_net.Failure):
        instagram.parse_embed(claimed, REEL)


def test_embed_of_another_post_is_not_used():
    with pytest.raises(_net.Failure):
        instagram.parse_embed(page("instagram_embed_photo.html"), "Zzzzzzzzzzz")
    with pytest.raises(_net.Failure):
        instagram.parse_embed(page("instagram_embed_reel.html"), "Zzzzzzzzzzz")


def test_embed_srcset_outside_the_allowlist_is_skipped():
    text = page("instagram_embed_photo.html")
    first = re.search(r'srcset="(https://[^ ]+) 1080w', text).group(1)
    evil = text.replace(first, "https://evil.test/x.jpg", 1)
    info = instagram.parse_embed(evil, PHOTO)
    assert info["url"] != "https://evil.test/x.jpg"
    assert _net.media_url_allowed("instagram", info["url"])
    everything = re.sub(
        r"https://scontent-[a-z0-9-]+\.cdninstagram\.com", "https://evil.test", text
    )
    with pytest.raises(_net.Failure):
        instagram.parse_embed(everything, PHOTO)


@pytest.mark.parametrize(
    "text",
    [
        "",
        '"contextJSON":"not json"',
        '"contextJSON":"\\"a string\\""',
        '"contextJSON":"{\\"gql_data\\": 3}"',
        '"contextJSON":"{\\"gql_data\\": {\\"shortcode_media\\": []}}"',
        '"contextJSON":null',
    ],
)
def test_embed_without_usable_data_is_a_failure(text):
    with pytest.raises(_net.Failure):
        instagram.parse_embed(text, PHOTO)


def _context(text: str) -> dict:
    literal = re.search(r'"contextJSON":("(?:[^"\\]|\\.)*")', text).group(1)
    return json.loads(json.loads(literal))


def _with_context(text: str, context: dict) -> str:
    literal = json.dumps(json.dumps(context))
    return re.sub(
        r'"contextJSON":"(?:[^"\\]|\\.)*"',
        lambda _m: '"contextJSON":' + literal,
        text,
    )


@pytest.mark.parametrize(
    ("name", "code"),
    [("instagram_embed_carousel.html", CAROUSEL), ("instagram_embed_reel.html", REEL)],
)
def test_mutated_embeds_never_crash(name, code):
    text = page(name)
    rng = random.Random(99)
    for mutated in _mutations(rng, _context(text)):
        try:
            info = instagram.parse_embed(_with_context(text, mutated), code)
        except _net.Failure:
            continue
        json.dumps(info)
        assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


def _polaris_blocks(text: str) -> list[str]:
    return re.findall(
        r'<script type="application/json"[^>]*>(.*?)</script>', text, re.DOTALL
    )


@pytest.mark.parametrize(
    ("name", "code", "kind"),
    [
        ("instagram_page_carousel.html", CAROUSEL, "p"),
        ("instagram_page_photo.html", PHOTO, "p"),
    ],
)
def test_mutated_pages_never_crash(name, code, kind):
    text = page(name)
    block = _polaris_blocks(text)[-1]
    rng = random.Random(7)
    for mutated in _mutations(rng, json.loads(block)):
        candidate = text.replace(block, json.dumps(mutated))
        try:
            info = instagram.parse_page(candidate, code, kind)
        except _net.Failure:
            continue
        json.dumps(info)
        assert all(_net.media_url_allowed("instagram", u) for u in urls_of(info))


@pytest.mark.parametrize(
    "url",
    [
        "https://scontent-mxp2-1.cdninstagram.com/v/t51/x.jpg",
        "https://instagram.fmxp6-1.fna.fbcdn.net/v/t51/x.jpg",
    ],
)
def test_instagram_cdn_hosts_are_allowed(url):
    assert _net.media_url_allowed("instagram", url)
    assert not _net.media_url_allowed("tiktok", url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.instagram.com/p/x/",
        "https://cdninstagram.com.evil.test/x.jpg",
        "https://evilfbcdn.net/x.jpg",
        "http://scontent-mxp2-1.cdninstagram.com/x.jpg",
    ],
)
def test_instagram_non_cdn_hosts_are_refused(url):
    assert not _net.media_url_allowed("instagram", url)
