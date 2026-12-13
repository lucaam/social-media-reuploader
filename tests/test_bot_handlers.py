"""Handler behaviour (src.handlers through src.bot.create_dispatcher).

Updates are built as the raw JSON Telegram sends (UTF-16 entity offsets) and
fed to the real aiogram dispatcher. The worker pool is a fake; Telegram
replies (telegram_api) are recorded. Link checks use the real providers module
(offline: the installed yt-dlp extractor list, no network).
"""

import asyncio
import logging
import time
from enum import StrEnum

import pytest
from aiogram import Bot
from aiogram.types import Update

from src import config, db, handlers, http_client, providers, telegram_api
from src.bot import create_dispatcher
from src.providers import LinkCheck, ProviderMatch, Rejection

TOKEN = "123456789:" + "A" * 35
YT_ID = "dQw4w9WgXcQ"
YT = f"https://youtu.be/{YT_ID}"
VIMEO = "https://vimeo.com/76979871"
SITES = "YouTube, TikTok e oltre 800 altri siti"
FIRE = "\U0001f525"  # 2 UTF-16 code units
CLAPPER = "\U0001f3ac"


class Status(StrEnum):  # stands in for src.worker.SubmitStatus
    QUEUED = "queued"


class FakePool:
    """Records submit() calls with the contract's keyword-only signature."""

    def __init__(self, *, fail_urls=(), delay=0.0):
        self.calls = []
        self.fail_urls = set(fail_urls)
        self.delay = delay

    async def submit(
        self,
        chat_id,
        url,
        *,
        chat_type=None,
        user_id=None,
        original_message_id=None,
        description=None,
        provider=None,
    ):
        self.calls.append(
            {
                "chat_id": chat_id,
                "url": url,
                "chat_type": chat_type,
                "user_id": user_id,
                "original_message_id": original_message_id,
                "description": description,
                "provider": provider,
            }
        )
        if self.delay:
            await asyncio.sleep(self.delay)
        if url in self.fail_urls:
            raise RuntimeError("database is locked")
        return type("Result", (), {"status": Status.QUEUED, "request_id": 1})()


@pytest.fixture(scope="module", autouse=True)
def _warm_registry():
    providers.warm_up()


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    # The access gate reads the database: create it before the tests capture
    # logs (the migration lines are not about the messages).
    db.init_db()
    monkeypatch.setattr(config, "UNSUPPORTED_LINK_REPLY", "private")
    monkeypatch.setattr(config, "DUPLICATE_WINDOW_SECONDS", 5400)
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ())
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ())
    monkeypatch.setattr(config, "ALLOW_COLLECTION_LINKS", False)
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True)
    monkeypatch.setattr(providers, "supported_sites_text", lambda: SITES)
    providers._reset_for_tests()
    handlers._reset_for_tests()
    yield
    providers._reset_for_tests()
    handlers._reset_for_tests()


@pytest.fixture(autouse=True)
def telegram(monkeypatch):
    """Recorded Telegram calls made by the handlers."""
    record = {"messages": [], "reactions": [], "message_result": {"ok": True}}

    async def send_message(token, chat_id, text, reply_to_message_id=None, **kw):
        assert token == TOKEN
        record["messages"].append(
            {"chat_id": chat_id, "text": text, "reply_to": reply_to_message_id}
        )
        return record["message_result"]

    async def set_message_reaction(token, chat_id, message_id, emoji=None, **kw):
        assert token == TOKEN
        record["reactions"].append((chat_id, message_id, emoji))
        return {"ok": True, "result": True}

    monkeypatch.setattr(telegram_api, "send_message", send_message)
    monkeypatch.setattr(telegram_api, "set_message_reaction", set_message_reaction)
    return record


# ---------------------------------------------------------------------------
# Update builders (raw Bot API JSON)
# ---------------------------------------------------------------------------
def utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def entity(text, part, etype="url", **extra):
    """Entity covering ``part`` of ``text`` with UTF-16 offset/length."""
    start = text.index(part)
    return {
        "type": etype,
        "offset": utf16_len(text[:start]),
        "length": utf16_len(part),
        **extra,
    }


def chat(chat_id=111, chat_type="private"):
    data = {"id": chat_id, "type": chat_type}
    if chat_type != "private":
        data["title"] = "Chat"
    return data


def message(
    text=None,
    *,
    entities=None,
    caption=None,
    caption_entities=None,
    chat_id=111,
    chat_type="private",
    message_id=7,
    user_id=42,
    age=0,
):
    msg = {
        "message_id": message_id,
        "date": int(time.time() - age),
        "chat": chat(chat_id, chat_type),
    }
    if chat_type == "channel":
        msg["sender_chat"] = chat(chat_id, chat_type)
    else:
        msg["from"] = {"id": user_id, "is_bot": False, "first_name": "Ada"}
    if text is not None:
        msg["text"] = text
    if entities is not None:
        msg["entities"] = entities
    if caption is not None:
        msg["caption"] = caption
        msg["photo"] = [
            {"file_id": "f", "file_unique_id": "u", "width": 90, "height": 90}
        ]
    if caption_entities is not None:
        msg["caption_entities"] = caption_entities
    return msg


def update(kind="message", update_id=1, **kwargs):
    msg = message(**kwargs)
    if kind.startswith("edited"):
        msg["edit_date"] = int(time.time())
    return {"update_id": update_id, kind: msg}


def text_update(text, *urls, kind="message", **kwargs):
    """Message whose ``urls`` carry url entities, as Telegram linkifies them."""
    entities = [entity(text, url) for url in urls]
    return update(kind, text=text, entities=entities or None, **kwargs)


def member_update(chat_type="group", old="left", new="member", chat_id=-100):
    bot_user = {"id": 123456789, "is_bot": True, "first_name": "Bot"}

    def member(status):
        data = {"status": status, "user": bot_user}
        if status == "administrator":
            data.update(
                {
                    "can_be_edited": False,
                    "is_anonymous": False,
                    "can_manage_chat": True,
                    "can_delete_messages": True,
                    "can_manage_video_chats": False,
                    "can_restrict_members": False,
                    "can_promote_members": False,
                    "can_change_info": False,
                    "can_invite_users": True,
                    "can_post_stories": False,
                    "can_edit_stories": False,
                    "can_delete_stories": False,
                    "can_send_welcome_messages": False,  # Bot API 10.5
                }
            )
        if status == "kicked":
            data["until_date"] = 0
        return data

    return {
        "update_id": 9,
        "my_chat_member": {
            "chat": chat(chat_id, chat_type),
            "from": {"id": 42, "is_bot": False, "first_name": "Ada"},
            "date": int(time.time()),
            "old_chat_member": member(old),
            "new_chat_member": member(new),
        },
    }


