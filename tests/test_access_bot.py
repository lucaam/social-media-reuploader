"""Access control on Telegram (src/access_bot.py) through the real dispatcher.

Raw Bot API updates go through src.bot.create_dispatcher (access router first,
then the link handlers behind the gate); Telegram calls are recorded; the
outbox is run by a real AccessAgent against the recorded fakes.
"""

import asyncio
import time

import pytest
from aiogram import Bot
from aiogram.types import Update

from src import access, access_bot, config, db, handlers, providers, telegram_api
from src.access import ChatInfo, Person
from src.bot import create_dispatcher

TOKEN = "123456789:" + "B" * 35
BOT_ID = 123456789
YT = "https://youtu.be/dQw4w9WgXcQ"
SITES = "YouTube, TikTok e oltre 800 altri siti"
ADMIN_ID = 900
ALICE_ID = 101
GROUP_ID = -1001


class FakePool:
    def __init__(self):
        self.calls = []

    async def submit(self, chat_id, url, **kwargs):
        self.calls.append((chat_id, url))
        return type("Result", (), {"status": "queued", "request_id": 1})()


@pytest.fixture(scope="module", autouse=True)
def _warm_registry():
    providers.warm_up()


@pytest.fixture(autouse=True)
def settings(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    monkeypatch.setattr(config, "ACCESS_PRIVATE_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_PENDING_GROUPS", "stay")
    monkeypatch.setattr(config, "BOT_ADMIN_IDS", ())
    monkeypatch.setattr(config, "UNSUPPORTED_LINK_REPLY", "private")
    monkeypatch.setattr(providers, "supported_sites_text", lambda: SITES)
    db.init_db()
    access_bot._reset_for_tests()
    handlers._reset_for_tests()
    yield
    access_bot._reset_for_tests()
    handlers._reset_for_tests()


@pytest.fixture(autouse=True)
def tg(monkeypatch):
    """Recorded Telegram calls."""
    rec = {
        "sent": [],
        "edited": [],
        "left": [],
        "answers": [],
        "deleted": [],
        "commands": [],
        "next_id": 1000,
        "send_result": None,
        "leave_result": {"ok": True, "result": True},
    }

    async def send_message(token, chat_id, text, reply_to_message_id=None, **kw):
        rec["sent"].append(
            {
                "chat_id": chat_id,
                "text": text,
                "reply_to": reply_to_message_id,
                "markup": kw.get("reply_markup"),
            }
        )
        if rec["send_result"] is not None:
            return rec["send_result"]
        rec["next_id"] += 1
        return {"ok": True, "result": {"message_id": rec["next_id"]}}

    async def edit_message_text(token, chat_id, message_id, text, **kw):
        rec["edited"].append((chat_id, message_id, text, kw.get("reply_markup")))
        return {"ok": True, "result": True}

    async def leave_chat(token, chat_id):
        rec["left"].append(chat_id)
        return rec["leave_result"]

    async def answer_callback_query(token, query_id, text=None, **kw):
        rec["answers"].append((query_id, text, kw.get("show_alert")))
        return {"ok": True, "result": True}

    async def delete_message(token, chat_id, message_id):
        rec["deleted"].append((chat_id, message_id))
        return {"ok": True, "result": True}

    async def set_my_commands(token, commands, *, scope=None, **kw):
        rec["commands"].append(("set", scope, [c["command"] for c in commands]))
        return {"ok": True, "result": True}

    async def delete_my_commands(token, *, scope=None):
        rec["commands"].append(("delete", scope, None))
        return {"ok": True, "result": True}

    async def set_message_reaction(token, chat_id, message_id, emoji=None, **kw):
        return {"ok": True, "result": True}

    for name, fn in list(locals().items()):
        if callable(fn) and hasattr(telegram_api, name):
            monkeypatch.setattr(telegram_api, name, fn)
    return rec


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------
def user(user_id, first="Ada", username=None):
    data = {"id": user_id, "is_bot": False, "first_name": first}
    if username:
        data["username"] = username
    return data


def chat_json(chat_id, chat_type="private", title="Amici"):
    data = {"id": chat_id, "type": chat_type}
    if chat_type != "private":
        data["title"] = title
    return data


def msg_update(
    text,
    *,
    chat_id=ALICE_ID,
    chat_type="private",
    user_id=ALICE_ID,
    update_id=1,
    **extra,
):
    msg = {
        "message_id": 7,
        "date": int(time.time()),
        "chat": chat_json(chat_id, chat_type),
        "text": text,
    }
    if chat_type == "channel":
        msg["sender_chat"] = chat_json(chat_id, chat_type)
    else:
        msg["from"] = user(user_id, username="alice" if user_id == ALICE_ID else None)
    if "http" in text:
        start = text.index("http")
        end = text.find(" ", start)
        end = len(text) if end < 0 else end
        msg["entities"] = [{"type": "url", "offset": start, "length": end - start}]
    if text.startswith("/"):
        name = text.split()[0]
        msg.setdefault("entities", []).insert(
            0, {"type": "bot_command", "offset": 0, "length": len(name)}
        )
    msg.update(extra)
    kind = "channel_post" if chat_type == "channel" else "message"
    return {"update_id": update_id, kind: msg}


def member_update(
    *,
    adder=ALICE_ID,
    chat_id=GROUP_ID,
    chat_type="supergroup",
    old="left",
    new="member",
):
    bot_user = {"id": BOT_ID, "is_bot": True, "first_name": "Bot"}
    return {
        "update_id": 9,
        "my_chat_member": {
            "chat": chat_json(chat_id, chat_type),
            "from": user(adder, username="alice" if adder == ALICE_ID else None),
            "date": int(time.time()),
            "old_chat_member": {"status": old, "user": bot_user},
            "new_chat_member": {"status": new, "user": bot_user},
        },
    }


def callback_update(data, *, from_id=ADMIN_ID, message_id=55):
    return {
        "update_id": 11,
        "callback_query": {
            "id": "cb1",
            "from": user(from_id),
            "chat_instance": "x",
            "data": data,
            "message": {
                "message_id": message_id,
                "date": int(time.time()),
                "chat": chat_json(from_id),
                "text": "richiesta",
            },
        },
    }


def feed(*raw_updates, pool=None):
    pool = pool if pool is not None else FakePool()

    async def go():
        bot = Bot(TOKEN)
        agent = access_bot.AccessAgent(TOKEN)
        agent.bot_info = {"id": BOT_ID, "username": "smr_bot"}
        dispatcher = create_dispatcher(
            pool, bot_info={"id": BOT_ID, "username": "smr_bot"}, access_agent=agent
        )
        for raw in raw_updates:
            parsed = Update.model_validate(raw, context={"bot": bot})
            await dispatcher.feed_update(bot, parsed)

    asyncio.run(go())
    return pool


def run_outbox():
    async def go():
        agent = access_bot.AccessAgent(TOKEN)
        agent.bot_info = {"id": BOT_ID, "username": "smr_bot"}
        return await agent.run_once()

    return asyncio.run(go())


def texts(tg, chat_id=None):
    return [m["text"] for m in tg["sent"] if chat_id is None or m["chat_id"] == chat_id]


def make_admin(user_id=ADMIN_ID, auto=False):
    access.add_admin(user_id, actor="test", source="gui", auto_approve_groups=auto)
    run_outbox()  # the "you are an admin" message and the menu


# ---------------------------------------------------------------------------
# Private chats
# ---------------------------------------------------------------------------
def test_unknown_user_gets_a_request_and_the_link_is_not_downloaded(tg):
    pool = feed(msg_update(f"guarda {YT}"))
    assert pool.calls == []
    (reply,) = texts(tg, ALICE_ID)
    assert "accesso riservato" in reply and f"ID Telegram è {ALICE_ID}" in reply
    assert access.get_user(ALICE_ID)["status"] == "pending"
    # A second message within the throttle window gets no new reply.
    feed(msg_update(f"di nuovo {YT}", update_id=2))
    assert len(texts(tg, ALICE_ID)) == 1


def test_request_reaches_the_admins_with_buttons_and_is_approved(tg):
    make_admin()
    tg["sent"].clear()
    feed(msg_update(f"guarda {YT}"))
    run_outbox()
    (notice,) = [m for m in tg["sent"] if m["chat_id"] == ADMIN_ID]
    assert "Richiesta di accesso" in notice["text"] and "@alice" in notice["text"]
    buttons = notice["markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == [
        "acc:a:u:101",
        "acc:r:u:101",
        "acc:b:u:101",
    ]
    feed(callback_update("acc:a:u:101"))
    assert tg["answers"] == [("cb1", "✅ Approvato", None)]
    assert access.get_user(ALICE_ID)["status"] == "allowed"
    run_outbox()
    assert texts(tg, ALICE_ID)[-1].startswith("✅ Accesso approvato")
    (edited,) = tg["edited"]
    assert edited[0] == ADMIN_ID and "✅ Approvato da" in edited[2]
    pool = feed(msg_update(f"ora sì {YT}", update_id=3))
    assert pool.calls == [(ALICE_ID, YT)]


def test_only_admins_can_press_the_buttons(tg):
    feed(msg_update(f"guarda {YT}"))
    feed(callback_update("acc:a:u:101", from_id=ALICE_ID))
    assert tg["answers"] == [("cb1", access_bot.ADMIN_ONLY, True)]
    assert access.get_user(ALICE_ID)["status"] == "pending"


@pytest.mark.parametrize("data", ["acc:a:u:-5", "acc:x:u:5", "acc:a:c:5", "acc:a:u:"])
def test_malformed_buttons_change_nothing(tg, data):
    make_admin()
    feed(msg_update(f"guarda {YT}"))
    feed(callback_update(data))
    assert access.get_user(ALICE_ID)["status"] == "pending"
    assert tg["answers"] == [("cb1", None, None)]


def test_second_press_says_it_was_already_decided(tg):
    make_admin()
    feed(msg_update(f"guarda {YT}"))
    feed(callback_update("acc:r:u:101"))
    feed(callback_update("acc:r:u:101"))
    assert tg["answers"][-1][1] == "Già deciso: rifiutato"
    assert "❌ Rifiutato" in tg["edited"][-1][2]


def test_refused_user_is_told(tg):
    make_admin()
    feed(msg_update(f"guarda {YT}"))
    access.decide_user(ALICE_ID, "refuse", actor="gui")
    run_outbox()
    assert texts(tg, ALICE_ID)[-1] == access_bot.USER_REFUSED


def test_blocked_user_is_silent(tg):
    access.decide_user(ALICE_ID, "block", actor="gui")
    run_outbox()
    pool = feed(msg_update(f"guarda {YT}"))
    assert pool.calls == [] and texts(tg, ALICE_ID) == []


def test_closed_policy_tells_the_user_his_id(tg):
    access.set_policies(private="closed", actor="gui")
    feed(msg_update("/start"))
    (reply,) = texts(tg, ALICE_ID)
    assert f"ID Telegram: {ALICE_ID}" in reply


def test_start_of_an_authorised_user_gets_the_help(tg):
    access.decide_user(ALICE_ID, "allow", actor="gui")
    run_outbox()
    tg["sent"].clear()
    feed(msg_update("/start"))
    (help_text,) = texts(tg, ALICE_ID)
    assert help_text.startswith("Ciao! 👋 Mandami il link")
    assert "deve approvare ogni nuovo gruppo" in help_text
    assert "nome e username di chi chiede l'accesso" in help_text
    access.set_policies(groups="open", actor="gui")
    tg["sent"].clear()
    feed(msg_update("/help", update_id=2))
    assert "deve approvare" not in texts(tg, ALICE_ID)[0]


# ---------------------------------------------------------------------------
# Groups
# ---------------------------------------------------------------------------
def test_group_waits_ignores_messages_and_is_greeted_once_approved(tg):
    make_admin()
    tg["sent"].clear()
    feed(member_update())
    assert texts(tg, GROUP_ID) == [access_bot.GROUP_PENDING_STAY]
    pool = feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    assert pool.calls == []
    run_outbox()
    (notice,) = [m for m in tg["sent"] if m["chat_id"] == ADMIN_ID]
    assert "«Amici» (supergruppo, ID -1001)" in notice["text"]
    assert "Aggiunto da: Ada @alice (ID 101)" in notice["text"]
    feed(callback_update("acc:a:c:-1001"))
    run_outbox()
    assert texts(tg, GROUP_ID)[-1].startswith("Ciao! 👋 Grazie per avermi aggiunto")
    pool = feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    assert pool.calls == [(GROUP_ID, YT)]


def test_explicit_command_in_a_waiting_group_gets_one_notice(tg):
    feed(member_update())
    tg["sent"].clear()
    feed(msg_update("/help@smr_bot", chat_id=GROUP_ID, chat_type="supergroup"))
    feed(
        msg_update(
            "/help@smr_bot", chat_id=GROUP_ID, chat_type="supergroup", update_id=2
        )
    )
    assert texts(tg, GROUP_ID) == [access_bot.GROUP_STILL_PENDING]


def test_leave_mode_leaves_at_once(tg):
    access.set_policies(pending_groups="leave", actor="gui")
    feed(member_update())
    assert texts(tg, GROUP_ID) == [access_bot.GROUP_PENDING_LEAVE]
    assert tg["left"] == [GROUP_ID]
    assert access.get_chat(GROUP_ID)["is_member"] is False


def test_admins_only_policy_leaves_and_tells_the_admins(tg):
    make_admin()
    access.set_policies(groups="admins", actor="gui")
    tg["sent"].clear()
    feed(member_update())
    assert texts(tg, GROUP_ID) == [access_bot.GROUP_ADMINS_ONLY]
    assert tg["left"] == [GROUP_ID]
    run_outbox()
    (info,) = [m for m in tg["sent"] if m["chat_id"] == ADMIN_ID]
    assert "solo gli amministratori del bot" in info["text"]
    assert info["markup"]["inline_keyboard"][0][0]["callback_data"] == "acc:a:c:-1001"


def test_admin_with_auto_approve_is_welcomed(tg):
    make_admin(auto=True)
    tg["sent"].clear()
    feed(member_update(adder=ADMIN_ID))
    assert texts(tg, GROUP_ID)[0].startswith("Ciao! 👋 Grazie per avermi aggiunto")
    assert tg["left"] == []


def test_console_refusal_makes_the_bot_leave_and_tells_the_adder(tg):
    feed(member_update())
    access.decide_chat(GROUP_ID, "refuse", actor="admin@example.com")
    run_outbox()
    assert access_bot.GROUP_REFUSED in texts(tg, GROUP_ID)
    assert tg["left"] == [GROUP_ID]
    assert (
        texts(tg, ALICE_ID)[-1]
        == "La richiesta per il gruppo «Amici» (supergruppo, ID -1001) è stata rifiutata."
    )


def test_failed_leave_is_retried(tg):
    feed(member_update())
    access.decide_chat(GROUP_ID, "block", actor="gui")
    tg["leave_result"] = {"ok": False, "error_code": 500, "description": "Internal"}
    run_outbox()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT done_at, last_error, not_before FROM access_outbox"
            " WHERE kind = 'chat_decision'"
        ).fetchone()
    assert row["done_at"] is None and row["not_before"]


