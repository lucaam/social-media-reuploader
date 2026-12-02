"""Tests for src.providers.

Matching uses the *installed* yt-dlp (lazy extractors, no network). Only URLs
that yt-dlp 2026.11.23 really claims are asserted as supported. Share-link
resolution is tested with a fake HTTP session.
"""

import asyncio
import threading
from urllib.parse import quote

import aiohttp
import pytest
from aiogram.enums import MessageEntityType
from aiogram.types import MessageEntity

from src import config, http_client, providers
from src.providers import LinkCheck, ProviderMatch, Rejection

YT_ID = "dQw4w9WgXcQ"
YT = f"https://youtu.be/{YT_ID}"
UTF16_EMOJI = "\U0001f3ac"  # clapper board: 2 UTF-16 code units
FIRE = "\U0001f525"


@pytest.fixture(scope="module", autouse=True)
def _warm_registry():
    providers.warm_up()


@pytest.fixture(autouse=True)
def _default_settings(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", (), raising=False)
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", (), raising=False)
    monkeypatch.setattr(config, "ALLOW_COLLECTION_LINKS", False, raising=False)
    monkeypatch.setattr(config, "YTDLP_PROXY", None, raising=False)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True, raising=False)
    providers._reset_for_tests()
    yield
    providers._reset_for_tests()


def url_entity(text, url_text, **extra):
    """aiogram url entity for ``url_text`` inside ``text`` (UTF-16 offsets)."""
    start = text.index(url_text)
    offset = len(text[:start].encode("utf-16-le")) // 2
    length = len(url_text.encode("utf-16-le")) // 2
    return MessageEntity(type="url", offset=offset, length=length, **extra)


# ---------------------------------------------------------------------------
# clean_url
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (YT, YT),
        (f"  {YT}  ", YT),
        (f"{YT}.", YT),
        (f"{YT},", YT),
        (f"{YT}!?", YT),
        (f"{YT};:", YT),
        (f"{YT}\u2026", YT),
        (f"{YT}\u3002", YT),
        (f"({YT})", YT),
        (f"{YT})", YT),
        (f"[{YT}]", YT),
        (f'"{YT}"', YT),
        (f"'{YT}'", YT),
        (f"\u00ab{YT}\u00bb", YT),
        (f"\u201c{YT}\u201d", YT),
        ("<https://vimeo.com/123456789>", "https://vimeo.com/123456789"),
        (f"({YT}).", YT),
        (
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        ),
        (
            "(https://en.wikipedia.org/wiki/Python_(programming_language))",
            "https://en.wikipedia.org/wiki/Python_(programming_language)",
        ),
        (f"youtu.be/{YT_ID}", YT),
        (
            "www.instagram.com/reel/C9abcDEF123/",
            "https://www.instagram.com/reel/C9abcDEF123/",
        ),
        (f"//youtu.be/{YT_ID}", YT),
        (f"HTTPS://YOUTU.BE/{YT_ID}", YT),
        (
            f"https://www.YouTube.com:443/watch?v={YT_ID}",
            f"https://www.youtube.com/watch?v={YT_ID}",
        ),
        ("http://example.com:80/a", "http://example.com/a"),
        ("https://example.com:8443/a", "https://example.com:8443/a"),
        (f"https://you\u200btu.be/{YT_ID}", YT),
        (f"{YT}?si=abc#t=1", f"{YT}?si=abc#t=1"),
        ("https://example.com.", "https://example.com"),
        ("https://\u4f8b\u3048.jp/a", "https://\u4f8b\u3048.jp/a"),
    ],
)
def test_clean_url(raw, expected):
    assert providers.clean_url(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        42,
        "mailto:someone@example.com",
        "tg://resolve?domain=somebot",
        "ftp://example.com/file",
        "javascript:alert(1)",
        "http:example.com",
        "https://",
        "https://exa mple.com/",
        "https://ex%61mple.com/",
        "https://-bad-.com/",
        "https:\\\\example.com\\a",
        "https://example.com:99999/",
        "https://exa_mple..com/",
        ".,;",
    ],
)
def test_clean_url_rejects_non_web_urls(raw):
    assert providers.clean_url(raw) is None


# ---------------------------------------------------------------------------
# extract_urls
# ---------------------------------------------------------------------------
def test_extract_urls_empty():
    assert providers.extract_urls(None) == []
    assert providers.extract_urls("") == []
    assert providers.extract_urls("nessun link qui") == []


def test_extract_urls_keeps_text_order():
    text = (
        f"prima https://vimeo.com/123456789 poi {YT} e infine https://x.com/u/status/1"
    )
    assert providers.extract_urls(text) == [
        "https://vimeo.com/123456789",
        YT,
        "https://x.com/u/status/1",
    ]


@pytest.mark.parametrize(
    "text",
    [
        f"guarda ({YT})",
        f"guarda {YT}.",
        f"guarda {YT}, bello",
        f"guarda {YT}!",
        f"guarda {YT}?",
        f'guarda "{YT}"',
        f"guarda \u00ab{YT}\u00bb",
        f"[video]({YT})",
        f"<{YT}>",
        f"guarda:{YT}",
    ],
)
def test_extract_urls_strips_wrapping_punctuation(text):
    assert providers.extract_urls(text) == [YT]


def test_extract_urls_keeps_balanced_parentheses():
    url = "https://en.wikipedia.org/wiki/Python_(programming_language)"
    assert providers.extract_urls(f"vedi ({url}).") == [url]


def test_extract_urls_dedupes_by_normalized_url():
    text = (
        f"{YT} e https://www.youtube.com/watch?v={YT_ID}&si=abc "
        f"e http://youtu.be/{YT_ID}?feature=share e di nuovo {YT}"
    )
    assert providers.extract_urls(text) == [YT]


def test_extract_urls_keeps_different_links():
    text = f"{YT} https://youtu.be/AAAAAAAAAAA {YT}"
    assert providers.extract_urls(text) == [YT, "https://youtu.be/AAAAAAAAAAA"]


def test_extract_urls_keeps_each_media_of_one_post():
    post = "https://x.com/u/status/1234567890123456789"
    text = f"{post}/video/1 {post}/video/2 {post}/photo/1"
    assert providers.extract_urls(text) == [f"{post}/video/1", f"{post}/video/2"]
    first, second = (
        "https://www.dailymotion.com/video/kTb8bOcK1gC8Kv3oPCH",
        "https://www.dailymotion.com/video/kAbcdefGhij",
    )
    assert providers.extract_urls(f"{first} {second}") == [first, second]


def test_extract_urls_utf16_offsets():
    """The example of the spec: an emoji before the link, entity at offset 3."""
    text = f"{UTF16_EMOJI} https://youtu.be/x"
    entity = MessageEntity(type="url", offset=3, length=18)
    assert entity.extract_from(text) == "https://youtu.be/x"
    assert providers.extract_urls(text, [entity]) == ["https://youtu.be/x"]


def test_extract_urls_utf16_offsets_several_emoji():
    second = "https://vimeo.com/123456789"
    text = f"{FIRE}{FIRE} {YT} {UTF16_EMOJI} ok {second}"
    entities = [url_entity(text, YT), url_entity(text, second)]
    # 2 emoji = 4 UTF-16 units (+1 space); the 2nd URL follows 28+1+2+4 more units.
    assert [e.offset for e in entities] == [5, 40]
    assert providers.extract_urls(text, entities) == [YT, second]


def test_extract_urls_accepts_dict_entities():
    text = f"{UTF16_EMOJI} {YT}"
    entities = [{"type": "url", "offset": 3, "length": len(YT)}]
    assert providers.extract_urls(text, entities) == [YT]


def test_extract_urls_accepts_enum_entity_types():
    text = f"vedi {YT}"
    entity = MessageEntity(type=MessageEntityType.URL, offset=5, length=len(YT))
    assert providers.extract_urls(text, [entity]) == [YT]


def test_extract_urls_scheme_less_entity():
    text = f"vedi youtu.be/{YT_ID} e www.instagram.com/reel/C9abcDEF123"
    entities = [
        url_entity(text, f"youtu.be/{YT_ID}"),
        url_entity(text, "www.instagram.com/reel/C9abcDEF123"),
    ]
    assert providers.extract_urls(text, entities) == [
        YT,
        "https://www.instagram.com/reel/C9abcDEF123",
    ]


def test_extract_urls_text_link_entities_in_text_order():
    text = "guarda qui e anche https://vimeo.com/123456789"
    entities = [
        url_entity(text, "https://vimeo.com/123456789"),
        MessageEntity(type="text_link", offset=7, length=3, url=YT),
    ]
    assert providers.extract_urls(text, entities) == [YT, "https://vimeo.com/123456789"]


def test_extract_urls_text_link_target_wins_over_visible_url():
    visible = "https://youtu.be/AAAAAAAAAAA"
    target = "https://youtu.be/BBBBBBBBBBB"
    entity = MessageEntity(type="text_link", offset=0, length=len(visible), url=target)
    assert providers.extract_urls(visible, [entity]) == [target]


def test_extract_urls_regex_fallback_for_uncovered_urls():
    second = "https://vimeo.com/123456789"
    text = f"a {YT} b {second}"
    assert providers.extract_urls(text, [url_entity(text, YT)]) == [YT, second]


def test_extract_urls_entity_and_regex_do_not_duplicate():
    text = f"guarda {YT}."
    assert providers.extract_urls(text, [url_entity(text, YT)]) == [YT]


def test_extract_urls_ignores_malformed_entities():
    text = f"vedi {YT}"
    entities = [
        {"type": "url"},
        {"type": "url", "offset": "x", "length": 3},
        {"type": "url", "offset": 500, "length": 10},
        {"type": "url", "offset": -1, "length": 10},
        {"type": "url", "offset": 0, "length": 0},
        {"type": "bold", "offset": 0, "length": 4},
        {"type": "text_link", "offset": 0, "length": 4},
        {"type": "text_link", "offset": 0, "length": 4, "url": "tg://user?id=1"},
        object(),
    ]
    assert providers.extract_urls(text, entities) == [YT]


def test_extract_urls_entity_splitting_a_surrogate_pair_is_ignored():
    text = f"{UTF16_EMOJI}{YT}"
    entities = [{"type": "url", "offset": 1, "length": len(YT) + 1}]
    assert providers.extract_urls(text, entities) == [YT]


def test_extract_urls_returns_telegram_and_unsupported_links():
    text = "https://t.me/somechannel/1 https://example.com/page"
    assert providers.extract_urls(text) == [
        "https://t.me/somechannel/1",
        "https://example.com/page",
    ]


def test_extract_urls_www_without_scheme_and_emails():
    text = "sito www.example.com/path, mail foo@www.example.com"
    assert providers.extract_urls(text) == ["https://www.example.com/path"]


def test_extract_urls_case_insensitive_scheme():
    assert providers.extract_urls(f"HTTPS://YOUTU.BE/{YT_ID}") == [YT]


def test_text_without_urls():
    text = f"Guarda {YT} che bello!"
    assert providers.text_without_urls(text) == "Guarda che bello!"
    text = f"{UTF16_EMOJI} titolo youtu.be/{YT_ID} fine"
    entity = url_entity(text, f"youtu.be/{YT_ID}")
    assert providers.text_without_urls(text, [entity]) == f"{UTF16_EMOJI} titolo fine"
    linked = MessageEntity(type="text_link", offset=0, length=10, url=YT)
    assert providers.text_without_urls("guarda qui", [linked]) == "guarda qui"
    assert providers.text_without_urls(None) == ""
    multiline = f"Titolo\n\n  {YT}  \nseconda   riga {YT}?"
    assert providers.text_without_urls(multiline) == "Titolo\nseconda riga"