def feed(*raw_updates, pool=None, bot_info=None):
    """Feed updates through a real dispatcher; returns the pool."""
    pool = pool if pool is not None else FakePool()

    async def go():
        bot = Bot(TOKEN)
        dispatcher = create_dispatcher(pool, bot_info=bot_info)
        for raw in raw_updates:
            parsed = Update.model_validate(raw, context={"bot": bot})
            await dispatcher.feed_update(bot, parsed)

    asyncio.run(go())
    return pool


# ---------------------------------------------------------------------------
# Supported links
# ---------------------------------------------------------------------------
def test_private_link_is_submitted_with_the_message_context(telegram):
    text = f"guarda questo {YT} bellissimo"
    pool = feed(text_update(text, YT))

    assert len(pool.calls) == 1
    call = pool.calls[0]
    assert call["chat_id"] == 111
    assert call["url"] == YT
    assert call["chat_type"] == "private"
    assert call["user_id"] == 42
    assert call["original_message_id"] == 7
    assert call["description"] == "guarda questo bellissimo"
    assert isinstance(call["provider"], ProviderMatch)
    assert call["provider"].key == "Youtube"
    assert call["provider"].url == call["url"]
    assert telegram["messages"] == [] and telegram["reactions"] == []


def test_message_with_only_a_link_has_no_description():
    pool = feed(text_update(YT, YT))
    assert pool.calls[0]["description"] is None


def test_links_are_submitted_in_text_order_and_deduplicated():
    same_video = f"https://www.youtube.com/watch?v={YT_ID}&si=tracking"
    text = f"{YT} poi {same_video} e infine {VIMEO}"
    pool = feed(text_update(text, YT, same_video, VIMEO))

    assert [c["url"] for c in pool.calls] == [YT, VIMEO]
    assert [c["provider"].key for c in pool.calls] == ["Youtube", "Vimeo"]


def test_each_media_of_a_post_is_submitted(telegram):
    post = "https://x.com/someuser/status/1234567890123456789"
    first, second = f"{post}/video/1", f"{post}/video/2"
    pool = feed(text_update(f"{first} {second}", first, second))
    assert [c["url"] for c in pool.calls] == [first, second]
    assert len({c["provider"].normalized_url for c in pool.calls}) == 2


@pytest.mark.parametrize(
    "template",
    ["guarda {url}.", "guarda ({url})", "«{url}»!", "{url}, {url}"],
)
def test_trailing_punctuation_and_brackets_are_not_part_of_the_url(template):
    text = template.format(url=YT)
    pool = feed(text_update(text, YT))  # Telegram's entity excludes punctuation
    assert [c["url"] for c in pool.calls] == [YT]


def test_trailing_punctuation_without_entities():
    pool = feed(update(text=f"guarda ({YT})."))
    assert [c["url"] for c in pool.calls] == [YT]


def test_utf16_entity_offsets_end_to_end():
    text = f"{FIRE}{FIRE} {YT} {CLAPPER} vedi qui e {VIMEO}"
    entities = [
        entity(text, YT),
        entity(text, "vedi qui", "text_link", url="https://vimeo.com/1084537"),
        entity(text, VIMEO),
    ]
    assert entities[0]["offset"] == 5  # two surrogate pairs + space
    pool = feed(update(text=text, entities=entities))

    assert [c["url"] for c in pool.calls] == [
        YT,
        "https://vimeo.com/1084537",
        VIMEO,
    ]
    # The visible text of the text_link is kept, written URLs are removed.
    assert pool.calls[0]["description"] == f"{FIRE}{FIRE} {CLAPPER} vedi qui"


def test_scheme_less_url_entity_gets_https():
    text = f"youtube.com/watch?v={YT_ID}"
    pool = feed(text_update(text, text))
    assert [c["url"] for c in pool.calls] == [f"https://youtube.com/watch?v={YT_ID}"]


def test_caption_and_caption_entities_of_media_messages():
    caption = f"{CLAPPER} guarda {VIMEO}"
    raw = update(caption=caption, caption_entities=[entity(caption, VIMEO)])
    pool = feed(raw)

    assert [c["url"] for c in pool.calls] == [VIMEO]
    assert pool.calls[0]["description"] == f"{CLAPPER} guarda"


def test_a_caption_without_words_is_no_description():
    caption = f"{CLAPPER} {VIMEO}"
    raw = update(caption=caption, caption_entities=[entity(caption, VIMEO)])
    assert feed(raw).calls[0]["description"] is None


def test_text_link_entity_uses_its_target():
    text = "clicca qui per il video"
    raw = update(
        text=text, entities=[entity(text, "qui", "text_link", url=VIMEO + "?share=1")]
    )
    pool = feed(raw)

    assert [c["url"] for c in pool.calls] == [VIMEO]
    assert pool.calls[0]["description"] == text


def test_group_links_are_submitted_with_the_group_chat_type():
    pool = feed(text_update(YT, YT, chat_id=-1001, chat_type="supergroup"))
    assert pool.calls[0]["chat_id"] == -1001
    assert pool.calls[0]["chat_type"] == "supergroup"


def test_domain_rules_accept_the_short_domain_of_an_allowed_site(monkeypatch):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("youtube.com",))
    pool = feed(text_update(YT, YT))
    assert [c["provider"].key for c in pool.calls] == ["Youtube"]

    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ())
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("youtube.com",))
    assert feed(text_update(YT, YT)).calls == []


def test_max_links_per_message(monkeypatch):
    monkeypatch.setattr(config, "MAX_LINKS_PER_MESSAGE", 2, raising=False)
    urls = [YT, VIMEO, "https://vimeo.com/1084537"]
    pool = feed(text_update(" ".join(urls), *urls))
    assert [c["url"] for c in pool.calls] == urls[:2]


def test_submit_failure_does_not_stop_the_other_links(caplog, telegram):
    pool = FakePool(fail_urls={YT})
    with caplog.at_level(logging.ERROR, logger="src.handlers"):
        feed(text_update(f"{YT} {VIMEO}", YT, VIMEO), pool=pool)

    assert [c["url"] for c in pool.calls] == [YT, VIMEO]
    assert "Could not submit a Youtube link of chat=111 message=7" in caplog.text
    assert telegram["messages"] == []