def test_unknown_group_message_creates_a_request(tg):
    pool = feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    assert pool.calls == []
    assert access.get_chat(GROUP_ID)["status"] == "pending"
    assert texts(tg, GROUP_ID) == [access_bot.GROUP_PENDING_STAY]


def test_unknown_channel_post_creates_a_request_without_posting(tg):
    pool = feed(msg_update(f"link {YT}", chat_id=-1002, chat_type="channel"))
    assert pool.calls == [] and tg["sent"] == []
    assert access.get_chat(-1002)["status"] == "pending"


def test_refused_group_messages_make_the_bot_leave(tg):
    access.decide_chat(GROUP_ID, "refuse", actor="gui")
    feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    assert tg["left"] == [GROUP_ID]


def test_blocked_user_in_an_allowed_group_is_ignored(tg):
    access.decide_chat(GROUP_ID, "allow", actor="gui")
    access.decide_user(ALICE_ID, "block", actor="gui")
    pool = feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    assert pool.calls == []


def test_supergroup_migration_keeps_the_approval(tg):
    access.decide_chat(-555, "allow", actor="gui")
    feed(msg_update("", chat_id=-555, chat_type="group", migrate_to_chat_id=-100555))
    pool = feed(msg_update(f"link {YT}", chat_id=-100555, chat_type="supergroup"))
    assert pool.calls == [(-100555, YT)]