# ---------------------------------------------------------------------------
# normalize_url
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("variants", "expected"),
    [
        (
            [
                YT,
                f"{YT}?si=xyz&t=10",
                f"https://www.youtube.com/watch?v={YT_ID}",
                f"https://m.youtube.com/watch?v={YT_ID}&feature=share",
                f"https://music.youtube.com/watch?v={YT_ID}",
                f"https://youtube.com/shorts/{YT_ID}?si=abc",
                f"https://www.youtube.com/live/{YT_ID}",
                f"https://www.youtube-nocookie.com/embed/{YT_ID}",
                f"https://www.youtube.com/watch?v={YT_ID}&list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG&index=2",
                f"http://youtube.com/watch?v={YT_ID}#t=5",
                f"youtu.be/{YT_ID}",
            ],
            f"https://youtube.com/watch?v={YT_ID}",
        ),
        (
            [
                "https://www.instagram.com/reel/C9abcDEF123/?igsh=MWQ1ZGUxMzBkMA==",
                "https://www.instagram.com/reels/C9abcDEF123/",
                "https://instagram.com/p/C9abcDEF123",
                "https://www.instagram.com/tv/C9abcDEF123/",
                "https://www.instagram.com/someuser/p/C9abcDEF123/",
                "https://instagr.am/p/C9abcDEF123/",
                "https://www.instagram.com/p/C9abcDEF123/?utm_source=ig_web_copy_link",
            ],
            "https://instagram.com/p/C9abcDEF123",
        ),
        (
            [
                "https://twitter.com/someuser/status/1234567890123456789?s=20&t=abc",
                "https://x.com/i/status/1234567890123456789",
                "https://mobile.twitter.com/someuser/status/1234567890123456789",
                "https://fxtwitter.com/someuser/status/1234567890123456789",
                "https://twitter.com/i/web/status/1234567890123456789",
                "https://twitter.com/statuses/1234567890123456789",
            ],
            "https://x.com/i/status/1234567890123456789",
        ),
        (
            [
                "https://x.com/someuser/status/1234567890123456789/video/2",
                "https://twitter.com/someuser/status/1234567890123456789/photo/2",
                "https://x.com/i/web/status/1234567890123456789/video/2?s=20",
            ],
            "https://x.com/i/status/1234567890123456789/video/2",
        ),
        (
            [
                "https://www.reddit.com/r/videos/comments/1abcde/some_title/",
                "https://old.reddit.com/r/videos/comments/1abcde/some_title/",
                "https://new.reddit.com/r/videos/comments/1abcde/",
                "https://www.reddit.com/comments/1abcde",
                "https://redd.it/1abcde",
                "https://www.reddit.com/gallery/1abcde",
                "https://www.reddit.com/r/videos/comments/1abcde/t/?share_id=x&utm_name=y",
            ],
            "https://reddit.com/comments/1abcde",
        ),
        (
            [
                "https://www.facebook.com/watch?v=1234567890123456",
                "https://m.facebook.com/watch/?v=1234567890123456&mibextid=abc",
                "https://web.facebook.com/watch/?v=1234567890123456",
                "https://www.facebook.com/video.php?v=1234567890123456",
                "https://www.facebook.com/somepage/videos/1234567890123456/",
            ],
            "https://facebook.com/watch?v=1234567890123456",
        ),
        (
            [
                "https://www.facebook.com/reel/1234567890123456?mibextid=rS40",
                "https://web.facebook.com/reel/1234567890123456/",
            ],
            "https://facebook.com/reel/1234567890123456",
        ),
        (
            [
                "https://vimeo.com/123456789",
                "https://player.vimeo.com/video/123456789",
                "https://vimeo.com/123456789?share=copy",
            ],
            "https://vimeo.com/123456789",
        ),
        (
            [
                "https://dai.ly/x8abcde",
                "https://www.dailymotion.com/video/x8abcde",
            ],
            "https://dailymotion.com/video/x8abcde",
        ),
        (
            [
                "https://www.tiktok.com/@user/video/7234567890123456789?is_from_webapp=1&sender_device=pc",
                "https://m.tiktok.com/@user/video/7234567890123456789/",
                "https://www.tiktok.com/@user/video/7234567890123456789?_r=1&_t=8abc",
                "https://www.tiktok.com/@other.name/video/7234567890123456789",
                "https://m.tiktok.com/v/7234567890123456789.html?u_code=x&_d=y",
                "https://www.tiktok.com/embed/v2/7234567890123456789",
                "https://www.tiktok.com/embed/7234567890123456789",
                "https://www.vxtiktok.com/@user/video/7234567890123456789",
            ],
            "https://tiktok.com/video/7234567890123456789",
        ),
        (
            [
                "https://www.example.com/a/b/?b=2&a=1&utm_source=x&fbclid=y#frag",
                "http://example.com/a/b?a=1&b=2",
                "HTTPS://WWW.EXAMPLE.COM/a/b?a=1&b=2",
            ],
            "https://example.com/a/b?a=1&b=2",
        ),
    ],
)
def test_normalize_url_equivalent_forms(variants, expected):
    for variant in variants:
        assert providers.normalize_url(variant) == expected, variant


def test_normalize_url_distinguishes_different_media():
    assert providers.normalize_url(YT) != providers.normalize_url(
        "https://youtu.be/AAAAAAAAAAA"
    )
    # Media of one X post: yt-dlp --no-playlist downloads only the selected
    # one, the bare post URL downloads all of them.
    post = "https://x.com/someuser/status/1234567890123456789"
    keys = {
        providers.normalize_url(url)
        for url in (post, f"{post}/video/1", f"{post}/video/2", f"{post}/video/3")
    }
    assert len(keys) == 4
    # Dailymotion ids are case-sensitive (private "k..." ids are mixed case).
    assert providers.normalize_url(
        "https://www.dailymotion.com/video/kTb8bOcK1gC8Kv3oPCH"
    ) == ("https://dailymotion.com/video/kTb8bOcK1gC8Kv3oPCH")
    assert providers.normalize_url(
        "https://www.dailymotion.com/video/kAbcdefGhij"
    ) != providers.normalize_url("https://www.dailymotion.com/video/kTb8bOcK1gC8")
    assert providers.normalize_url("https://dai.ly/kTb8bOcK1gC8Kv3oPCH") == (
        "https://dailymotion.com/video/kTb8bOcK1gC8Kv3oPCH"
    )
    assert providers.normalize_url("https://example.com/a?id=1") != (
        providers.normalize_url("https://example.com/a?id=2")
    )
    # Path case identifies media (YouTube ids, Instagram shortcodes).
    assert (
        providers.normalize_url("https://example.com/Abc") == "https://example.com/Abc"
    )


def test_normalize_url_host_prefixes():
    assert providers.normalize_url("https://m.me/someone") == "https://m.me/someone"
    assert (
        providers.normalize_url("https://www.m.example.org/") == "https://example.org"
    )
    assert providers.normalize_url("https://vm.tiktok.com/ZMabc/") == (
        "https://vm.tiktok.com/ZMabc"
    )


def test_normalize_url_keeps_youtube_playlist_identity():
    url = (
        "https://www.youtube.com/playlist?list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG&si=a"
    )
    assert providers.normalize_url(url) == (
        "https://youtube.com/playlist?list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG"
    )


def test_normalize_url_invalid_input_is_returned_stripped():
    assert providers.normalize_url("  not a url ") == "not a url"
    assert providers.normalize_url("mailto:a@b.it") == "mailto:a@b.it"
    assert providers.normalize_url(None) == ""


# ---------------------------------------------------------------------------
# is_telegram_link
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "url",
    [
        "https://t.me/somechannel/123",
        "t.me/somechannel",
        "http://telegram.me/somechannel/1",
        "https://telegram.dog/somebot",
        "https://someone.t.me/",
        "  https://T.ME/somechannel ",
        "tg://resolve?domain=somebot",
        "https://t.me/joinchat/AbCdEf",
    ],
)
def test_is_telegram_link(url):
    assert providers.is_telegram_link(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "https://telegra.ph/Some-Article-01-01",
        "https://nott.me/x",
        "https://t.me.evil.com/x",
        YT,
        "",
        None,
    ],
)
def test_is_not_telegram_link(url):
    assert providers.is_telegram_link(url) is False