# ---------------------------------------------------------------------------
# Telegram links and refused links
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("chat_type", ["private", "group"])
def test_telegram_links_are_ignored(chat_type, telegram):
    text = "https://t.me/somechannel/123 e t.me/joinchat/abc"
    pool = feed(text_update(text, "https://t.me/somechannel/123", chat_type=chat_type))

    assert pool.calls == []
    assert telegram["messages"] == [] and telegram["reactions"] == []


def test_unsupported_links_get_one_reply_and_a_reaction_in_private(telegram):
    first, second = "https://example.com/video/1", "https://github.com/yt-dlp/yt-dlp"
    pool = feed(text_update(f"{first} e anche {second}", first, second))

    assert pool.calls == []
    assert telegram["messages"] == [
        {
            "chat_id": 111,
            "text": (
                "example.com e github.com: questo sito non è supportato. "
                f"Posso scaricare da {SITES}."
            ),
            "reply_to": 7,
        }
    ]
    assert telegram["reactions"] == [(111, 7, handlers.REJECT_REACTION)]


@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
def test_unsupported_links_are_silent_outside_private_chats(chat_type, telegram):
    url = "https://example.com/video/1"
    pool = feed(text_update(url, url, chat_id=-5, chat_type=chat_type))

    assert pool.calls == []
    assert telegram["messages"] == [] and telegram["reactions"] == []


@pytest.mark.parametrize(
    ("policy", "chat_type", "replied"),
    [
        ("always", "supergroup", True),
        ("always", "private", True),
        ("never", "private", False),
        ("never", "group", False),
        ("private", "private", True),
        ("private", "group", False),
    ],
)
def test_unsupported_link_reply_policy(
    monkeypatch, telegram, policy, chat_type, replied
):
    monkeypatch.setattr(config, "UNSUPPORTED_LINK_REPLY", policy)
    url = "https://example.com/video/1"
    feed(text_update(url, url, chat_id=-5, chat_type=chat_type))

    assert len(telegram["messages"]) == int(replied)
    assert len(telegram["reactions"]) == int(replied)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://www.youtube.com/@MrBeast", "profilo, di un canale o di una playlist"),
        # A profile whose extractor is also broken: still a profile.
        (
            "https://www.instagram.com/someuser/",
            "profilo, di un canale o di una playlist",
        ),
        (
            "https://www.cbssports.com/college-football/video/cover-3-stanford-spring-gleaning/",
            "temporaneamente fuori servizio",
        ),
        (f"https://www.youtube.com/watch?v={YT_ID[:3]}", "link non valido"),
        ("https://www.tiktok.com/@user/video/7234567890123456789", "disattivati"),
    ],
)
def test_refusal_reason_texts(monkeypatch, telegram, url, expected):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok",))
    feed(text_update(url, url))

    assert len(telegram["messages"]) == 1
    assert expected in telegram["messages"][0]["text"]
    assert SITES not in telegram["messages"][0]["text"]


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://href.li/?https://www.tiktok.com/@user/video/1", "disattivati"),
        (
            (
                "https://consent.youtube.com/m?continue=https%3A%2F%2Fwww.youtube.com"
                "%2F%40MrBeast&gl=NL"
            ),
            "profilo, di un canale o di una playlist",
        ),
    ],
)
def test_open_redirectors_are_refused_like_their_target(
    monkeypatch, telegram, url, expected
):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("tiktok",))
    pool = feed(text_update(url, url))

    assert pool.calls == []
    assert expected in telegram["messages"][0]["text"]


def test_different_reasons_share_one_reply(telegram):
    collection, unsupported = (
        "https://www.youtube.com/@MrBeast",
        "https://example.com/a",
    )
    feed(text_update(f"{collection} {unsupported}", collection, unsupported))

    assert len(telegram["messages"]) == 1
    lines = telegram["messages"][0]["text"].splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("youtube.com: questo è il link di un profilo")
    assert lines[1] == (
        f"example.com: questo sito non è supportato. Posso scaricare da {SITES}."
    )


def test_mixed_message_submits_and_replies_without_reaction(telegram):
    unsupported = "https://example.com/video/1"
    pool = feed(text_update(f"{YT} {unsupported}", YT, unsupported))

    assert [c["url"] for c in pool.calls] == [YT]
    assert len(telegram["messages"]) == 1
    # The worker uses the (single) bot reaction of this message for progress.
    assert telegram["reactions"] == []


def test_failed_reply_is_logged(caplog, telegram):
    telegram["message_result"] = {
        "ok": False,
        "error_code": 403,
        "description": f"Forbidden: bot was blocked by the user {TOKEN}",
    }
    url = "https://example.com/video/1"
    with caplog.at_level(logging.WARNING, logger="src.handlers"):
        feed(text_update(url, url))

    assert "Could not answer refused links in chat=111" in caplog.text
    assert TOKEN not in caplog.text


def test_refused_links_from_a_fake_checker(monkeypatch, telegram):
    async def check(url, *, resolve=True):
        return LinkCheck(url=url, match=None, reason=Rejection.BROKEN)

    monkeypatch.setattr(providers, "check_link_async", check)
    url = "https://example.com/video/1"
    feed(text_update(url, url))
    assert "Riprova più avanti" in telegram["messages"][0]["text"]


@pytest.fixture
def no_http_session(monkeypatch):
    """The resolver's session, for tests that fake providers._fetch_location."""

    async def get_session():
        return object()

    monkeypatch.setattr(http_client, "get_session", get_session)


def test_share_link_that_cannot_be_opened_is_not_called_unsupported(
    monkeypatch, telegram, no_http_session
):
    async def unreachable(session, url, timeout, rule):
        return None, None  # network error / timeout

    monkeypatch.setattr(providers, "_fetch_location", unreachable)
    url = "https://fb.watch/abcDEF123/"
    pool = feed(text_update(url, url))

    assert pool.calls == []
    (reply,) = telegram["messages"]
    assert reply["text"].startswith(
        "fb.watch: non riesco ad aprire questo link di condivisione"
    )
    assert SITES not in reply["text"]  # not "Questo sito non è supportato ..."
    assert telegram["reactions"] == [(111, 7, handlers.REJECT_REACTION)]