def test_bot_removed_marks_the_chat(tg):
    access.decide_chat(GROUP_ID, "allow", actor="gui")
    feed(member_update(old="member", new="left"))
    assert access.get_chat(GROUP_ID)["is_member"] is False


# ---------------------------------------------------------------------------
# Pairing and admin commands
# ---------------------------------------------------------------------------
def test_pairing_code_from_the_console(tg):
    code = access.create_pairing(actor="gui")["code"]
    feed(msg_update(f"/abbina {code}"))
    assert tg["deleted"] == [(ALICE_ID, 7)]  # the code leaves the chat
    assert texts(tg, ALICE_ID) == [access_bot.PAIRING_OK]
    assert access.is_admin(ALICE_ID)
    run_outbox()
    (menu,) = tg["commands"]
    assert menu[0] == "set" and menu[1] == {"type": "chat", "chat_id": ALICE_ID}
    assert "richieste" in menu[2]
    # The pairing user is not told twice.
    assert texts(tg, ALICE_ID) == [access_bot.PAIRING_OK]


def test_wrong_pairing_codes_are_limited(tg):
    access.create_pairing(actor="gui")
    for n in range(access_bot.PAIRING_ATTEMPTS_PER_HOUR + 1):
        feed(msg_update("/abbina ZZZZ-ZZZZ", update_id=n + 1))
    replies = texts(tg, ALICE_ID)
    assert (
        replies[:-1] == [access_bot.PAIRING_BAD] * access_bot.PAIRING_ATTEMPTS_PER_HOUR
    )
    assert replies[-1] == access_bot.PAIRING_TOO_MANY
    assert not access.is_admin(ALICE_ID)