# ---------------------------------------------------------------------------
# match_provider with the installed yt-dlp
# ---------------------------------------------------------------------------
SUPPORTED = [
    # YouTube (desktop, mobile, music, live, shorts, share, embeds)
    (f"https://www.youtube.com/watch?v={YT_ID}", "Youtube", "YouTube"),
    (f"https://m.youtube.com/watch?v={YT_ID}", "Youtube", "YouTube"),
    (f"https://music.youtube.com/watch?v={YT_ID}", "Youtube", "YouTube Music"),
    (f"https://youtube.com/live/{YT_ID}", "Youtube", "YouTube"),
    (f"https://www.youtube.com/live/{YT_ID}?si=abc", "Youtube", "YouTube"),
    (f"https://youtube.com/shorts/{YT_ID}?si=abc", "Youtube", "YouTube"),
    (f"https://m.youtube.com/shorts/{YT_ID}", "Youtube", "YouTube"),
    (YT, "Youtube", "YouTube"),
    (f"{YT}?si=xyz&t=10", "Youtube", "YouTube"),
    (f"https://www.youtube.com/watch?feature=share&v={YT_ID}", "Youtube", "YouTube"),
    (f"https://www.youtube.com/watch?app=desktop&v={YT_ID}", "Youtube", "YouTube"),
    (f"https://www.youtube-nocookie.com/embed/{YT_ID}", "Youtube", "YouTube"),
    (f"https://www.youtube.com/embed/{YT_ID}", "Youtube", "YouTube"),
    (
        f"https://www.youtube.com/watch?v={YT_ID}&list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG",
        "Youtube",
        "YouTube",
    ),
    (
        f"https://music.youtube.com/watch?v={YT_ID}&list=RDAMVM{YT_ID}",
        "Youtube",
        "YouTube Music",
    ),
    (
        "https://youtube.com/clip/UgkxU2HSeGL_NvmDJ-nQJrlLwllwMDBdGZFs",
        "YoutubeClip",
        "YouTube",
    ),
    (
        f"https://www.youtube.com/attribution_link?u=/watch%3Fv%3D{YT_ID}",
        "Youtube",
        "YouTube",
    ),
    # TikTok
    ("https://vm.tiktok.com/ZMabcdef/", "TikTokVM", "TikTok"),
    ("https://vt.tiktok.com/ZSabcdef/", "TikTokVM", "TikTok"),
    ("https://www.tiktok.com/t/ZTabcdef/", "TikTokVM", "TikTok"),
    ("https://www.tiktok.com/@user/video/7234567890123456789", "TikTok", "TikTok"),
    # Instagram
    ("https://www.instagram.com/reel/C9abcDEF123/", "Instagram", "Instagram"),
    ("https://www.instagram.com/reels/C9abcDEF123/", "Instagram", "Instagram"),
    ("https://www.instagram.com/p/C9abcDEF123/", "Instagram", "Instagram"),
    ("https://www.instagram.com/tv/C9abcDEF123/", "Instagram", "Instagram"),
    ("https://www.instagram.com/someuser/p/C9abcDEF123/", "Instagram", "Instagram"),
    ("https://instagr.am/p/C9abcDEF123/", "Instagram", "Instagram"),
    # Facebook
    ("https://www.facebook.com/reel/1234567890123456", "FacebookReel", "Facebook"),
    ("https://web.facebook.com/reel/1234567890123456", "FacebookReel", "Facebook"),
    ("https://www.facebook.com/watch?v=1234567890123456", "Facebook", "Facebook"),
    ("https://www.facebook.com/watch/?v=1234567890123456", "Facebook", "Facebook"),
    ("https://m.facebook.com/watch/?v=1234567890123456", "Facebook", "Facebook"),
    (
        "https://www.facebook.com/someuser/videos/1234567890123456/",
        "Facebook",
        "Facebook",
    ),
    # X / Twitter
    ("https://x.com/someuser/status/1234567890123456789", "Twitter", "X (Twitter)"),
    (
        "https://twitter.com/someuser/status/1234567890123456789",
        "Twitter",
        "X (Twitter)",
    ),
    (
        "https://mobile.twitter.com/someuser/status/1234567890123456789",
        "Twitter",
        "X (Twitter)",
    ),
    ("https://x.com/i/status/1234567890123456789", "Twitter", "X (Twitter)"),
    (
        "https://fxtwitter.com/someuser/status/1234567890123456789",
        "Twitter",
        "X (Twitter)",
    ),
    # Reddit
    (
        "https://www.reddit.com/r/videos/comments/1abcde/some_title/",
        "Reddit",
        "Reddit",
    ),
    ("https://old.reddit.com/r/videos/comments/1abcde/some_title/", "Reddit", "Reddit"),
    ("https://redd.it/1abcde", "Reddit", "Reddit"),
    ("https://www.reddit.com/gallery/1abcde", "Reddit", "Reddit"),
    # Twitch
    ("https://clips.twitch.tv/FunnyClipSlug-AbCdEf123", "TwitchClips", "Twitch"),
    (
        "https://www.twitch.tv/someuser/clip/FunnyClipSlug-AbCdEf123",
        "TwitchClips",
        "Twitch",
    ),
    ("https://www.twitch.tv/videos/1234567890", "TwitchVod", "Twitch"),
    ("https://m.twitch.tv/videos/1234567890", "TwitchVod", "Twitch"),
    # Others
    (
        "https://bsky.app/profile/someone.bsky.social/post/3kabc123def45",
        "Bluesky",
        "Bluesky",
    ),
    ("https://www.pinterest.com/pin/123456789012345678/", "Pinterest", "Pinterest"),
    ("https://it.pinterest.com/pin/123456789012345678/", "Pinterest", "Pinterest"),
    ("https://soundcloud.com/someartist/some-track", "Soundcloud", "SoundCloud"),
    ("https://m.soundcloud.com/someartist/some-track", "Soundcloud", "SoundCloud"),
    ("https://streamable.com/abc123", "Streamable", "Streamable"),
    ("https://www.dailymotion.com/video/x8abcde", "Dailymotion", "Dailymotion"),
    ("https://dai.ly/x8abcde", "Dailymotion", "Dailymotion"),
    ("https://vimeo.com/123456789", "Vimeo", "Vimeo"),
    ("https://vimeo.com/123456789/abcdef1234", "Vimeo", "Vimeo"),
    ("https://player.vimeo.com/video/123456789", "Vimeo", "Vimeo"),
    ("https://imgur.com/AbCdEf1", "Imgur", "Imgur"),
    ("https://imgur.com/a/AbCdEf1", "ImgurAlbum", "Imgur"),
    ("https://9gag.com/gag/aAbCdEf", "NineGag", "9GAG"),
    ("https://www.bilibili.com/video/BV1xx411c7mD", "BiliBili", "Bilibili"),
    ("https://m.bilibili.com/video/BV1xx411c7mD", "BiliBili", "Bilibili"),
    (
        "https://kick.com/someuser/videos/0a1b2c3d-1234-5678-9abc-def012345678",
        "KickVOD",
        "Kick",
    ),
    (
        "https://kick.com/someuser/clips/clip_01ABCDEFGHJKMNPQRSTVWXYZ01",
        "KickClip",
        "Kick",
    ),
    ("https://rumble.com/v4abcde-some-title.html", "Rumble", "Rumble"),
    ("https://vk.com/video-12345678_456239017", "VK", "VK"),
    ("https://vkvideo.ru/video-12345678_456239017", "VK", "VK"),
    ("https://vk.com/wall-12345678_1234", "VKWallPost", "VK"),
    ("https://someblog.tumblr.com/post/123456789012/some-slug", "Tumblr", "Tumblr"),
    (
        "https://www.snapchat.com/spotlight/W7_EDlXWTBiXAEEniNoMPwAAYYWtidGhudGZpAX1TKn0JAX1TKnXJAAAAAA",
        "SnapchatSpotlight",
        "Snapchat",
    ),
    (
        "https://www.linkedin.com/posts/someone_some-title-activity-7123456789012345678-AbCd",
        "LinkedIn",
        "LinkedIn",
    ),
    ("https://www.loom.com/share/0123456789abcdef0123456789abcdef", "Loom", "Loom"),
    ("https://www.ted.com/talks/some_speaker_some_talk", "TedTalk", "TED"),
    ("https://www.mixcloud.com/someuser/some-mix/", "Mixcloud", "Mixcloud"),
    ("https://someartist.bandcamp.com/track/some-track", "Bandcamp", "Bandcamp"),
    (
        "https://www.raiplay.it/video/2024/01/some-title-0123abcd-4567-89ef-0123-456789abcdef.html",
        "RaiPlay",
        "RaiPlay",
    ),
    (
        "https://mediasetinfinity.mediaset.it/video/someshow/some-title_F311234567890102",
        "Mediaset",
        "Mediaset Infinity",
    ),
    ("https://odysee.com/@someone:a/some-video:b", "LBRY", "Odysee"),
    ("https://archive.org/details/some_item", "ArchiveOrg", "Internet Archive"),
    (
        "https://truthsocial.com/@someone/posts/112345678901234567",
        "Truth",
        "Truth Social",
    ),
]


@pytest.mark.parametrize(("url", "key", "name"), SUPPORTED)
def test_match_provider_supported(url, key, name):
    match = providers.match_provider(url)
    assert match is not None, url
    assert (match.key, match.name) == (key, name)
    assert match.normalized_url == providers.normalize_url(url)
    assert providers.match_provider(match.url) == match  # the canonical URL is stable


def test_match_provider_cleans_the_url_for_yt_dlp():
    match = providers.match_provider(
        f"https://www.youtube.com/watch?v={YT_ID}&list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG&index=2&si=x"
    )
    assert match == ProviderMatch(
        key="Youtube",
        name="YouTube",
        url=f"https://www.youtube.com/watch?v={YT_ID}",
        normalized_url=f"https://youtube.com/watch?v={YT_ID}",
        site="youtube",
    )
    match = providers.match_provider(f"{YT}?si=xyz&t=10")
    assert match.url == f"{YT}?t=10"
    match = providers.match_provider(
        "https://www.tiktok.com/@user/video/7234567890123456789?is_from_webapp=1&sender_device=pc"
    )
    assert match.url == "https://www.tiktok.com/@user/video/7234567890123456789"
    match = providers.match_provider(
        "(https://www.instagram.com/reel/C9abcDEF123/?igsh=MW)."
    )
    assert match.url == "https://www.instagram.com/reel/C9abcDEF123/"
    match = providers.match_provider(
        "https://l.facebook.com/l.php?u=https%3A%2F%2Fwww.youtube.com%2Fwatch%3Fv%3D"
        f"{YT_ID}&h=AT0abc"
    )
    assert match.url == f"https://www.youtube.com/watch?v={YT_ID}"


REFUSED = [
    # No extractor in the installed yt-dlp (Threads has none; generic pages).
    ("https://www.threads.net/@someuser/post/C9abcDEF123", Rejection.UNSUPPORTED),
    ("https://www.threads.com/@someuser/post/C9abcDEF123", Rejection.UNSUPPORTED),
    ("https://example.com/video/12345", Rejection.UNSUPPORTED),
    ("https://github.com/yt-dlp/yt-dlp", Rejection.UNSUPPORTED),
    ("https://www.corriere.it/cronache/notizia-abc123.shtml", Rejection.UNSUPPORTED),
    ("https://www.facebook.com/groups/12345/", Rejection.UNSUPPORTED),
    ("https://x.com/someuser", Rejection.UNSUPPORTED),
    # Known DRM sites are answered by an error-only extractor.
    ("https://open.spotify.com/episode/0AbCdEfGhIjKlMnOpQrStU", Rejection.UNSUPPORTED),
    # Open redirectors with nothing to unwrap are never matched themselves.
    ("https://consent.youtube.com/m?gl=NL&hl=en", Rejection.UNSUPPORTED),
    ("https://href.li/", Rejection.UNSUPPORTED),
    ("https://www.facebook.com/flx/warn/?h=AT0abc", Rejection.UNSUPPORTED),
    # Collections (profiles, channels, playlists, albums, feeds).
    ("https://www.youtube.com/@MrBeast", Rejection.COLLECTION),
    ("https://www.youtube.com/channel/UC_x5XG1OV2P6uZZ5FSM9Ttw", Rejection.COLLECTION),
    (
        "https://www.youtube.com/playlist?list=PLx0sYbCqOb8TBPRdmBHs5Iftvv9TPboYG",
        Rejection.COLLECTION,
    ),
    ("https://www.youtube.com/", Rejection.COLLECTION),
    ("https://www.tiktok.com/@user", Rejection.COLLECTION),
    ("https://soundcloud.com/someartist/sets/some-album", Rejection.COLLECTION),
    ("https://soundcloud.com/someartist", Rejection.COLLECTION),
    ("https://vimeo.com/someuser", Rejection.COLLECTION),
    ("https://www.dailymotion.com/someuser", Rejection.COLLECTION),
    (
        "https://www.instagram.com/stories/someuser/3412345678901234567/",
        Rejection.COLLECTION,
    ),
    ("https://www.pinterest.com/someuser/some-board/", Rejection.COLLECTION),
    ("https://someartist.bandcamp.com/album/some-album", Rejection.COLLECTION),
    ("https://www.twitch.tv/someuser/videos", Rejection.COLLECTION),
    # A collection even though yt-dlp marks the extractor as broken: retrying
    # later would not help.
    ("https://www.instagram.com/someuser/", Rejection.COLLECTION),
    # yt-dlp marks the extractor as broken.
    (
        "https://www.cbssports.com/college-football/video/cover-3-stanford-spring-gleaning/",
        Rejection.BROKEN,
    ),
    # Truncated id: yt-dlp would only print an error.
    ("https://www.youtube.com/watch?v=abc", Rejection.INVALID),
    # Telegram's own links.
    ("https://t.me/somechannel/123", Rejection.TELEGRAM),
    # Not public web URLs.
    (f"https://192.168.1.10/watch?v={YT_ID}", Rejection.INVALID),
    (f"https://[::1]/watch?v={YT_ID}", Rejection.INVALID),
    ("http://127.0.0.1/", Rejection.INVALID),
    ("https://127.1/x", Rejection.INVALID),
    (f"https://localhost/watch?v={YT_ID}", Rejection.INVALID),
    (f"https://foo.localhost/watch?v={YT_ID}", Rejection.INVALID),
    ("https://intranet/watch", Rejection.INVALID),
    ("https://nas.local/video.mp4", Rejection.INVALID),
    (f"https://user:pass@www.youtube.com/watch?v={YT_ID}", Rejection.INVALID),
    (f"https://www.youtube.com@evil.com/watch?v={YT_ID}", Rejection.INVALID),
    (f"https://www.youtube.com:8443/watch?v={YT_ID}", Rejection.INVALID),
    ("ftp://example.com/video.mp4", Rejection.INVALID),
    ("not a url", Rejection.INVALID),
]