def test_share_link_to_a_blocked_site_says_it_is_blocked(
    monkeypatch, telegram, no_http_session
):
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", ("facebook",))
    fetched = []

    async def redirect(session, url, timeout, rule):
        fetched.append(url)
        return 302, "https://www.facebook.com/watch/?v=1234567890123456"

    monkeypatch.setattr(providers, "_fetch_location", redirect)
    url = "https://fb.watch/abcDEF123/"
    pool = feed(text_update(url, url))

    assert pool.calls == []
    assert "disattivati" in telegram["messages"][0]["text"]
    assert fetched == [url]


# ---------------------------------------------------------------------------
# Edits and channels
# ---------------------------------------------------------------------------
def test_recent_edit_is_submitted_again_for_the_worker_dedupe(telegram):
    pool = feed(
        text_update("guarda", kind="message", update_id=1),
        text_update(f"guarda {YT}", YT, kind="edited_message", update_id=2, age=60),
    )
    assert len(pool.calls) == 1
    assert pool.calls[0]["original_message_id"] == 7
    assert pool.calls[0]["url"] == YT


def test_edit_of_an_old_message_is_ignored(monkeypatch):
    monkeypatch.setattr(config, "DUPLICATE_WINDOW_SECONDS", 600)
    pool = feed(text_update(YT, YT, kind="edited_message", age=601))
    assert pool.calls == []


def test_edits_never_trigger_refusal_replies(telegram):
    url = "https://example.com/video/1"
    pool = feed(text_update(url, url, kind="edited_message", age=5))
    assert pool.calls == []
    assert telegram["messages"] == [] and telegram["reactions"] == []


def test_channel_post_is_submitted_without_user():
    pool = feed(text_update(VIMEO, VIMEO, kind="channel_post", chat_type="channel"))
    assert pool.calls[0]["chat_type"] == "channel"
    assert pool.calls[0]["user_id"] is None
    assert pool.calls[0]["chat_id"] == 111


def test_edited_channel_post_is_handled_like_an_edit(monkeypatch):
    raw = text_update(
        VIMEO, VIMEO, kind="edited_channel_post", chat_type="channel", age=30
    )
    assert feed(raw).calls[0]["url"] == VIMEO
    monkeypatch.setattr(config, "DUPLICATE_WINDOW_SECONDS", 10)
    assert feed(raw).calls == []


def test_without_duplicate_window_edits_have_no_age_limit(monkeypatch):
    monkeypatch.setattr(config, "DUPLICATE_WINDOW_SECONDS", 0)
    pool = feed(text_update(YT, YT, kind="edited_message", age=30 * 86400))
    assert [c["url"] for c in pool.calls] == [YT]


# ---------------------------------------------------------------------------
# Privacy of logs
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel"])
def test_messages_without_links_do_nothing_and_are_not_logged(
    caplog, telegram, chat_type
):
    kind = "channel_post" if chat_type == "channel" else "message"
    text = "ciao a tutti, il codice segreto è 1234"
    with caplog.at_level(logging.DEBUG):
        pool = feed(update(kind, text=text, chat_type=chat_type, chat_id=-5))

    assert pool.calls == [] and telegram["messages"] == []
    assert "segreto" not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("src.")]


def test_private_messages_without_links_get_a_hint_without_logging(caplog, telegram):
    with caplog.at_level(logging.DEBUG):
        pool = feed(update(text="ciao, il codice segreto è 1234"))

    assert pool.calls == []
    (hint,) = telegram["messages"]
    assert hint["text"].startswith("Mandami un link a un video o a un post")
    assert "segreto" not in caplog.text
    assert not [r for r in caplog.records if r.name.startswith("src.")]


def test_message_text_is_never_logged(caplog):
    text = f"password segreta 1234 {YT}"
    with caplog.at_level(logging.DEBUG):
        feed(text_update(text, YT, chat_id=555, message_id=99))

    assert "segreta" not in caplog.text
    info = [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]
    assert any("chat=555 message=99: 1 link(s)" in line for line in info)
    assert not any(YT in line for line in info)


def test_handler_errors_are_logged_not_raised(monkeypatch, caplog):
    def broken(text, entities=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(providers, "extract_urls", broken)
    with caplog.at_level(logging.ERROR, logger="src.handlers"):
        pool = feed(text_update(YT, YT))

    assert pool.calls == []
    assert "Error while handling update 1: RuntimeError" in caplog.text


def test_a_failing_link_check_does_not_drop_the_other_links(
    monkeypatch, caplog, telegram
):
    real_check = providers.check_link_async
    broken_url = "https://fb.watch/abcDEF123/"

    async def check(url, *, resolve=True):
        if url == broken_url:
            raise ValueError("Invalid IPv6 URL")
        return await real_check(url, resolve=resolve)

    monkeypatch.setattr(providers, "check_link_async", check)
    text = f"{YT} {broken_url}"
    with caplog.at_level(logging.ERROR, logger="src.handlers"):
        pool = feed(text_update(text, YT, broken_url))

    assert [c["url"] for c in pool.calls] == [YT]
    assert "Could not check a link of chat=111 message=7: ValueError" in caplog.text
    assert "Error while handling update" not in caplog.text
    # The failed link is answered like an unsupported one (no reaction: the
    # worker uses it for the accepted link); Facebook is not called unsupported.
    (reply,) = telegram["messages"]
    assert reply["text"].startswith("fb.watch: questo link non è")
    assert "Di Facebook posso scaricare solo" in reply["text"]
    assert SITES not in reply["text"]
    assert telegram["reactions"] == []


# ---------------------------------------------------------------------------
# /start, /help and the group welcome
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("command", ["/start", "/help", "/start ref123"])
def test_start_and_help_in_private(command, telegram):
    pool = feed(
        update(
            text=command, entities=[entity(command, command.split()[0], "bot_command")]
        )
    )

    assert pool.calls == []
    assert len(telegram["messages"]) == 1
    sent = telegram["messages"][0]
    assert sent["chat_id"] == 111 and sent["reply_to"] is None
    for part in (SITES, "Limiti", "Privacy", "Gruppi", "90 minuti"):
        assert part in sent["text"]


@pytest.mark.parametrize("chat_type", ["group", "supergroup"])
def test_help_in_groups_is_ignored(chat_type, telegram):
    feed(update(text="/help", chat_type=chat_type, chat_id=-7))
    assert telegram["messages"] == []


@pytest.mark.parametrize(
    ("chat_type", "old", "new", "bot_info", "hint"),
    [
        ("group", "left", "member", None, True),
        (
            "supergroup",
            "kicked",
            "member",
            {"can_read_all_group_messages": False},
            True,
        ),
        ("supergroup", "left", "member", {"can_read_all_group_messages": True}, False),
        ("group", "left", "administrator", None, False),
    ],
)
def test_welcome_when_added_to_a_group(telegram, chat_type, old, new, bot_info, hint):
    feed(member_update(chat_type, old, new), bot_info=bot_info)

    assert len(telegram["messages"]) == 1
    text = telegram["messages"][0]["text"]
    assert telegram["messages"][0]["chat_id"] == -100
    assert SITES in text
    assert ("amministratore del gruppo" in text) is hint


@pytest.mark.parametrize(
    ("chat_type", "old", "new"),
    [
        ("channel", "left", "administrator"),  # added to a channel
        ("private", "kicked", "member"),  # user unblocked the bot
        ("group", "member", "administrator"),  # promoted, already a member
        ("supergroup", "member", "left"),  # removed
    ],
)
def test_no_welcome_elsewhere(telegram, chat_type, old, new):
    feed(member_update(chat_type, old, new))
    assert telegram["messages"] == []


# ---------------------------------------------------------------------------
# Texts and policy helpers
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (5400, "90 minuti"),
        (3600, "1 ora"),
        (7200, "2 ore"),
        (86400, "1 giorno"),
        (60, "1 minuto"),
        (45, "45 secondi"),
        (1, "1 secondo"),
    ],
)
def test_duration_text(seconds, text):
    assert handlers.duration_text(seconds) == text