def test_admin_commands_are_only_for_admins(tg):
    access.decide_user(ALICE_ID, "allow", actor="gui")
    run_outbox()
    tg["sent"].clear()
    feed(msg_update("/autorizza 555"))
    assert texts(tg, ALICE_ID) == [access_bot.ADMIN_ONLY]
    assert access.get_user(555) is None


def admin_says(text, update_id=1):
    return msg_update(text, chat_id=ADMIN_ID, user_id=ADMIN_ID, update_id=update_id)


def test_admin_commands(tg):
    make_admin()
    tg["sent"].clear()
    feed(admin_says("/autorizza 555"))
    assert access.get_user(555)["status"] == "allowed"
    assert texts(tg, ADMIN_ID)[-1] == "✅ Approvato: ID 555."
    feed(admin_says("/blocca -1009"))
    assert access.get_chat(-1009)["status"] == "blocked"
    feed(admin_says("/criteri gruppi solo_admin"))
    assert access.policies()["groups"] == "admins"
    assert "solo_admin" in texts(tg, ADMIN_ID)[-1]
    feed(admin_says("/criteri attesa boh"))
    assert texts(tg, ADMIN_ID)[-1].startswith("Valori possibili")
    feed(admin_says("/promuovi 777 si"))
    assert access.is_admin(777) and access.get_user(777)["auto_approve_groups"]
    feed(admin_says("/autoapprova 777 no"))
    assert not access.get_user(777)["auto_approve_groups"]
    feed(admin_says("/rimuovi_admin 777"))
    assert not access.is_admin(777)
    feed(admin_says("/rimuovi_admin 777"))
    assert texts(tg, ADMIN_ID)[-1] == "Non è un amministratore del bot"
    feed(admin_says("/admin"))
    assert texts(tg, ADMIN_ID)[-1].startswith("🛡️ Amministrazione del bot")
    feed(admin_says("/utenti"))
    assert "ID 555" in texts(tg, ADMIN_ID)[-1]