@pytest.mark.parametrize(("url", "reason"), REFUSED)
def test_check_link_refusals(url, reason):
    result = providers.check_link(url)
    assert result.match is None
    assert result.reason is reason, result
    assert providers.match_provider(url) is None


def test_check_link_reports_the_claiming_extractor():
    assert providers.check_link("https://www.youtube.com/@MrBeast").extractor_key == (
        "YoutubeTab"
    )
    assert providers.check_link(
        "https://open.spotify.com/episode/0AbCdEfGhIjKlMnOpQrStU"
    ).extractor_key == ("KnownDRM")
    result = providers.check_link(YT)
    assert result.ok
    assert result.extractor_key == "Youtube"
    assert result.reason is None


@pytest.mark.parametrize(
    "template",
    [
        "https://href.li/?{url}",
        "https://consent.youtube.com/m?continue={quoted}&gl=NL&m=0&pc=yt&hl=en",
        "https://www.facebook.com/flx/warn/?h=AT0abc&u={quoted}&s=1",
        "https://m.facebook.com/flx/warn?u={quoted}",
    ],
)
def test_open_redirectors_are_checked_like_their_target(monkeypatch, template):
    """yt-dlp would hand the target to any extractor, skipping every check."""

    def wrap(url):
        return template.format(url=url, quoted=quote(url, safe=""))

    channel = "https://www.youtube.com/@MrBeast"
    check = providers.check_link(wrap(channel))
    assert (check.reason, check.url) == (Rejection.COLLECTION, channel)

    vimeo = "https://vimeo.com/123456789"
    match = providers.match_provider(wrap(vimeo))
    assert (match.key, match.url) == ("Vimeo", vimeo)
    assert match.normalized_url == providers.normalize_url(vimeo)  # dedupe

    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok",))
    video = "https://www.tiktok.com/@user/video/7234567890123456789"
    assert providers.check_link(wrap(video)).reason is Rejection.BLOCKED


def test_open_redirector_extractors_are_never_used():
    registry = providers._registry()
    for key in (
        "FacebookRedirectURL",
        "HrefLiRedirect",
        "TwitterShortener",
        "YoutubeConsentRedirect",
    ):
        assert key not in registry.by_key


SHORT_LINKS = [
    "https://fb.watch/abcDEF123/",
    "https://fb.me/abcdef",
    "https://www.facebook.com/share/r/1AbCdEfGh/",
    "https://www.facebook.com/share/v/1AbCdEfGh/",
    "https://m.facebook.com/share/p/1AbCdEfGh/",
    "https://www.instagram.com/share/reel/BAabcdef12/",
    "https://www.instagram.com/share/BAabcdef12",
    "https://v.redd.it/abc123xyz",
    "https://www.reddit.com/r/videos/s/AbCdEf1234",
    "https://www.reddit.com/video/abc123xyz",
    "https://pin.it/AbCdEf123",
    "https://on.soundcloud.com/AbCdEf123",
    "https://b23.tv/AbCdEf1",
    "https://t.snapchat.com/AbCdEf12",
    "https://lnkd.in/AbCdEf12",
    "https://t.co/AbCdEf1234",
    "https://snapchat.com/t/AbCdEfGh",
    "https://www.snapchat.com/t/AbCdEfGh",
    "https://v.douyin.com/AbCdEfG/",
    "https://xhslink.com/a/AbCdEfGhIj",
    # General-purpose shorteners
    "https://bit.ly/3AbCdEf",
    "https://tinyurl.com/abcdefgh",
    "https://is.gd/AbCdEf",
    "https://t.ly/AbCd",
    "https://cutt.ly/AbCdEf",
    "https://ow.ly/AbCd50",
    "https://buff.ly/AbCdEf",
    "https://rebrand.ly/abcdef",
    "https://shorturl.at/AbCdE",
]


@pytest.mark.parametrize("url", SHORT_LINKS)
def test_share_links_are_unsupported_offline_but_resolvable(url):
    assert providers.is_short_link(url)
    result = providers.check_link(url)
    assert result.reason is Rejection.UNSUPPORTED
    assert result.resolvable is True


@pytest.mark.parametrize(
    "url",
    [
        "https://fb.watch/",
        "https://www.facebook.com/watch?v=1234567890123456",
        "https://www.reddit.com/r/videos/",
        YT,
        "https://example.com/share/x",
        "https://bit.ly/",
        "https://www.snapchat.com/discover/x",
        "not a url",
    ],
)
def test_not_short_links(url):
    assert providers.is_short_link(url) is False
    assert providers.check_link(url).resolvable is False


def test_link_check_dataclasses_are_frozen():
    match = providers.match_provider(YT)
    with pytest.raises(AttributeError):
        match.url = "x"
    check = LinkCheck(url="", match=None, reason=Rejection.INVALID)
    assert not check.ok
    assert str(Rejection.COLLECTION) == "collection"


# ---------------------------------------------------------------------------
# ALLOWED_PROVIDERS / BLOCKED_PROVIDERS / ALLOW_COLLECTION_LINKS
# ---------------------------------------------------------------------------
def test_allowed_providers_by_family(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube", "tiktok"))
    assert providers.match_provider(YT).key == "Youtube"
    assert providers.match_provider("https://vm.tiktok.com/ZMabcdef/").key == "TikTokVM"
    assert providers.check_link("https://vimeo.com/123456789").reason is (
        Rejection.BLOCKED
    )


def test_allowed_providers_by_domain_suffix(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("vimeo.com",))
    assert providers.match_provider("https://player.vimeo.com/video/123456789")
    assert providers.match_provider(YT) is None


@pytest.mark.parametrize(
    ("rule", "urls"),
    [
        (
            "youtube.com",
            [
                YT,
                f"https://yewtu.be/watch?v={YT_ID}",  # Invidious mirror
                f"https://www.youtube-nocookie.com/embed/{YT_ID}",
                f"https://music.youtube.com/watch?v={YT_ID}",
            ],
        ),
        ("www.youtube.com", [YT, f"https://m.youtube.com/watch?v={YT_ID}"]),
        ("youtu.be", [f"https://www.youtube.com/watch?v={YT_ID}", YT]),
        ("twitter.com", ["https://x.com/someuser/status/1234567890123456789"]),
        (
            "x.com",
            [
                "https://twitter.com/someuser/status/1234567890123456789",
                "https://mobile.twitter.com/someuser/status/1234567890123456789",
            ],
        ),
        ("dailymotion.com", ["https://dai.ly/x8abcde"]),
        ("dai.ly", ["https://www.dailymotion.com/video/x8abcde"]),
    ],
)
def test_domain_rules_cover_every_domain_of_the_site(monkeypatch, rule, urls):
    vimeo = "https://vimeo.com/123456789"
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", (rule,))
    for url in urls:
        assert providers.check_link(url).reason is Rejection.BLOCKED, url
    assert providers.match_provider(vimeo) is not None

    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", (rule,))
    for url in urls:
        assert providers.match_provider(url) is not None, url
    assert providers.check_link(vimeo).reason is Rejection.BLOCKED


def test_extractor_allowed_applies_the_policy_to_the_extractor_used(monkeypatch):
    reddit = "https://www.reddit.com/r/videos/comments/abc123/title/"
    assert providers.extractor_allowed("Youtube", reddit)
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("youtube",))
    # a Reddit post whose video is a YouTube embed is refused after extraction
    assert providers.extractor_allowed("Youtube", reddit) is False
    assert providers.extractor_allowed("Reddit", reddit)
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("reddit",))
    assert providers.extractor_allowed("Reddit", reddit)
    assert providers.extractor_allowed("Youtube", reddit) is False
    assert providers.extractor_allowed("Generic", reddit) is False
    # no key or an unknown one: the link-level decision stands
    assert providers.extractor_allowed(None, reddit)
    assert providers.extractor_allowed("NotAnExtractor", reddit)


def test_subdomain_rules_only_cover_their_hosts(monkeypatch):
    monkeypatch.setattr(
        config, "BLOCKED_PROVIDERS", ("vm.tiktok.com", "music.youtube.com")
    )
    assert providers.check_link("https://vm.tiktok.com/ZMabcdef/").reason is (
        Rejection.BLOCKED
    )
    music = f"https://music.youtube.com/watch?v={YT_ID}"
    assert providers.check_link(music).reason is Rejection.BLOCKED
    assert providers.match_provider(
        "https://www.tiktok.com/@user/video/7234567890123456789"
    )
    assert providers.match_provider(YT)
    # The list shown to users agrees: TikTok and YouTube links still work.
    assert providers.supported_sites_text().startswith("YouTube, TikTok, ")


def test_supported_sites_text_agrees_with_domain_rules(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("youtu.be", "twitter.com"))
    text = providers.supported_sites_text()
    assert "YouTube" not in text and "X (Twitter)" not in text
    assert providers.check_link(YT).reason is Rejection.BLOCKED

    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube.com", "dai.ly"))
    assert providers.supported_sites_text() == "YouTube e Dailymotion"
    assert providers.match_provider(YT)
    assert providers.match_provider("https://www.dailymotion.com/video/x8abcde")


def test_allowed_providers_by_key_and_ie_name(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("TwitchClips", "vm.tiktok"))
    assert providers.match_provider("https://clips.twitch.tv/FunnyClipSlug-AbCdEf123")
    assert providers.match_provider("https://vm.tiktok.com/ZMabcdef/")
    assert providers.match_provider("https://www.twitch.tv/videos/1234567890") is None


@pytest.mark.parametrize("rule", ["twitter", "x", "TWITTER", "x.com"])
def test_blocked_providers(monkeypatch, rule):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", (rule,))
    result = providers.check_link("https://x.com/someuser/status/1234567890123456789")
    assert result.reason is Rejection.BLOCKED
    assert providers.match_provider(YT) is not None


def test_blocked_provider_key_only_blocks_that_extractor(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("TikTokVM",))
    assert providers.match_provider("https://vm.tiktok.com/ZMabcdef/") is None
    assert providers.match_provider(
        "https://www.tiktok.com/@user/video/7234567890123456789"
    )


def test_blocked_wildcard_domain_and_precedence(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("reddit",))
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("*.reddit.com",))
    url = "https://www.reddit.com/r/videos/comments/1abcde/some_title/"
    assert providers.check_link(url).reason is Rejection.BLOCKED