def test_rate_limits_text():
    limits = ((1, 10), (3, 60), (5, 3600), (20, 30 * 86400))
    assert handlers.rate_limits_text(limits) == (
        "1 link ogni 10 secondi, 3 al minuto, 5 all'ora e 20 ogni 30 giorni"
    )
    assert handlers.rate_limits_text([(2, 86400)]) == "2 link al giorno"
    assert handlers.rate_limits_text(()) is None


def test_unsupported_reply_text_orders_and_dedupes_reasons():
    reasons = [Rejection.UNSUPPORTED, Rejection.INVALID, Rejection.UNSUPPORTED]
    lines = handlers.unsupported_reply_text(reasons, "X").splitlines()
    assert lines == [
        "Link non valido: controlla di averlo copiato per intero.",
        "Questo sito non è supportato. Posso scaricare da X.",
    ]


def test_help_text_follows_the_configuration(monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ())
    monkeypatch.setattr(config, "DUPLICATE_WINDOW_SECONDS", 0)
    monkeypatch.setattr(config, "MAX_PENDING_PER_CHAT", 2)
    monkeypatch.setattr(config, "TELEGRAM_MAX_FILE_SIZE", 2000 * 1024 * 1024)
    monkeypatch.setattr(config, "MAX_DURATION_SECONDS", 0)
    monkeypatch.setattr(config, "KEEP_DOWNLOADED_FILES", True)
    text = handlers.help_text("YouTube")

    assert "Al massimo 2 link in lavorazione" in text
    assert "2000 MB" in text
    assert "ogni 10 secondi" not in text and "ripubblicato" not in text
    assert "video più lunghi" not in text
    assert "cancellati" not in text
    assert "Siti supportati: YouTube." in text


def test_help_privacy_lists_what_is_stored_per_link():
    privacy = handlers.help_text("YouTube").split("Privacy\n", 1)[1]
    # requests.user_id, original_message_id and chat_id (see src.worker).
    for stored in ("ID della chat", "del messaggio", "l'ID Telegram di chi"):
        assert stored in privacy


@pytest.mark.parametrize(
    ("policy", "chat_type", "expected"),
    [
        ("private", "private", True),
        ("private", "group", False),
        ("private", None, False),
        ("always", "channel", True),
        ("never", "private", False),
        ("ALWAYS", "group", True),
    ],
)
def test_should_reply_unsupported(monkeypatch, policy, chat_type, expected):
    monkeypatch.setattr(config, "UNSUPPORTED_LINK_REPLY", policy)
    assert handlers.should_reply_unsupported(chat_type) is expected


def test_allowed_updates_cover_every_registered_handler():
    dispatcher = create_dispatcher(FakePool())
    used = set(dispatcher.resolve_used_update_types())
    assert used == set(handlers.ALLOWED_UPDATES)


# ---------------------------------------------------------------------------
# Ordering: one chat's updates run in arrival order
# ---------------------------------------------------------------------------
def test_updates_of_a_chat_are_handled_in_arrival_order(monkeypatch):
    real_check = providers.check_link_async
    other_chat_done = []

    async def slow_first(url, *, resolve=True):
        if url == YT:  # the first message's link check is slow
            await asyncio.sleep(0.2)
        return await real_check(url, resolve=resolve)

    monkeypatch.setattr(providers, "check_link_async", slow_first)
    pool = FakePool()
    second = "https://www.youtube.com/watch?v=aaaaaaaaaaa"
    third = "https://www.youtube.com/watch?v=bbbbbbbbbbb"

    async def go():
        bot = Bot(TOKEN)
        dispatcher = create_dispatcher(pool)
        raws = [
            text_update(YT, YT, update_id=1, message_id=101),
            text_update(second, second, update_id=2, message_id=102),
            text_update(third, third, update_id=3, message_id=103),
        ]
        other = text_update(VIMEO, VIMEO, update_id=4, message_id=5, chat_id=222)

        async def handle(raw):
            parsed = Update.model_validate(raw, context={"bot": bot})
            await dispatcher.feed_update(bot, parsed)

        async def handle_other():
            await handle(other)
            other_chat_done.append(len(pool.calls))

        await asyncio.gather(*(handle(raw) for raw in raws), handle_other())

    asyncio.run(go())
    same_chat = [c["original_message_id"] for c in pool.calls if c["chat_id"] == 111]
    assert same_chat == [101, 102, 103]
    # another chat is not held up by the slow one
    assert other_chat_done == [1] or other_chat_done[0] < 4


# ---------------------------------------------------------------------------
# Round 2 intake: refusal texts, captions, commands, replies, hints, metrics
# ---------------------------------------------------------------------------
BOT_INFO = {
    "id": 123456789,
    "is_bot": True,
    "username": "t_bot",
    "can_read_all_group_messages": False,
}
SHORTS = "https://www.youtube.com/shorts/BGQWPY4IigY"


def group_text_update(text, *urls, chat_type="supergroup", **kwargs):
    return text_update(text, *urls, chat_id=-100, chat_type=chat_type, **kwargs)