def test_richieste_lists_the_waiting_requests_with_buttons(tg):
    make_admin()
    feed(msg_update(f"guarda {YT}"))
    feed(member_update())
    tg["sent"].clear()
    feed(admin_says("/richieste"))
    sent = [m for m in tg["sent"] if m["chat_id"] == ADMIN_ID]
    assert len(sent) == 2 and all(m["markup"] for m in sent)
    # Deciding edits those messages too.
    access.decide_user(ALICE_ID, "allow", actor="gui")
    run_outbox()
    assert any("Approvato" in e[2] for e in tg["edited"])


# ---------------------------------------------------------------------------
# Agent startup
# ---------------------------------------------------------------------------
def test_agent_startup_syncs_config_admins_and_sets_their_menu(monkeypatch, tg):
    monkeypatch.setattr(config, "BOT_ADMIN_IDS", (ADMIN_ID,))

    async def go():
        agent = access_bot.AccessAgent(TOKEN, poll_seconds=0.01)
        await agent.start()
        await asyncio.sleep(0.05)
        await agent.stop()

    asyncio.run(go())
    assert access.get_user(ADMIN_ID)["admin_source"] == "config"
    assert ("set", {"type": "chat", "chat_id": ADMIN_ID}) in [
        c[:2] for c in tg["commands"]
    ]