def test_provider_lists_accept_comma_separated_strings(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", " youtube , vimeo ")
    assert providers.match_provider(YT)
    assert providers.match_provider("https://vimeo.com/123456789")
    assert (
        providers.match_provider("https://x.com/u/status/1234567890123456789") is None
    )


def test_allow_collection_links(monkeypatch):
    monkeypatch.setattr(config, "ALLOW_COLLECTION_LINKS", True)
    match = providers.match_provider("https://www.youtube.com/@MrBeast")
    assert match is not None
    assert match.key == "YoutubeTab"
    # Broken extractors stay refused.
    assert providers.check_link("https://www.instagram.com/someuser/").reason is (
        Rejection.BROKEN
    )


# ---------------------------------------------------------------------------
# Display names and supported sites
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("key", "name"),
    [
        ("Youtube", "YouTube"),
        ("YoutubeTab", "YouTube"),
        ("TikTokVM", "TikTok"),
        ("TikTok", "TikTok"),
        ("Douyin", "Douyin"),
        ("Instagram", "Instagram"),
        ("FacebookReel", "Facebook"),
        ("Twitter", "X (Twitter)"),
        ("Reddit", "Reddit"),
        ("Vimeo", "Vimeo"),
        ("TwitchClips", "Twitch"),
        ("Dailymotion", "Dailymotion"),
        ("Bluesky", "Bluesky"),
        ("Pinterest", "Pinterest"),
        ("Soundcloud", "SoundCloud"),
        ("Bandcamp", "Bandcamp"),
        ("Streamable", "Streamable"),
        ("Imgur", "Imgur"),
        ("NineGag", "9GAG"),
        ("BiliBili", "Bilibili"),
        ("KickVOD", "Kick"),
        ("Kicker", "Kicker"),
        ("Rumble", "Rumble"),
        ("VK", "VK"),
        ("Tumblr", "Tumblr"),
        ("SnapchatSpotlight", "Snapchat"),
        ("LinkedIn", "LinkedIn"),
        ("Loom", "Loom"),
        ("TedTalk", "TED"),
        ("Mixcloud", "Mixcloud"),
        ("LBRY", "Odysee"),
        ("YoutubeWebArchive", "Internet Archive"),
        ("ACast", "Acast"),
        ("youtube", "YouTube"),
        ("NotAnExtractor", "NotAnExtractor"),
        ("", ""),
    ],
)
def test_provider_display_name(key, name):
    assert providers.provider_display_name(key) == name


def test_supported_sites_text_default():
    text = providers.supported_sites_text()
    assert text.startswith(
        "YouTube, TikTok, Instagram, Facebook, X (Twitter), Reddit, Vimeo, Twitch e "
    )
    assert text.endswith(" altri siti")
    count = int(text.split("oltre ")[1].split()[0])
    assert count >= 500
    assert count % 100 == 0


def test_supported_sites_text_honours_blocked(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok.com", "x"))
    text = providers.supported_sites_text()
    assert "TikTok" not in text
    assert "X (Twitter)" not in text
    assert text.startswith(
        "YouTube, Instagram, Facebook, Reddit, Vimeo, Twitch e oltre"
    )


def test_supported_sites_text_honours_allowed(monkeypatch):
    monkeypatch.setattr(
        config, "ALLOWED_PROVIDERS", ("youtube", "tiktok.com", "Reddit", "foo.example")
    )
    assert providers.supported_sites_text() == "YouTube, TikTok, Reddit e foo.example"
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("vimeo",))
    assert providers.supported_sites_text() == "Vimeo"
    # Families without a curated name, single extractors, duplicates, aliases.
    monkeypatch.setattr(
        config, "ALLOWED_PROVIDERS", ("acast", "Douyin", "x", "twitter", "TwitchClips")
    )
    assert providers.supported_sites_text() == "Acast, Douyin, X (Twitter) e Twitch"


def test_supported_sites_text_ignores_extractor_level_blocks(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("TikTokVM",))
    assert "TikTok" in providers.supported_sites_text()
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube", "reddit"))
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("reddit.com",))
    assert providers.supported_sites_text() == "YouTube"
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("youtube", "reddit"))
    assert providers.supported_sites_text() == "nessun sito"


# ---------------------------------------------------------------------------
# Registry, warm-up, thread safety
# ---------------------------------------------------------------------------
def test_registry_contents_and_stats():
    registry = providers._registry()
    assert "Generic" not in registry.by_key
    assert len(registry.extractors) > 1000
    assert registry.by_key["Youtube"].family == "youtube"
    assert registry.by_key["KnownDRM"].unsupported
    assert registry.by_key["YoutubeTab"].collection
    assert not registry.by_key["VKWallPost"].collection
    assert not registry.by_key["InstagramUser"].working
    info = providers.stats()
    assert info["extractors"] == len(registry.extractors)
    assert info["working_extractors"] < info["extractors"]
    assert info["sites"] > 500
    assert info["compile_seconds"] is not None
    assert {"hits", "misses", "size"} <= set(info["lookup_cache"])


def test_warm_up_is_idempotent():
    before = providers._registry()
    providers.warm_up()
    providers.warm_up()
    assert providers._registry() is before


def test_registry_is_built_once_under_concurrency(monkeypatch):
    calls = []
    real_build = providers._build_registry

    def counting_build():
        calls.append(threading.get_ident())
        return real_build()

    monkeypatch.setattr(providers, "_registry_value", None)
    monkeypatch.setattr(providers, "_build_registry", counting_build)
    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait()
        results.append(providers._registry())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(calls) == 1
    assert len(results) == 8
    assert all(result is results[0] for result in results)


def test_concurrent_matching_is_consistent():
    urls = [url for url, _key, _name in SUPPORTED[:20]]
    expected = {url: providers.match_provider(url) for url in urls}
    providers._reset_for_tests()
    errors = []

    def worker():
        for url in urls:
            if providers.match_provider(url) != expected[url]:
                errors.append(url)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


def test_lookups_are_cached():
    providers.match_provider("https://vimeo.com/123456789")
    before = providers._lookup.cache_info().hits
    providers.match_provider("https://vimeo.com/123456789")
    assert providers._lookup.cache_info().hits == before + 1


# ---------------------------------------------------------------------------
# Share-link resolution (fake HTTP session, no network)
# ---------------------------------------------------------------------------
class FakeResponse:
    def __init__(self, status, location=None):
        self.status = status
        self.headers = {"Location": location} if location else {}


class FakeRequest:
    def __init__(self, outcome):
        self._outcome = outcome

    async def __aenter__(self):
        if isinstance(self._outcome, BaseException):
            raise self._outcome
        return self._outcome

    async def __aexit__(self, *exc_info):
        return False


class ByAgent:
    """A route whose answer depends on the kind of User-Agent."""

    def __init__(self, plain, browser):
        self.plain, self.browser = plain, browser

    def pick(self, user_agent):
        return self.plain if user_agent == "curl" else self.browser