def with_entities(raw, text, *parts):
    """Add ``(part, type)`` entities to a raw update's message."""
    msg = raw.get("message") or raw.get("channel_post")
    msg.setdefault("entities", [])
    msg["entities"] += [entity(text, part, etype) for part, etype in parts]
    return raw


def reply_update(text, target, *parts, chat_type="supergroup", **kwargs):
    """``text`` (with ``parts`` entities) sent as a reply to ``target``."""
    raw = update(text=text, chat_id=-100, chat_type=chat_type, message_id=50, **kwargs)
    with_entities(raw, text, *parts)
    raw["message"]["reply_to_message"] = target
    return raw


def link_message(text, *urls, message_id=40, user_id=77, chat_type="supergroup"):
    msg = message(
        text=text,
        entities=[entity(text, url) for url in urls] or None,
        chat_id=-100,
        chat_type=chat_type,
        message_id=message_id,
        user_id=user_id,
    )
    return msg


@pytest.mark.parametrize(
    ("url", "line"),
    [
        (
            "https://x.com/elonmusk",
            (
                "x.com: questo link non è un post. Di X (Twitter) posso scaricare "
                "solo i singoli post."
            ),
        ),
        (
            "https://www.reddit.com/r/videos/",
            (
                "reddit.com: questo link non è un post. Di Reddit posso scaricare "
                "solo i singoli post."
            ),
        ),
        (
            "https://www.instagram.com/stories/natgeo/3412345678901234567/",
            "instagram.com: le storie di Instagram non sono supportate.",
        ),
        (
            "https://www.facebook.com/stories/123456/",
            "facebook.com: le storie di Facebook non sono supportate.",
        ),
        (
            "https://www.facebook.com/photo/?fbid=123",
            (
                "facebook.com: questo link non è un singolo video o post. Di "
                "Facebook posso scaricare solo i singoli video e post."
            ),
        ),
    ],
)
def test_refused_pages_of_supported_sites_name_the_site(telegram, url, line):
    pool = feed(text_update(url, url))

    assert pool.calls == []
    (reply,) = telegram["messages"]
    assert reply["text"] == line
    assert SITES not in reply["text"]  # never "this site is not supported"
    assert telegram["reactions"] == [(111, 7, handlers.REJECT_REACTION)]


def test_tiktok_photo_posts_without_the_fallback(monkeypatch, telegram):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    url = "https://www.tiktok.com/@user/photo/7300000000000000000"
    pool = feed(text_update(url, url))

    assert pool.calls == []
    (reply,) = telegram["messages"]
    assert reply["text"] == (
        "tiktok.com: i post di foto di TikTok non sono supportati: posso inviare "
        "solo video."
    )


def test_tiktok_photo_posts_are_submitted_with_the_fallback(telegram):
    url = "https://www.tiktok.com/@user/photo/7300000000000000000"
    pool = feed(text_update(url, url))

    (call,) = pool.calls
    assert (call["provider"].key, call["provider"].site) == ("TikTok", "tiktok")
    assert call["provider"].normalized_url == (
        "https://tiktok.com/video/7300000000000000000"
    )
    assert telegram["messages"] == []


def test_unsupported_site_reply_lists_the_supported_sites(telegram):
    url = "https://www.example.com/article"
    feed(text_update(url, url))
    assert telegram["messages"][0]["text"] == (
        f"example.com: questo sito non è supportato. Posso scaricare da {SITES}."
    )


def test_refused_links_are_named_and_grouped(telegram):
    same_video = f"https://www.youtube.com/watch?v={YT_ID}"
    news = "https://www.example.com/news"
    channel = "https://www.youtube.com/@MrBeast"
    profiles = ("https://x.com/elonmusk", "https://x.com/someone")
    urls = (YT, same_video, news, channel, *profiles)
    text = f"{YT} {same_video} {news} {channel} {profiles[0]} e {profiles[1]}"
    pool = feed(text_update(text, *urls))

    assert [c["url"] for c in pool.calls] == [YT]  # same video once
    (reply,) = telegram["messages"]
    assert reply["text"].splitlines() == [
        (
            "youtube.com: questo è il link di un profilo, di un canale o di una "
            "playlist: mandami il link di un singolo video o post."
        ),
        f"example.com: questo sito non è supportato. Posso scaricare da {SITES}.",
        (
            "x.com: questo link non è un post. Di X (Twitter) posso scaricare solo "
            "i singoli post."
        ),
    ]
    assert telegram["reactions"] == []  # the worker reacts for the accepted link


def test_dead_tiktok_share_link_is_refused_not_accepted(
    monkeypatch, telegram, no_http_session
):
    async def home(session, url, timeout, rule):
        return 302, "https://www.tiktok.com/?_r=1"

    monkeypatch.setattr(providers, "_fetch_location", home)
    url = "https://vm.tiktok.com/ZMMLe39er/"
    pool = feed(text_update(url, url))

    assert pool.calls == []  # never 👀 then "non supportato"
    (reply,) = telegram["messages"]
    assert reply["text"] == (
        "tiktok.com: questo link di condivisione non porta a nessun contenuto: "
        "forse è scaduto o il contenuto è stato rimosso."
    )
    assert telegram["reactions"] == [(111, 7, handlers.REJECT_REACTION)]


def test_tiktok_share_link_is_submitted_as_the_full_link(
    monkeypatch, telegram, no_http_session
):
    video = "https://www.tiktok.com/@bostonalexandra/video/7662834246607785230"

    async def redirect(session, url, timeout, rule):
        return 301, f"{video}?_r=1&_t=ZS"

    monkeypatch.setattr(providers, "_fetch_location", redirect)
    share = "https://vt.tiktok.com/ZSbrDNf8r/"
    pool = feed(text_update(f"{share} {video}", share, video))

    # Both links are one video: the worker's dedupe sees the same key.
    keys = {c["provider"].normalized_url for c in pool.calls}
    assert keys == {"https://tiktok.com/video/7662834246607785230"}
    assert pool.calls[0]["url"] == video


# -- captions ---------------------------------------------------------------
@pytest.mark.parametrize(
    ("text", "parts", "description"),
    [
        ("@t_bot https://x.com/a/status/1", [("@t_bot", "mention")], None),
        (
            "/scarica@t_bot https://x.com/a/status/1",
            [("/scarica@t_bot", "bot_command")],
            None,
        ),
        ("@t_bot guarda https://x.com/a/status/1", [("@t_bot", "mention")], "guarda"),
        ("https://x.com/a/status/1 e poi https://x.com/a/status/2 e", [], None),
        (
            "guarda che video https://x.com/a/status/1",
            [],
            "guarda che video",
        ),
    ],
)
def test_bot_mentions_commands_and_connectives_are_not_captions(
    text, parts, description
):
    urls = [word for word in text.split() if word.startswith("https://")]
    raw = group_text_update(text, *urls)
    with_entities(raw, text, *parts)
    pool = feed(raw, bot_info=BOT_INFO)

    assert pool.calls, "the links are submitted"
    assert {c["description"] for c in pool.calls} == {description}