def test_agent_startup_warns_without_admins(caplog):
    async def go():
        agent = access_bot.AccessAgent(TOKEN, poll_seconds=0.01)
        await agent.start()
        await agent.stop()

    asyncio.run(go())
    assert "No administrator of the bot" in caplog.text


def test_open_policies_behave_like_before(monkeypatch, tg):
    access.set_policies(private="open", groups="open", actor="gui")
    pool = feed(msg_update(f"guarda {YT}"))
    assert pool.calls == [(ALICE_ID, YT)]
    feed(member_update())
    assert texts(tg, GROUP_ID)[0].startswith("Ciao! 👋 Grazie per avermi aggiunto")


def test_person_and_chat_info_from_telegram_objects():
    class U:
        id = 5
        is_bot = False
        username = "x" * 200
        first_name = "  Ada   Lovelace "
        last_name = None

    person = Person.of(U())
    assert person.first_name == "Ada Lovelace" and len(person.username) == 128
    U.is_bot = True
    assert Person.of(U()) is None
    assert Person.of(None) is None

    class C:
        id = -9
        type = "group"
        title = "T"
        username = None

    assert ChatInfo.of(C()) == ChatInfo(-9, "group", "T", None)


def test_supergroup_first_message_before_the_migration_notice(tg):
    """The new supergroup's first message may arrive before the notice."""
    access.decide_chat(-556, "allow", actor="gui")
    feed(msg_update(f"link {YT}", chat_id=-100556, chat_type="supergroup"))
    assert access.get_chat(-100556)["status"] == "pending"
    feed(
        msg_update(
            "", chat_id=-100556, chat_type="supergroup", migrate_from_chat_id=-556
        )
    )
    assert access.get_chat(-100556)["status"] == "allowed"
    pool = feed(
        msg_update(f"link {YT}", chat_id=-100556, chat_type="supergroup", update_id=3)
    )
    assert pool.calls == [(-100556, YT)]


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------
def test_service_messages_do_not_create_requests(tg):
    service = msg_update("", chat_id=GROUP_ID, chat_type="supergroup")
    service["message"].pop("text")
    service["message"]["new_chat_members"] = [user(BOT_ID)]
    service["message"]["new_chat_members"][0]["is_bot"] = True
    feed(service)
    assert access.get_chat(GROUP_ID) is None and tg["sent"] == []


def test_blocked_users_get_no_answer_to_commands(tg):
    access.decide_user(ALICE_ID, "block", actor="gui")
    access.create_pairing(actor="gui")
    feed(msg_update("/admin"), msg_update("/abbina AAAAA-AAAAA", update_id=2))
    assert texts(tg, ALICE_ID) == []