class FakeSession:
    """Answers GET requests from a {url: response-or-exception} map."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        outcome = self.routes.get(url, FakeResponse(404))
        if isinstance(outcome, ByAgent):
            outcome = outcome.pick(kwargs["headers"]["User-Agent"])
        return FakeRequest(outcome)


@pytest.fixture
def fake_session(monkeypatch):
    holder = {}

    def install(routes):
        session = FakeSession(routes)
        holder["session"] = session

        async def get_session():
            return session

        monkeypatch.setattr(http_client, "get_session", get_session)
        return session

    return install


def test_resolve_fb_watch(fake_session):
    target = "https://www.facebook.com/watch/?v=1234567890123456&ref=sharing"
    session = fake_session({"https://fb.watch/abcDEF123/": FakeResponse(302, target)})
    match = asyncio.run(providers.match_provider_async("https://fb.watch/abcDEF123/"))
    assert match is not None
    assert match.key == "Facebook"
    assert match.url == "https://www.facebook.com/watch/?v=1234567890123456"
    assert match.normalized_url == "https://facebook.com/watch?v=1234567890123456"
    url, kwargs = session.calls[0]
    assert url == "https://fb.watch/abcDEF123/"
    assert kwargs["allow_redirects"] is False
    assert isinstance(kwargs["timeout"], aiohttp.ClientTimeout)
    assert kwargs["timeout"].total == 5.0
    assert kwargs["timeout"].sock_connect == 5.0  # not dropped by the override
    # fb.watch answers browsers with HTTP 400: it starts with a plain client
    assert kwargs["headers"]["User-Agent"] == "curl"
    assert kwargs["proxy"] is None
    assert len(session.calls) == 1


def test_resolve_follows_provider_hops(fake_session):
    session = fake_session(
        {
            "https://pin.it/AbCdEf123": FakeResponse(
                301, "https://api.pinterest.com/url_shortener/AbCdEf123/redirect/"
            ),
            "https://api.pinterest.com/url_shortener/AbCdEf123/redirect/": FakeResponse(
                302,
                "https://www.pinterest.com/pin/123456789012345678/sent/?invite_code=x",
            ),
        }
    )
    check = asyncio.run(providers.check_link_async("pin.it/AbCdEf123"))
    assert check.match is not None
    assert check.match.key == "Pinterest"
    assert check.url == "https://www.pinterest.com/pin/123456789012345678/sent/"
    assert [url for url, _ in session.calls] == [
        "https://pin.it/AbCdEf123",
        "https://api.pinterest.com/url_shortener/AbCdEf123/redirect/",
    ]


def test_resolve_relative_location(fake_session):
    fake_session(
        {
            "https://www.reddit.com/r/videos/s/AbCdEf1234": FakeResponse(
                301, "/r/videos/comments/1abcde/some_title/?share_id=x"
            )
        }
    )
    match = asyncio.run(
        providers.match_provider_async("https://www.reddit.com/r/videos/s/AbCdEf1234")
    )
    assert match.key == "Reddit"
    assert match.normalized_url == "https://reddit.com/comments/1abcde"


def test_resolve_upgrades_to_https(fake_session):
    session = fake_session(
        {
            "https://v.redd.it/abc123xyz": FakeResponse(
                301, "https://www.reddit.com/r/videos/comments/1abcde/x/"
            )
        }
    )
    resolved = asyncio.run(providers.resolve_short_link("http://v.redd.it/abc123xyz"))
    assert resolved == "https://www.reddit.com/r/videos/comments/1abcde/x/"
    assert session.calls[0][0] == "https://v.redd.it/abc123xyz"


def test_resolve_stops_outside_the_provider_domains(fake_session):
    target = "https://evil.example.com/x"
    session = fake_session({"https://lnkd.in/AbCdEf12": FakeResponse(302, target)})
    # The target is returned to be checked, never fetched.
    assert asyncio.run(providers.resolve_short_link("https://lnkd.in/AbCdEf12")) == (
        target
    )
    check = asyncio.run(providers.check_link_async("https://lnkd.in/AbCdEf12"))
    assert (check.reason, check.url) == (Rejection.UNSUPPORTED, target)
    assert len(session.calls) == 1


def test_resolve_reports_why_the_target_is_refused(fake_session, monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("facebook",))
    target = "https://www.facebook.com/watch/?v=1234567890123456"
    session = fake_session({"https://fb.watch/abcDEF123/": FakeResponse(302, target)})
    check = asyncio.run(providers.check_link_async("https://fb.watch/abcDEF123/"))
    assert (check.reason, check.url) == (Rejection.BLOCKED, target)
    assert len(session.calls) == 1  # the blocked provider is not even visited


def test_resolve_share_link_to_a_collection(fake_session):
    api = "https://api.pinterest.com/url_shortener/AbCdEf123/redirect/"
    board = "https://www.pinterest.com/someuser/some-board/"
    session = fake_session(
        {
            "https://pin.it/AbCdEf123": FakeResponse(301, api),
            api: FakeResponse(302, board),
            board: FakeResponse(200),  # no further redirect: the destination
        }
    )
    check = asyncio.run(providers.check_link_async("https://pin.it/AbCdEf123"))
    assert (check.reason, check.url) == (Rejection.COLLECTION, board)
    assert len(session.calls) == 3


def test_resolve_t_co_with_a_non_browser_user_agent(fake_session, monkeypatch):
    # t.co answers browsers with an HTML page instead of a redirect.
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", "Custom/1.0", raising=False)
    session = fake_session({"https://t.co/AbCdEf1234": FakeResponse(301, YT)})
    match = asyncio.run(providers.match_provider_async("https://t.co/AbCdEf1234"))
    assert (match.key, match.url) == ("Youtube", YT)
    assert session.calls[0][1]["headers"]["User-Agent"] == "curl"


@pytest.mark.parametrize(
    ("target", "reason"),
    [
        ("https://www.youtube.com/@MrBeast", Rejection.COLLECTION),
        ("https://www.tiktok.com/@user/video/7234567890123456789", Rejection.BLOCKED),
        (
            "https://www.corriere.it/cronache/notizia-abc123.shtml",
            Rejection.UNSUPPORTED,
        ),
    ],
)
def test_t_co_targets_go_through_the_checks(fake_session, monkeypatch, target, reason):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok",))
    session = fake_session({"https://t.co/AbCdEf1234": FakeResponse(301, target)})
    check = asyncio.run(providers.check_link_async("https://t.co/AbCdEf1234"))
    assert (check.match, check.reason, check.url) == (None, reason, target)
    assert len(session.calls) == 1  # the target is never fetched


def test_resolve_accepts_supported_target_without_fetching_it(fake_session):
    session = fake_session({"https://lnkd.in/AbCdEf12": FakeResponse(302, YT)})
    assert asyncio.run(providers.resolve_short_link("https://lnkd.in/AbCdEf12")) == YT
    assert len(session.calls) == 1


def test_resolve_gives_up_after_three_redirects(fake_session):
    session = fake_session(
        {
            "https://v.redd.it/a": FakeResponse(301, "https://www.reddit.com/video/b"),
            "https://www.reddit.com/video/b": FakeResponse(
                301, "https://www.reddit.com/video/c"
            ),
            "https://www.reddit.com/video/c": FakeResponse(
                301, "https://www.reddit.com/video/d"
            ),
            "https://www.reddit.com/video/d": FakeResponse(
                301, "https://www.reddit.com/r/videos/comments/1abcde/"
            ),
        }
    )
    assert asyncio.run(providers.resolve_short_link("https://v.redd.it/a")) is None
    assert len(session.calls) == 3


@pytest.mark.parametrize(
    "outcome",
    [
        FakeResponse(200),
        FakeResponse(404),
        FakeResponse(302),  # redirect without Location
        FakeResponse(302, "javascript:alert(1)"),
        FakeResponse(302, "https://www.facebook.com]/watch/?v=1"),  # urljoin fails
        aiohttp.ClientConnectionError("boom"),
        TimeoutError(),
    ],
)
def test_resolve_failures_return_none(fake_session, outcome):
    fake_session({"https://fb.watch/abc/": outcome})
    assert asyncio.run(providers.resolve_short_link("https://fb.watch/abc/")) is None
    check = asyncio.run(providers.check_link_async("https://fb.watch/abc/"))
    # Not "unsupported": Facebook is supported, the link could not be opened.
    assert check.reason is Rejection.UNRESOLVED
    assert check.resolvable


def test_resolve_login_wall_is_unresolved(fake_session):
    login = "https://www.facebook.com/login/?next=x"
    session = fake_session(
        {"https://fb.watch/abc/": FakeResponse(302, login), login: FakeResponse(200)}
    )
    check = asyncio.run(providers.check_link_async("https://fb.watch/abc/"))
    assert check.reason is Rejection.UNRESOLVED
    # fb.watch, then the login page with both kinds of User-Agent
    assert [url for url, _ in session.calls] == ["https://fb.watch/abc/", login, login]


def test_resolve_results_are_cached(fake_session):
    session = fake_session(
        {"https://fb.watch/abc/": FakeResponse(302, "https://www.facebook.com/reel/1")}
    )

    async def twice():
        first = await providers.resolve_short_link("https://fb.watch/abc/")
        second = await providers.resolve_short_link("https://fb.watch/abc/")
        return first, second

    assert asyncio.run(twice()) == (
        "https://www.facebook.com/reel/1",
        "https://www.facebook.com/reel/1",
    )
    assert len(session.calls) == 1


def test_resolve_ignores_non_short_links(fake_session):
    session = fake_session({})
    assert asyncio.run(providers.resolve_short_link("https://example.com/x")) is None
    assert asyncio.run(providers.resolve_short_link("not a url")) is None
    assert session.calls == []


def test_check_link_async_never_hits_the_network_for_direct_links(fake_session):
    session = fake_session({})
    check = asyncio.run(providers.check_link_async(YT))
    assert check.match.key == "Youtube"
    check = asyncio.run(providers.check_link_async("https://example.com/x"))
    assert check.reason is Rejection.UNSUPPORTED
    check = asyncio.run(
        providers.check_link_async("https://fb.watch/x/", resolve=False)
    )
    assert check.reason is Rejection.UNSUPPORTED
    assert session.calls == []


@pytest.mark.parametrize(
    ("proxy", "expected"),
    [("http://proxy:3128", "http://proxy:3128"), ("socks5://proxy:1080", None)],
)
def test_resolve_uses_http_proxy_only(fake_session, monkeypatch, proxy, expected):
    monkeypatch.setattr(config, "YTDLP_PROXY", proxy, raising=False)
    session = fake_session({})
    asyncio.run(providers.resolve_short_link("https://fb.watch/abc/"))
    assert session.calls[0][1]["proxy"] == expected


def test_resolve_uses_the_environment_proxy_of_yt_dlp(fake_session, monkeypatch):
    monkeypatch.setattr(config, "YTDLP_PROXY", None, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:3128")
    session = fake_session({})
    asyncio.run(providers.resolve_short_link("https://fb.watch/abc/"))
    assert session.calls[0][1]["proxy"] == "http://proxy:3128"
    monkeypatch.setenv("HTTPS_PROXY", "socks5://proxy:1080")
    (problem,) = providers.config_problems()
    assert "HTTPS_PROXY" in problem and "without the proxy" in problem


def test_config_problems_report_a_proxy_the_resolver_cannot_use(monkeypatch):
    assert providers.config_problems() == []
    monkeypatch.setattr(config, "YTDLP_PROXY", "http://proxy:3128", raising=False)
    assert providers.config_problems() == []
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://proxy:1080", raising=False)
    (problem,) = providers.config_problems()
    assert "YTDLP_PROXY" in problem and "without the proxy" in problem


# ---------------------------------------------------------------------------
# Share links that answer only one kind of client, chains of share links
# ---------------------------------------------------------------------------
REEL = "https://www.instagram.com/reel/DgXP8n6oG3b/"
IG_SHARE = "https://www.instagram.com/share/AbC_dE-12"


def _agents(session):
    return [kwargs["headers"]["User-Agent"] for _url, kwargs in session.calls]


def test_instagram_share_link_redirects_a_plain_client(fake_session):
    # Instagram answers browsers with an HTML page (HTTP 200), plain clients
    # with a redirect that carries a tracking parameter.
    session = fake_session(
        {IG_SHARE: ByAgent(FakeResponse(302, f"{REEL}?gwpx=MWlp"), FakeResponse(200))}
    )
    match = asyncio.run(providers.match_provider_async(IG_SHARE))
    assert (match.key, match.url) == ("Instagram", REEL)
    assert match.normalized_url == "https://instagram.com/p/DgXP8n6oG3b"
    assert _agents(session) == ["curl"]


def test_browser_user_agent_is_the_fallback_of_a_plain_one(fake_session):
    session = fake_session(
        {IG_SHARE: ByAgent(FakeResponse(200), FakeResponse(302, REEL))}
    )
    assert asyncio.run(providers.match_provider_async(IG_SHARE)).url == REEL
    agents = _agents(session)
    assert len(agents) == 2 and agents[0] == "curl" and "Mozilla" in agents[1]


def test_plain_user_agent_is_the_fallback_of_a_browser_one(fake_session):
    pin = "https://pin.it/AbCdEf123"
    target = "https://www.pinterest.com/pin/123456789012345678/"
    session = fake_session({pin: ByAgent(FakeResponse(301, target), FakeResponse(200))})
    assert asyncio.run(providers.match_provider_async(pin)).url == target
    agents = _agents(session)
    assert len(agents) == 2 and "Mozilla" in agents[0] and agents[1] == "curl"


def test_configured_user_agent_comes_before_the_plain_one(fake_session, monkeypatch):
    monkeypatch.setattr(config, "YTDLP_USER_AGENT", "Custom/1.0", raising=False)
    session = fake_session({"https://pin.it/AbCdEf123": FakeResponse(403)})
    assert asyncio.run(providers.resolve_short_link("https://pin.it/AbCdEf123")) is None
    assert _agents(session) == ["Custom/1.0", "curl"]


def test_network_errors_are_not_retried_with_another_agent(fake_session):
    session = fake_session({"https://fb.watch/abc/": aiohttp.ClientConnectionError()})
    assert asyncio.run(providers.resolve_short_link("https://fb.watch/abc/")) is None
    assert len(session.calls) == 1


def test_a_page_an_extractor_claims_is_not_retried(fake_session):
    profile = "https://www.instagram.com/someuser/"
    session = fake_session(
        {IG_SHARE: FakeResponse(302, profile), profile: FakeResponse(200)}
    )
    check = asyncio.run(providers.check_link_async(IG_SHARE))
    assert (check.reason, check.url) == (Rejection.COLLECTION, profile)
    assert len(session.calls) == 2


def test_shortener_pointing_to_a_share_link(fake_session):
    fb = "https://fb.watch/abcDEF123/"
    reel = "https://www.facebook.com/reel/1234567890123456"
    session = fake_session(
        {
            "https://bit.ly/3AbCdEf": FakeResponse(301, fb),
            fb: FakeResponse(302, reel),
        }
    )
    match = asyncio.run(providers.match_provider_async("bit.ly/3AbCdEf"))
    assert (match.key, match.url) == ("FacebookReel", reel)
    assert [url for url, _ in session.calls] == ["https://bit.ly/3AbCdEf", fb]


def test_chains_of_shorteners_stop(fake_session):
    session = fake_session(
        {
            "https://bit.ly/aaa": FakeResponse(301, "https://tinyurl.com/bbb"),
            "https://tinyurl.com/bbb": FakeResponse(301, "https://is.gd/ccc"),
            "https://is.gd/ccc": FakeResponse(301, YT),
        }
    )
    check = asyncio.run(providers.check_link_async("https://bit.ly/aaa"))
    assert check.reason is Rejection.UNRESOLVED
    assert len(session.calls) == 2  # bit.ly and tinyurl.com, never is.gd


def test_shortener_targets_are_checked_but_never_visited(fake_session):
    article = "https://www.corriere.it/cronache/notizia-abc123.shtml"
    session = fake_session({"https://bit.ly/3AbCdEf": FakeResponse(301, article)})
    check = asyncio.run(providers.check_link_async("https://bit.ly/3AbCdEf"))
    assert (check.match, check.reason, check.url) == (
        None,
        Rejection.UNSUPPORTED,
        article,
    )
    assert len(session.calls) == 1
    internal = "http://10.0.0.1/admin"
    session = fake_session({"https://tinyurl.com/x1": FakeResponse(301, internal)})
    check = asyncio.run(providers.check_link_async("https://tinyurl.com/x1"))
    assert check.reason is Rejection.INVALID
    assert len(session.calls) == 1


# ---------------------------------------------------------------------------
# Offline rewrites: outbound-link wrappers, mirrors, legacy TikTok URLs
# ---------------------------------------------------------------------------
YT_WATCH = f"https://www.youtube.com/watch?v={YT_ID}"
YT_WATCH_Q = quote(YT_WATCH, safe="")


@pytest.mark.parametrize(
    "wrapped",
    [
        f"https://www.google.com/url?q={YT_WATCH_Q}&sa=D&source=docs",
        f"https://www.google.it/url?sa=t&url={YT_WATCH_Q}&ved=2ah",
        f"https://www.google.co.uk/url?q={YT_WATCH_Q}",
        f"https://www.youtube.com/redirect?event=video_description&q={YT_WATCH_Q}",
        f"https://l.messenger.com/l.php?u={YT_WATCH_Q}&h=AT0",
        f"https://l.threads.net/?u={YT_WATCH_Q}&e=AT0",
        f"https://l.threads.com/?u={YT_WATCH_Q}&e=AT0",
        f"https://out.reddit.com/t3_abc123?url={YT_WATCH_Q}&token=x&app_name=web",
        f"https://vk.com/away.php?to={YT_WATCH_Q}&cc_key=",
        f"https://away.vk.com/away.php?to={YT_WATCH_Q}",
        f"https://t.umblr.com/redirect?z={YT_WATCH_Q}&t=x",
        f"https://eur02.safelinks.protection.outlook.com/?url={YT_WATCH_Q}&data=05",
        f"https://duckduckgo.com/l/?uddg={YT_WATCH_Q}&rut=x",
        f"https://www.linkedin.com/redir/redirect?url={YT_WATCH_Q}&urlhash=x",
        f"https://m.facebook.com/flx/warn/?u={YT_WATCH_Q}&h=AT0",
        # nested: a Google result pointing to a Facebook link shim
        "https://www.google.com/url?q="
        + quote(f"https://l.facebook.com/l.php?u={YT_WATCH_Q}&h=AT0", safe=""),
    ],
)
def test_outbound_link_wrappers_are_unwrapped_offline(wrapped):
    match = providers.match_provider(wrapped)
    assert match is not None, wrapped
    assert (match.key, match.url) == ("Youtube", YT_WATCH)


@pytest.mark.parametrize(
    ("wrapped", "reason"),
    [
        ("https://www.google.com/url?sa=D&source=docs", Rejection.UNSUPPORTED),
        ("https://www.google.com/url?q=http://127.0.0.1/admin", Rejection.INVALID),
        (
            "https://out.reddit.com/t3_abc123?url=https%3A%2F%2Fexample.com%2Fx",
            Rejection.UNSUPPORTED,
        ),
        ("https://www.google.com/search?q=youtube", Rejection.UNSUPPORTED),
    ],
)
def test_wrappers_without_a_usable_target(wrapped, reason):
    assert providers.check_link(wrapped).reason is reason


MIRRORED_STATUS = "https://x.com/u/status/1234567890123456789"
MIRRORED_TIKTOK = "https://www.tiktok.com/@u/video/7234567890123456789"
LEGACY_TIKTOK = "https://www.tiktok.com/@_/video/7234567890123456789"


@pytest.mark.parametrize(
    ("mirror", "expected"),
    [
        (
            "https://www.kkinstagram.com/reel/C9abcDEF123/",
            "https://www.instagram.com/reel/C9abcDEF123/",
        ),
        (
            "https://instagramez.com/p/C9abcDEF123/",
            "https://www.instagram.com/p/C9abcDEF123/",
        ),
        (
            "https://www.vxinstagram.com/reel/C9abcDEF123/",
            "https://www.instagram.com/reel/C9abcDEF123/",
        ),
        (
            "https://uuinstagram.com/reel/C9abcDEF123/",
            "https://www.instagram.com/reel/C9abcDEF123/",
        ),
        ("https://xcancel.com/u/status/1234567890123456789", MIRRORED_STATUS),
        ("https://nitter.net/u/status/1234567890123456789#m", MIRRORED_STATUS),
        ("https://nitter.poast.org/u/status/1234567890123456789", MIRRORED_STATUS),
        ("https://d.fxtwitter.com/u/status/1234567890123456789", MIRRORED_STATUS),
        ("https://www.tnktok.com/@u/video/7234567890123456789", MIRRORED_TIKTOK),
        ("https://tiktxk.com/@u/video/7234567890123456789", MIRRORED_TIKTOK),
        (
            "https://bskx.app/profile/bsky.app/post/3l3vgf77uco2g",
            "https://bsky.app/profile/bsky.app/post/3l3vgf77uco2g",
        ),
        ("https://m.tiktok.com/v/7234567890123456789.html?u_code=x", LEGACY_TIKTOK),
        ("https://www.tiktok.com/embed/v2/7234567890123456789", LEGACY_TIKTOK),
    ],
)
def test_mirrors_and_legacy_urls_are_rewritten_offline(mirror, expected):
    match = providers.match_provider(mirror)
    assert match is not None, mirror
    assert match.url == expected


def test_instagram_share_tracking_is_dropped():
    # share links add a parameter whose name changes (gwpx, cnvx, ...)
    match = providers.match_provider(
        f"{REEL}?gwpx=MWlp&cnvx=bWQz&igsh=x&foo=1&img_index=2"
    )
    assert match.url == f"{REEL}?img_index=2"  # img_index picks the carousel item
    post = "https://www.instagram.com/p/DgQWHpclwoG/"
    assert providers.match_provider(f"{post}?cnvx=bWQzNTIwZng1cjFh").url == post


# ---------------------------------------------------------------------------
# TikTok and Instagram host forms that their extractors do not claim
# ---------------------------------------------------------------------------
TIKTOK_ID = "7662834246607785230"
TIKTOK_VIDEO = f"https://www.tiktok.com/@bostonalexandra/video/{TIKTOK_ID}"
TIKTOK_KEY = f"https://tiktok.com/video/{TIKTOK_ID}"


@pytest.mark.parametrize(
    "url",
    [
        f"https://tiktok.com/@bostonalexandra/video/{TIKTOK_ID}",
        f"tiktok.com/@bostonalexandra/video/{TIKTOK_ID}",
        f"https://m.tiktok.com/@bostonalexandra/video/{TIKTOK_ID}",
        f"https://mobile.tiktok.com/@bostonalexandra/video/{TIKTOK_ID}",
        f"https://tiktok.com/@bostonalexandra/video/{TIKTOK_ID}?_r=1&_t=x",
        TIKTOK_VIDEO,
    ],
)
def test_tiktok_links_without_www_are_tiktok_links(url):
    check = providers.check_link(url)
    assert check.match is not None, check
    assert (check.match.key, check.match.site) == ("TikTok", "tiktok")
    assert check.match.url == TIKTOK_VIDEO
    assert check.match.normalized_url == TIKTOK_KEY
    assert providers.normalize_url(url) == TIKTOK_KEY


@pytest.mark.parametrize("prefix", ["", "www.", "m.", "mobile."])
@pytest.mark.parametrize(
    ("domain", "path", "key"),
    [
        ("tiktok.com", f"/@u/video/{TIKTOK_ID}", "TikTok"),
        ("tiktok.com", "/t/ZTabcdefg/", "TikTokVM"),
        ("instagram.com", "/reel/C9abcDEF123/", "Instagram"),
        ("instagram.com", "/p/C9abcDEF123/", "Instagram"),
    ],
)
def test_every_host_prefix_of_tiktok_and_instagram(prefix, domain, path, key):
    check = providers.check_link(f"https://{prefix}{domain}{path}")
    assert check.match is not None, check
    assert check.match.key == key


def test_tiktok_share_hosts_keep_their_extractor_offline():
    for url in ("https://vm.tiktok.com/ZMabcdef/", "https://vt.tiktok.com/ZSabcdef/"):
        check = providers.check_link(url)
        assert (check.match.key, check.match.url) == ("TikTokVM", url)
        assert check.resolvable  # still resolved by check_link_async()


def test_www_forms_normalize_as_before():
    assert providers.normalize_url(TIKTOK_VIDEO) == TIKTOK_KEY
    reel = "https://www.instagram.com/reel/C9abcDEF123/"
    assert providers.normalize_url(reel) == "https://instagram.com/p/C9abcDEF123"
    assert providers.normalize_url("https://m.instagram.com/reel/C9abcDEF123/") == (
        "https://instagram.com/p/C9abcDEF123"
    )


# ---------------------------------------------------------------------------
# TikTok share links are resolved at intake
# ---------------------------------------------------------------------------
VT = "https://vt.tiktok.com/ZSbrDNf8r/"
VM_DEAD = "https://vm.tiktok.com/ZMMLe39er/"


def test_tiktok_share_link_deduplicates_with_the_full_link(fake_session):
    session = fake_session({VT: FakeResponse(301, f"{TIKTOK_VIDEO}?_r=1&_t=ZS-9A6")})
    check = asyncio.run(providers.check_link_async(VT))
    direct = asyncio.run(providers.check_link_async(TIKTOK_VIDEO))
    assert check.match is not None
    assert (check.match.key, check.match.site) == ("TikTok", "tiktok")
    assert check.match.url == TIKTOK_VIDEO
    assert check.match.normalized_url == direct.match.normalized_url == TIKTOK_KEY
    # Browsers and plain clients are both redirected: the configured agent.
    assert [url for url, _ in session.calls] == [VT]
    assert "Mozilla" in _agents(session)[0]


# SEC-4, F3: the sharer's token and account never reach requests.url.
SHARER = (
    "_d=secCgYIASAHKAESPgo8YBOnQNnk&sec_user_id=MS4wSECRET"
    "&user_id=6812345678901234567&sec_uid=MS4wOTHER&share_author_id=1"
    "&sender_device=pc&share_app_id=1233&source=h5_m&_svg=1&_r=1&_t=ZS-9A6"
)


def test_tiktok_sharer_identifiers_are_stripped(fake_session):
    direct = providers.check_link(f"{TIKTOK_VIDEO}?{SHARER}")
    assert direct.url == TIKTOK_VIDEO
    assert direct.match.url == TIKTOK_VIDEO
    photo = f"https://www.tiktok.com/@/photo/{TIKTOK_ID}"
    fake_session({VT: FakeResponse(301, f"{photo}?{SHARER}")})
    check = asyncio.run(providers.check_link_async(VT))
    assert check.match.url == photo
    assert "SECRET" not in check.url and "_d=" not in check.url


@pytest.mark.parametrize(
    "share",
    [
        "https://vm.tiktok.com/ZMabcdef/",
        "https://www.tiktok.com/t/ZTabcdefg/",
        "tiktok.com/t/ZTabcdefg/",
    ],
)
def test_every_tiktok_share_form_is_resolved(fake_session, share):
    cleaned = providers.check_link(share).url
    fake_session({cleaned: FakeResponse(302, TIKTOK_VIDEO)})
    check = asyncio.run(providers.check_link_async(share))
    assert check.match.normalized_url == TIKTOK_KEY


@pytest.mark.parametrize(
    "outcome",
    [
        aiohttp.ClientConnectionError("boom"),
        TimeoutError(),
        FakeResponse(404),
        FakeResponse(200),
    ],
)
def test_tiktok_share_link_that_cannot_be_followed_keeps_its_match(
    fake_session, outcome
):
    fake_session({VT: outcome})
    check = asyncio.run(providers.check_link_async(VT))
    assert check.reason is None
    assert (check.match.key, check.match.url) == ("TikTokVM", VT)


@pytest.mark.parametrize(
    ("home", "url"),
    [
        ("https://www.tiktok.com/?_r=1", "https://www.tiktok.com/"),
        ("https://www.tiktok.com", "https://www.tiktok.com"),
        ("/", "https://vm.tiktok.com/"),
    ],
)
def test_tiktok_share_link_to_the_home_page_is_removed(fake_session, home, url):
    session = fake_session({VM_DEAD: FakeResponse(302, home)})
    check = asyncio.run(providers.check_link_async(VM_DEAD))
    assert (check.match, check.reason) == (None, Rejection.REMOVED)
    assert check.url == url
    # The home page (which redirects to a login wall) is never visited.
    assert [url for url, _ in session.calls] == [VM_DEAD]


def test_tiktok_share_link_to_an_unknown_tiktok_page_is_removed(fake_session):
    page = "https://www.tiktok.com/foryou?lang=it"
    session = fake_session({VT: FakeResponse(302, page)})
    check = asyncio.run(providers.check_link_async(VT))
    assert (check.match, check.reason) == (None, Rejection.REMOVED)
    assert len(session.calls) == 1


def test_tiktok_share_link_to_a_photo_post(fake_session, monkeypatch):
    photo = f"https://www.tiktok.com/@u/photo/{TIKTOK_ID}"
    fake_session({VT: FakeResponse(302, photo)})
    check = asyncio.run(providers.check_link_async(VT))
    assert (check.match.key, check.match.normalized_url) == ("TikTok", TIKTOK_KEY)

    providers._reset_for_tests()
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    check = asyncio.run(providers.check_link_async(VT))
    # Not "removed": the post exists, the bot cannot send it.
    assert (check.match, check.reason) == (None, Rejection.UNSUPPORTED)
    assert providers.page_kind(check.url) == "tiktok_photo"


@pytest.mark.parametrize(
    ("share", "home"),
    [
        ("https://fb.watch/abcDEF123/", "https://www.facebook.com/?ref=sharing"),
        ("https://www.facebook.com/share/r/1AbCdEfGh/", "https://m.facebook.com/"),
        (
            "https://www.instagram.com/share/reel/BAabcdef12/",
            "https://www.instagram.com/",
        ),
        ("https://bit.ly/3AbCdEf", "https://bit.ly/"),
    ],
)
def test_other_share_links_to_their_home_page_are_removed(fake_session, share, home):
    session = fake_session({share: FakeResponse(302, home)})
    check = asyncio.run(providers.check_link_async(share))
    assert (check.match, check.reason) == (None, Rejection.REMOVED)
    assert len(session.calls) == 1


def test_a_shortener_to_another_sites_home_page_is_not_removed(fake_session):
    fake_session({"https://bit.ly/3AbCdEf": FakeResponse(301, "https://example.com/")})
    check = asyncio.run(providers.check_link_async("https://bit.ly/3AbCdEf"))
    assert (check.reason, check.url) == (Rejection.UNSUPPORTED, "https://example.com/")


def test_shortener_to_a_tiktok_share_link(fake_session):
    session = fake_session(
        {
            "https://bit.ly/3AbCdEf": FakeResponse(301, VT),
            VT: FakeResponse(301, TIKTOK_VIDEO),
        }
    )
    check = asyncio.run(providers.check_link_async("https://bit.ly/3AbCdEf"))
    assert check.match.normalized_url == TIKTOK_KEY
    assert len(session.calls) == 2


def test_shortener_to_a_tiktok_share_link_that_cannot_be_followed(fake_session):
    fake_session({"https://bit.ly/3AbCdEf": FakeResponse(301, VT)})
    check = asyncio.run(providers.check_link_async("https://bit.ly/3AbCdEf"))
    assert (check.match.key, check.match.url) == ("TikTokVM", VT)


def test_tiktok_share_links_are_not_resolved_without_resolve(fake_session):
    session = fake_session({})
    check = asyncio.run(providers.check_link_async(VT, resolve=False))
    assert check.match.key == "TikTokVM"
    assert session.calls == []


# ---------------------------------------------------------------------------
# TikTok photo posts (served by the cookie-less fallback)
# ---------------------------------------------------------------------------
PHOTO = f"https://www.tiktok.com/@user/photo/{TIKTOK_ID}"


@pytest.mark.parametrize(
    "url", [PHOTO, f"https://tiktok.com/@user/photo/{TIKTOK_ID}?_r=1", f"{PHOTO}/"]
)
def test_tiktok_photo_posts_are_tiktok_links_with_the_fallback(url):
    check = providers.check_link(url)
    assert check.match is not None, check
    assert (check.match.key, check.match.name, check.match.site) == (
        "TikTok",
        "TikTok",
        "tiktok",
    )
    assert check.match.url.startswith("https://www.tiktok.com/@user/photo/")
    # The same key as the video form: one post is never posted twice.
    assert check.match.normalized_url == TIKTOK_KEY
    assert providers.normalize_url(url) == providers.normalize_url(
        f"https://www.tiktok.com/@user/video/{TIKTOK_ID}"
    )
    assert providers.site_of(None, url) == "tiktok"


def test_tiktok_photo_posts_without_the_fallback(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    check = providers.check_link(PHOTO)
    assert (check.match, check.reason, check.extractor_key) == (
        None,
        Rejection.UNSUPPORTED,
        None,
    )
    assert providers.page_kind(PHOTO) == "tiktok_photo"
    assert providers.site_of(None, PHOTO) == "tiktok"


def test_tiktok_photo_posts_follow_the_provider_policy(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok",))
    assert providers.check_link(PHOTO).reason is Rejection.BLOCKED
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube",))
    assert providers.check_link(PHOTO).reason is Rejection.BLOCKED


# ---------------------------------------------------------------------------
# Typos in ALLOWED_PROVIDERS / BLOCKED_PROVIDERS
# ---------------------------------------------------------------------------
def test_an_allowed_provider_typo_is_reported_and_not_listed(monkeypatch):
    monkeypatch.setattr(
        config, "ALLOWED_PROVIDERS", "youtube,tiktok,instagram,facebok,X"
    )
    assert providers.config_problems() == [
        "ALLOWED_PROVIDERS entry 'facebok' matches no yt-dlp extractor or site"
    ]
    text = providers.supported_sites_text()
    assert text == "YouTube, TikTok, Instagram e X (Twitter)"
    assert "facebok" not in text
    assert providers.supported_site_names() == [
        "YouTube",
        "TikTok",
        "Instagram",
        "X (Twitter)",
    ]


def test_a_blocked_provider_typo_is_reported(monkeypatch):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktokk", "youtube"))
    (problem,) = providers.config_problems()
    assert (
        problem
        == "BLOCKED_PROVIDERS entry 'tiktokk' matches no yt-dlp extractor or site"
    )
    assert "TikTok" in providers.supported_sites_text()


@pytest.mark.parametrize(
    "rule",
    [
        "youtube",
        "Youtube",
        "youtube:tab",
        "TikTokVM",
        "x",
        "9gag",
        "odysee",
        "youtube.com",
        "*.youtube.com",
        "www.youtube.com",
        "youtu.be",
        "vm.tiktok.com",
        "music.youtube.com",
        "example.org",
    ],
)
def test_provider_rules_that_match_something_are_not_reported(monkeypatch, rule):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", (rule,))
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", (rule,))
    assert providers.config_problems() == []


@pytest.mark.parametrize("rule", ["facebok", "*", "youtube_", "localhost", "1.2.3.4"])
def test_provider_rules_that_match_nothing_are_reported(monkeypatch, rule):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", (rule,))
    assert len(providers.config_problems()) == 1


def test_only_typos_in_allowed_providers_list_no_site(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("facebok",))
    assert providers.supported_sites_text() == "nessun sito"
    assert providers.supported_site_names() == []


def test_default_supported_site_names_are_the_popular_sites():
    names = providers.supported_site_names()
    assert names[:3] == ["YouTube", "TikTok", "Instagram"]
    assert providers.supported_sites_text().startswith(", ".join(names))


# ---------------------------------------------------------------------------
# Refused links of a supported site
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("url", "site"),
    [
        ("https://x.com/elonmusk", "twitter"),
        ("https://www.reddit.com/r/videos/", "reddit"),
        ("https://preview.redd.it/abc.jpg", "reddit"),
        ("https://www.facebook.com/photo/?fbid=123", "facebook"),
        ("https://www.instagram.com/natgeo/tagged/", "instagram"),
        ("https://www.youtube.com/@MrBeast", "youtube"),
        ("https://example.com/video/1", None),
        ("https://www.threads.net/@someuser/post/C9abcDEF123", None),
        ("not a url", None),
        (None, None),
    ],
)
def test_supported_site(url, site):
    assert providers.supported_site(url) == site


def test_supported_site_follows_the_provider_policy(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube",))
    assert providers.supported_site("https://x.com/elonmusk") is None
    assert providers.supported_site("https://www.youtube.com/feed/x") == "youtube"
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ())
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("x.com",))
    assert providers.supported_site("https://x.com/elonmusk") is None


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        (PHOTO, "tiktok_photo"),
        (f"https://m.tiktok.com/@user/photo/{TIKTOK_ID}", "tiktok_photo"),
        (
            "https://www.instagram.com/stories/natgeo/3412345678901234567/",
            "instagram_story",
        ),
        ("https://instagram.com/stories/natgeo/", "instagram_story"),
        ("https://www.facebook.com/stories/123456/", "facebook_story"),
        (TIKTOK_VIDEO, None),
        ("https://www.instagram.com/p/C9abcDEF123/", None),
        ("https://example.com/stories/1", None),
        ("", None),
        (None, None),
    ],
)
def test_page_kind(url, kind):
    assert providers.page_kind(url) == kind


# ---------------------------------------------------------------------------
# Description (caption) of a message
# ---------------------------------------------------------------------------
def _entity(text, part, etype):
    start = text.index(part)
    return {
        "type": etype,
        "offset": len(text[:start].encode("utf-16-le")) // 2,
        "length": len(part.encode("utf-16-le")) // 2,
    }


@pytest.mark.parametrize(
    ("text", "parts", "expected"),
    [
        ("@t_bot https://x.com/a/status/1", [("@t_bot", "mention")], None),
        (
            "/scarica@t_bot https://x.com/a/status/1",
            [("/scarica@t_bot", "bot_command")],
            None,
        ),
        ("@t_bot guarda https://x.com/a/status/1", [("@t_bot", "mention")], "guarda"),
        ("@T_BOT guarda https://x.com/a/status/1", [("@T_BOT", "mention")], "guarda"),
        ("@t_bot guarda https://x.com/a/status/1", [], "guarda"),  # no entity
        ("https://a.com/x e poi https://b.com/y e", [], None),
        ("https://a.com/x and then https://b.com/y", [], None),
        ("https://a.com/x oppure https://b.com/y, anche", [], None),
        ("ok https://a.com/x", [], None),
        (f"{FIRE} https://a.com/x", [], None),
        ("guarda: https://a.com/x", [], "guarda"),
        (
            "guarda (https://a.com/x) che bello",
            [("https://a.com/x", "url")],
            "guarda che bello",
        ),
        ("Che ridere! https://a.com/x", [], "Che ridere!"),
        ("@altro_utente guarda https://a.com/x", [("@altro_utente", "mention")], None),
        (
            "guarda questo video\nhttps://a.com/x\n- bellissimo",
            [],
            "guarda questo video\nbellissimo",
        ),
        ("e poi questo video https://a.com/x", [], "e poi questo video"),
        ("due link https://a.com/x e https://b.com/y", [], "due link"),
        ("bello, https://a.com/x e poi https://b.com/y", [], "bello"),
        ("Tom e Jerry https://a.com/x", [], "Tom e Jerry"),
    ],
)
def test_message_description(text, parts, expected):
    entities = [_entity(text, part, etype) for part, etype in parts]
    if expected is None and "@altro_utente" in text:
        # Other users' mentions are part of the text.
        expected = "@altro_utente guarda"
    assert providers.message_description(text, entities, bot_username="t_bot") == (
        expected
    )


def test_message_description_without_a_bot_username_keeps_mentions():
    text = "@t_bot guarda https://x.com/a/status/1"
    assert providers.message_description(text) == "@t_bot guarda"
    assert providers.message_description(None) is None
    assert providers.message_description("") is None