# -- automatic forwards ---------------------------------------------------------
def test_automatic_forwards_of_the_linked_channel_are_ignored(telegram, caplog):
    raw = group_text_update(YT, YT)
    msg = raw["message"]
    msg["is_automatic_forward"] = True
    msg["from"] = {"id": 777000, "is_bot": False, "first_name": "Telegram"}
    msg["sender_chat"] = {"id": -200, "type": "channel", "title": "Canale"}
    with caplog.at_level(logging.DEBUG, logger="src.handlers"):
        pool = feed(raw)

    assert pool.calls == [] and telegram["messages"] == []
    assert "Ignoring an automatic forward chat=-100" in caplog.text
    # The channel post itself is processed in the channel.
    post = text_update(YT, YT, kind="channel_post", chat_type="channel", chat_id=-200)
    assert [c["chat_id"] for c in feed(post).calls] == [-200]


# -- /help and /start in groups -------------------------------------------------
@pytest.mark.parametrize("command", ["/help@t_bot", "/start@t_bot", "/HELP@T_BOT"])
def test_help_addressed_to_the_bot_in_groups(telegram, command):
    raw = group_text_update(command)
    with_entities(raw, command, (command, "bot_command"))
    pool = feed(raw, bot_info=BOT_INFO)

    assert pool.calls == []
    (sent,) = telegram["messages"]
    assert sent["chat_id"] == -100 and sent["reply_to"] == 7
    assert "/scarica@t_bot" in sent["text"]
    assert "scrivimi /help in privato" in sent["text"].lower()
    assert "amministratore" in sent["text"]  # privacy mode on


def test_group_help_when_the_bot_sees_every_message(telegram):
    raw = group_text_update("/help@t_bot")
    info = {**BOT_INFO, "can_read_all_group_messages": True}
    feed(raw, bot_info=info)
    (sent,) = telegram["messages"]
    assert "amministratore" not in sent["text"]


@pytest.mark.parametrize("command", ["/help@other_bot", "/help", "/start"])
def test_group_commands_for_other_bots_are_ignored(telegram, command):
    feed(group_text_update(command), bot_info=BOT_INFO)
    assert telegram["messages"] == []


def test_commands_for_other_bots_are_ignored_even_with_links(telegram):
    text = f"/dl@other_bot {YT}"
    pool = feed(group_text_update(text, YT), bot_info=BOT_INFO)
    assert pool.calls == [] and telegram["messages"] == []


def test_help_with_the_bot_name_in_private(telegram):
    feed(update(text="/help@t_bot"), bot_info=BOT_INFO)
    (sent,) = telegram["messages"]
    assert "Siti supportati" in sent["text"]


@pytest.mark.parametrize(
    ("reads_all", "expected", "absent"),
    [
        (False, "solo se sono amministratore", "vedo tutti i link"),
        (True, "vedo tutti i link", "solo se sono amministratore"),
    ],
)
def test_private_help_groups_paragraph_follows_the_privacy_mode(
    telegram, reads_all, expected, absent
):
    info = {**BOT_INFO, "can_read_all_group_messages": reads_all}
    feed(update(text="/help"), bot_info=info)
    groups = telegram["messages"][0]["text"].split("Gruppi\n", 1)[1]
    groups = groups.split("\n\n", 1)[0]
    assert expected in groups and absent not in groups
    assert "/scarica@t_bot" in groups


# -- /scarica and mentions as replies --------------------------------------------
@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("/scarica@t_bot", [("/scarica@t_bot", "bot_command")]),
        ("/scarica", [("/scarica", "bot_command")]),
        ("@t_bot scarica questo", [("@t_bot", "mention")]),
    ],
)
def test_a_reply_asks_for_the_links_of_the_replied_message(telegram, text, parts):
    original = link_message(f"guarda {SHORTS} che ridere", SHORTS)
    pool = feed(reply_update(text, original, *parts), bot_info=BOT_INFO)

    (call,) = pool.calls
    assert call["url"] == SHORTS
    assert call["chat_id"] == -100
    # dedupe, reactions and replies target the original link message
    assert call["original_message_id"] == 40
    assert call["user_id"] == 77
    assert call["description"] == "guarda che ridere"
    assert telegram["messages"] == []


def test_a_reply_with_its_own_links_uses_them(telegram):
    original = link_message(SHORTS, SHORTS)
    text = f"/scarica@t_bot {YT}"
    raw = reply_update(text, original, ("/scarica@t_bot", "bot_command"), (YT, "url"))
    pool = feed(raw, bot_info=BOT_INFO)
    assert [(c["url"], c["original_message_id"]) for c in pool.calls] == [(YT, 50)]


def test_a_reply_to_an_unsupported_link_is_answered_in_groups(telegram):
    url = "https://www.example.com/article"
    original = link_message(url, url)
    raw = reply_update("/scarica@t_bot", original, ("/scarica@t_bot", "bot_command"))
    pool = feed(raw, bot_info=BOT_INFO)

    assert pool.calls == []
    (reply,) = telegram["messages"]
    assert reply["reply_to"] == 40
    assert reply["text"].startswith("example.com: questo sito non è supportato")
    assert telegram["reactions"] == [(-100, 40, handlers.REJECT_REACTION)]


@pytest.mark.parametrize(
    ("prefix", "etype"), [("@t_bot", "mention"), ("/scarica@t_bot", "bot_command")]
)
def test_links_sent_to_the_bot_in_groups_get_their_refusal(telegram, prefix, etype):
    url = "https://www.example.com/article"
    text = f"{prefix} {url}"
    raw = with_entities(group_text_update(text, url), text, (prefix, etype))
    feed(raw, bot_info=BOT_INFO)
    (reply,) = telegram["messages"]
    assert (reply["chat_id"], reply["reply_to"]) == (-100, 7)
    assert reply["text"].startswith("example.com: questo sito non è supportato")