def test_admin_only_answer_is_throttled(tg):
    access.decide_user(ALICE_ID, "allow", actor="gui")
    run_outbox()
    tg["sent"].clear()
    feed(msg_update("/admin"), msg_update("/richieste", update_id=2))
    assert texts(tg, ALICE_ID) == [access_bot.ADMIN_ONLY]


def test_pairing_code_written_in_a_group_is_cancelled(tg):
    access.decide_chat(GROUP_ID, "allow", actor="gui")
    run_outbox()
    tg["sent"].clear()
    code = access.create_pairing(actor="gui")["code"]
    feed(
        msg_update(f"/abbina@smr_bot {code}", chat_id=GROUP_ID, chat_type="supergroup")
    )
    assert tg["deleted"] == [(GROUP_ID, 7)]
    assert texts(tg, GROUP_ID) == [access_bot.PAIRING_IN_GROUP]
    assert not access.pairing_status()["active"]
    assert not access.claim_pairing(Person(BOT_ID - 1), code)


def test_forwarded_admin_commands_are_not_run(tg):
    make_admin()
    forwarded = admin_says("/promuovi 777")
    forwarded["message"]["forward_origin"] = {
        "type": "hidden_user",
        "sender_user_name": "Qualcuno",
        "date": int(time.time()),
    }
    feed(forwarded)
    assert not access.is_admin(777)


def test_edited_message_of_an_unknown_user_creates_no_request(tg):
    update = msg_update(f"guarda {YT}")
    update["edited_message"] = update.pop("message")
    update["edited_message"]["edit_date"] = int(time.time())
    feed(update)
    assert access.get_user(ALICE_ID) is None and tg["sent"] == []


def test_request_retry_skips_the_admins_already_reached(tg):
    make_admin(ADMIN_ID)
    make_admin(ADMIN_ID + 1)
    tg["sent"].clear()
    feed(msg_update(f"guarda {YT}"))

    calls = {"n": 0}
    original = telegram_api.send_message

    async def flaky(token, chat_id, text, reply_to_message_id=None, **kw):
        if chat_id == ADMIN_ID + 1 and calls["n"] == 0:
            calls["n"] += 1
            return {"ok": False, "error_code": 502, "description": "Bad Gateway"}
        return await original(token, chat_id, text, reply_to_message_id, **kw)

    telegram_api.send_message = flaky
    try:
        run_outbox()
        with db.write() as conn:  # make the retry due now
            conn.execute("UPDATE access_outbox SET not_before = NULL")
        run_outbox()
    finally:
        telegram_api.send_message = original
    notices = [
        m
        for m in tg["sent"]
        if m["markup"] and m["chat_id"] in (ADMIN_ID, ADMIN_ID + 1)
    ]
    assert sorted(m["chat_id"] for m in notices) == [ADMIN_ID, ADMIN_ID + 1]


def test_auto_approval_after_a_request_edits_the_notice_without_a_second_welcome(tg):
    make_admin(auto=True)
    feed(msg_update(f"link {YT}", chat_id=GROUP_ID, chat_type="supergroup"))
    run_outbox()  # the request reaches the admin
    tg["sent"].clear()
    feed(member_update(adder=ADMIN_ID))
    run_outbox()
    welcomes = [t for t in texts(tg, GROUP_ID) if t.startswith("Ciao! 👋 Grazie")]
    assert len(welcomes) == 1
    assert any("✅ Approvato da" in e[2] for e in tg["edited"])


def test_approved_channel_does_not_tell_the_adder_to_add_it_again(tg):
    feed(member_update(chat_id=-1002, chat_type="channel"))
    access.decide_chat(-1002, "allow", actor="gui")
    run_outbox()
    assert texts(tg, ALICE_ID) == [] and tg["sent"] == []


def test_console_actor_is_not_shown_on_telegram():
    assert access_bot.actor_label("gui:oauth:mario@example.com") == "la console"
    assert access_bot.actor_label("gui:bearer") == "la console"
