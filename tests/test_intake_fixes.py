"""Round 2 intake fixes: refusal texts, group help, hints (src.handlers units).

The handler flows (updates through the dispatcher) are in
tests/test_bot_handlers.py, link recognition in tests/test_providers.py and
the startup in tests/test_bot.py; this file checks the texts and helpers
against the real list of supported sites (offline, the installed yt-dlp).
"""

import pytest

from src import config, handlers, providers
from src.providers import LinkCheck, Rejection


@pytest.fixture(scope="module", autouse=True)
def _warm_registry():
    providers.warm_up()


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ())
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOW_COLLECTION_LINKS", False)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True)
    providers._reset_for_tests()
    yield
    providers._reset_for_tests()


def reply_for(*urls):
    checks = [providers.check_link(url) for url in urls]
    assert all(check.match is None for check in checks)
    return handlers.unsupported_reply_text(checks, providers.supported_sites_text())


REFUSED_ON_SUPPORTED_SITES = [
    "https://x.com/elonmusk",
    "https://twitter.com/elonmusk/likes",
    "https://www.reddit.com/r/videos/",
    "https://www.reddit.com/media?url=https%3A%2F%2Fi.redd.it%2Fx.jpg",
    "https://preview.redd.it/abc.jpg",
    "https://www.instagram.com/natgeo/tagged/",
    "https://www.instagram.com/stories/natgeo/3412345678901234567/",
    "https://www.facebook.com/photo/?fbid=123",
    "https://www.facebook.com/stories/123456/",
    "https://www.tiktok.com/foryou",
    "https://www.youtube.com/@MrBeast",
    "https://www.tiktok.com/@user",
]


@pytest.mark.parametrize("url", REFUSED_ON_SUPPORTED_SITES)
def test_no_refusal_lists_the_refused_links_own_site_as_supported(url):
    text = reply_for(url)
    site = providers.site_of(None, url)
    name = providers.site_display_name(site)
    assert name
    listed = text.split("Posso scaricare da", 1)[1] if "Posso" in text else ""
    assert name not in listed, text
    assert "non è supportato." not in text  # the site is supported


def test_tiktok_photo_refusal_without_the_fallback(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    text = reply_for("https://www.tiktok.com/@user/photo/7300000000000000000")
    assert text == (
        "tiktok.com: i post di foto di TikTok non sono supportati: posso inviare "
        "solo video."
    )


def test_a_site_left_out_by_allowed_providers_is_simply_not_supported(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube",))
    assert reply_for("https://x.com/elonmusk") == (
        "x.com: questo sito non è supportato. Posso scaricare da YouTube."
    )


def test_generic_unsupported_sentence_wording():
    text = reply_for("https://www.example.com/article")
    assert text.startswith(
        "example.com: questo sito non è supportato. Posso scaricare da "
    )
    assert "Supporto" not in text and "Link non supportato" not in text


def test_identical_sentences_are_grouped_with_their_hosts():
    text = reply_for(
        "https://example.com/a",
        "https://www.example.com/b",
        "https://news.example.org/c",
        "https://x.com/elonmusk",
        "https://x.com/someone",
    )
    lines = text.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("example.com e news.example.org: questo sito non")
    assert lines[1].startswith("x.com: questo link non è un post.")


def test_bare_reasons_keep_the_generic_sentences():
    text = handlers.unsupported_reply_text(
        [Rejection.REMOVED, Rejection.COLLECTION, Rejection.REMOVED], "YouTube"
    )
    assert text.splitlines() == [
        handlers._REASON_TEXT[Rejection.COLLECTION],
        handlers._REASON_TEXT[Rejection.REMOVED],
    ]


def test_every_reason_but_telegram_has_a_sentence():
    for reason in Rejection:
        if reason is Rejection.TELEGRAM:
            continue
        assert reason in handlers._REASON_ORDER
        assert handlers.refusal_sentence(reason, "YouTube")
    check = LinkCheck(url="https://t.me/x/1", match=None, reason=Rejection.TELEGRAM)
    for telegram in (check, Rejection.TELEGRAM):
        assert handlers.unsupported_reply_text([telegram], "YouTube") == (
            "Questo sito non è supportato. Posso scaricare da YouTube."
        )


def test_removed_share_link_text():
    check = LinkCheck(
        url="https://www.tiktok.com/", match=None, reason=Rejection.REMOVED
    )
    assert handlers.unsupported_reply_text([check], "YouTube") == (
        "tiktok.com: questo link di condivisione non porta a nessun contenuto: "
        "forse è scaduto o il contenuto è stato rimosso."
    )


def test_a_link_without_a_host_has_no_label():
    check = LinkCheck(url="", match=None, reason=Rejection.INVALID)
    assert handlers.unsupported_reply_text([check], "") == (
        "Link non valido: controlla di averlo copiato per intero."
    )


# ---------------------------------------------------------------------------
# Help texts and hints
# ---------------------------------------------------------------------------
def test_group_help_text():
    text = handlers.group_help_text(bot_username="t_bot")
    assert "/scarica@t_bot" in text
    assert text.endswith("Scrivimi /help in privato per i dettagli.")
    assert "amministratore" in text
    seeing = handlers.group_help_text(
        reads_all_group_messages=True, bot_username="t_bot"
    )
    assert "amministratore" not in seeing


def test_help_text_groups_paragraph():
    hidden = handlers.help_text("YouTube", bot_username="t_bot")
    assert "solo se sono amministratore" in hidden and "/scarica@t_bot" in hidden
    seeing = handlers.help_text("YouTube", reads_all_group_messages=True)
    assert "vedo tutti i link" in seeing and "/scarica" in seeing


def test_welcome_text_points_to_scarica_when_the_bot_cannot_see_links():
    text = handlers.welcome_text("YouTube", needs_admin_hint=True, bot_username="t_bot")
    assert "/scarica@t_bot" in text
    text = handlers.welcome_text("YouTube", needs_admin_hint=False)
    assert "/scarica" not in text


def test_private_hint_text():
    assert handlers.private_hint_text(["YouTube", "TikTok", "Instagram", "X"]) == (
        "Mandami un link a un video o a un post (YouTube, TikTok, Instagram, …) "
        "e te lo rimando qui. /help per i dettagli."
    )
    assert handlers.private_hint_text([]) == (
        "Mandami un link a un video o a un post e te lo rimando qui. "
        "/help per i dettagli."
    )


def test_hint_throttle_is_per_chat_and_bounded(monkeypatch):
    throttle = handlers._HintThrottle()
    assert throttle.allow(1, now=0.0)
    assert not throttle.allow(1, now=599.0)
    assert throttle.allow(2, now=599.0)
    assert throttle.allow(1, now=600.0)
    monkeypatch.setattr(handlers, "_MAX_HINT_CHATS", 3)
    throttle = handlers._HintThrottle()
    for chat in range(3):
        throttle.allow(chat, now=0.0)
    assert throttle.allow(99, now=700.0)  # the old entries are dropped
    assert len(throttle._sent) == 1


def test_bot_command_menus():
    for name, description in (*handlers.BOT_COMMANDS, *handlers.GROUP_BOT_COMMANDS):
        assert name.islower() and 1 <= len(name) <= 32
        assert 3 <= len(description) <= 256
    assert [name for name, _ in handlers.BOT_COMMANDS] == ["start", "help"]
    assert [name for name, _ in handlers.GROUP_BOT_COMMANDS] == ["scarica", "help"]