def test_mentions_in_channels_do_not_post_refusals(telegram):
    url = "https://www.example.com/article"
    text = f"@t_bot {url}"
    raw = text_update(text, url, kind="channel_post", chat_type="channel")
    feed(with_entities(raw, text, ("@t_bot", "mention")), bot_info=BOT_INFO)
    assert telegram["messages"] == []


def test_the_never_policy_also_covers_replies(monkeypatch, telegram):
    monkeypatch.setattr(config, "UNSUPPORTED_LINK_REPLY", "never")
    url = "https://www.example.com/article"
    raw = reply_update("/scarica@t_bot", link_message(url, url))
    feed(raw, bot_info=BOT_INFO)
    assert telegram["messages"] == [] and telegram["reactions"] == []


def test_scarica_without_a_reply_explains_how_to_use_it(telegram):
    raw = group_text_update("/scarica@t_bot")
    feed(raw, bot_info=BOT_INFO)
    (sent,) = telegram["messages"]
    assert sent["reply_to"] == 7
    assert sent["text"].startswith("Rispondi con /scarica@t_bot a un messaggio")


def test_scarica_in_reply_to_a_message_without_links(telegram):
    original = link_message("ciao a tutti")
    pool = feed(reply_update("/scarica@t_bot", original), bot_info=BOT_INFO)
    assert pool.calls == []
    (sent,) = telegram["messages"]
    assert (sent["text"], sent["reply_to"]) == (
        "Il messaggio a cui hai risposto non contiene link.",
        50,
    )


def test_replies_that_do_not_ask_the_bot_are_ignored(telegram):
    original = link_message(SHORTS, SHORTS)
    pool = feed(reply_update("bellissimo", original), bot_info=BOT_INFO)
    assert pool.calls == [] and telegram["messages"] == []
    # A mention without a reply does nothing either.
    raw = group_text_update("@t_bot ciao")
    with_entities(raw, "@t_bot ciao", ("@t_bot", "mention"))
    assert feed(raw, bot_info=BOT_INFO).calls == []
    assert telegram["messages"] == []


def test_replies_to_the_bot_and_to_a_forum_topic_are_not_targets(telegram):
    own = link_message(SHORTS, SHORTS)
    own["from"] = {"id": BOT_INFO["id"], "is_bot": True, "first_name": "Bot"}
    raw = reply_update("@t_bot grazie", own, ("@t_bot", "mention"))
    assert feed(raw, bot_info=BOT_INFO).calls == []

    topic = message(chat_id=-100, chat_type="supergroup", message_id=3)
    topic["forum_topic_created"] = {"name": "Video", "icon_color": 7322096}
    raw = reply_update("@t_bot ciao", topic, ("@t_bot", "mention"))
    assert feed(raw, bot_info=BOT_INFO).calls == []
    assert telegram["messages"] == []


def test_edited_replies_are_not_processed(telegram):
    original = link_message(SHORTS, SHORTS)
    raw = reply_update("/scarica@t_bot", original)
    raw = {"update_id": 3, "edited_message": raw["message"]}
    raw["edited_message"]["edit_date"] = int(time.time())
    assert feed(raw, bot_info=BOT_INFO).calls == []


# -- private hint -----------------------------------------------------------------
def test_private_hint_is_sent_once_per_chat_in_ten_minutes(monkeypatch, telegram):
    feed(
        update(text="ciao", update_id=1, message_id=1),
        update(text="come stai?", update_id=2, message_id=2),
        update(text="ciao", update_id=3, message_id=3, chat_id=222),
    )
    hints = telegram["messages"]
    assert [m["chat_id"] for m in hints] == [111, 222]
    assert hints[0]["text"] == (
        "Mandami un link a un video o a un post (YouTube, TikTok, Instagram, …) "
        "e te lo rimando qui. /help per i dettagli."
    )
    assert handlers.HINT_INTERVAL_SECONDS == 600
    monkeypatch.setattr(handlers, "HINT_INTERVAL_SECONDS", 0)
    feed(update(text="ciao", update_id=4, message_id=4))
    assert len(telegram["messages"]) == 3


def test_private_hint_names_only_allowed_sites(monkeypatch, telegram):
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", ("vimeo",))
    feed(update(text="ciao"))
    assert "(Vimeo, …)" in telegram["messages"][0]["text"]
    assert "YouTube" not in telegram["messages"][0]["text"]


def _photo_update():
    raw = update()
    raw["message"]["photo"] = [
        {"file_id": "f", "file_unique_id": "u", "width": 90, "height": 90}
    ]
    return raw


@pytest.mark.parametrize(
    "raw",
    [
        update(text="/foo"),
        update(kind="edited_message", text="ciao"),
        _photo_update(),  # a photo without caption
    ],
)
def test_no_hint_for_commands_edits_and_media(telegram, raw):
    feed(raw)
    assert telegram["messages"] == []


# -- metrics and logs of refused links --------------------------------------------
def _sample(name, **labels):
    from prometheus_client import REGISTRY

    return REGISTRY.get_sample_value(name, labels) or 0.0


def test_refused_links_are_counted_and_logged_by_reason_and_site(caplog, telegram):
    received = "telegram_downloader_links_received_total"
    refused = "telegram_downloader_links_refused_total"
    before = {
        "received": _sample(received, site="other") + _sample(received, site="youtube"),
        "unsupported": _sample(refused, reason="unsupported", site="other"),
        "collection": _sample(refused, reason="collection", site="youtube"),
    }
    secret_path = "/video/segreto-1234"
    unsupported = f"https://www.example.com{secret_path}"
    collection = "https://www.youtube.com/@MrBeast"
    telegram_link = "https://t.me/somechannel/1"
    text = f"{unsupported} {collection} {telegram_link}"
    raw = group_text_update(text, unsupported, collection, telegram_link)
    with caplog.at_level(logging.INFO, logger="src.handlers"):
        pool = feed(raw)

    assert pool.calls == []
    received_now = _sample(received, site="other") + _sample(received, site="youtube")
    assert received_now == before["received"] + 2  # not the Telegram link
    assert (
        _sample(refused, reason="unsupported", site="other")
        == before["unsupported"] + 1
    )
    assert (
        _sample(refused, reason="collection", site="youtube")
        == before["collection"] + 1
    )
    lines = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
    assert (
        "Refused link chat=-100 message=7: reason=unsupported site=example.com "
        "host=example.com"
    ) in lines
    assert (
        "Refused link chat=-100 message=7: reason=collection site=youtube "
        "host=youtube.com"
    ) in lines
    assert secret_path not in caplog.text  # only the host, never the URL
