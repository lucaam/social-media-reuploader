"""The bot's side of the access control (:mod:`src.access`).

* :class:`AccessGate`: inner middleware of the link and help handlers. A
  private message is served only for authorised users (an unknown user gets
  a request, sent to the admins); a group or channel message only in
  approved chats (the bot leaves refused and blocked chats).
* :func:`create_router`: handlers that run before the link handlers: the bot
  added to or removed from a chat, a group becoming a supergroup, the
  admins' buttons (callback queries ``acc:<verb>:<kind>:<id>``), the admin
  commands and ``/abbina <code>`` (pairing code from the GUI).
* :class:`AccessAgent`: runs the access outbox (decisions taken in the GUI
  or with the buttons): request messages to the admins, greeting or leaving
  a group, telling the user, editing the request messages once decided, the
  admins' command menus.

Every text is Italian and plain (no parse mode: names and titles are user
input). Telegram ids and names are logged only at INFO for decisions.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.filters import JOIN_TRANSITION, LEAVE_TRANSITION, ChatMemberUpdatedFilter
from aiogram.types import CallbackQuery, ChatMemberUpdated, Message, TelegramObject

from . import access, config, db, handlers, telegram_api
from .access import ChatInfo, GroupVerdict, JoinVerdict, Person, PrivateVerdict

logger = logging.getLogger(__name__)

__all__ = [
    "ADMIN_BOT_COMMANDS",
    "ADMIN_COMMANDS",
    "AccessAgent",
    "AccessGate",
    "create_router",
]

PRIVATE = "private"
GROUP_TYPES = frozenset({"group", "supergroup"})
ACCESS_CHAT_TYPES = frozenset({"group", "supergroup", "channel"})
CALLBACK_PREFIX = "acc"
PAIRING_COMMAND = "abbina"
# A user can try this many wrong pairing codes per hour (in memory).
PAIRING_ATTEMPTS_PER_HOUR = 5
# Replies to users and groups waiting or refused: at most one per chat in
# this many seconds (in memory).
NOTICE_INTERVAL_SECONDS = 600.0
LEAVE_RETRY_SECONDS = 600.0
_MAX_TRACKED = 4096
POLL_SECONDS = 2.0
LIST_LIMIT = 30
REQUESTS_LIMIT = 10

ADMIN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("admin", "Comandi da amministratore e stato degli accessi"),
    ("richieste", "Richieste di accesso in attesa"),
    ("utenti", "Utenti autorizzati, in attesa o bloccati"),
    ("gruppi", "Gruppi e canali e il loro stato"),
    ("autorizza", "Autorizza un utente o un gruppo: /autorizza <id>"),
    ("rifiuta", "Rifiuta un utente o un gruppo: /rifiuta <id>"),
    ("blocca", "Blocca un utente o un gruppo: /blocca <id>"),
    ("promuovi", "Nomina un amministratore: /promuovi <id>"),
    ("rimuovi_admin", "Toglie un amministratore: /rimuovi_admin <id>"),
    ("autoapprova", "Gruppi senza conferma: /autoapprova [<id>] si|no"),
    ("admins", "Amministratori del bot"),
    ("criteri", "Criteri di accesso: /criteri [privati|gruppi|attesa <valore>]"),
)
ADMIN_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    *handlers.BOT_COMMANDS,
    *ADMIN_COMMANDS,
)
_ADMIN_NAMES = frozenset(name for name, _text in ADMIN_COMMANDS)

# ---------------------------------------------------------------------------
# Texts
# ---------------------------------------------------------------------------
PRIVATE_REQUESTED = (
    "🔒 Questo bot è ad accesso riservato. Ho inviato la tua richiesta agli "
    "amministratori: ti scrivo appena viene approvata.\n"
    "Il tuo ID Telegram è {user_id}."
)
PRIVATE_PENDING = (
    "⏳ La tua richiesta di accesso è ancora in attesa di un amministratore del bot."
)
PRIVATE_REFUSED = (
    "La tua richiesta di accesso è stata rifiutata. Potrai chiederlo di nuovo "
    "più avanti."
)
PRIVATE_CLOSED = (
    "🔒 Questo bot è ad accesso riservato: lo possono usare solo gli utenti "
    "autorizzati da un amministratore. Se ne conosci uno, mandagli il tuo ID "
    "Telegram: {user_id}."
)
GROUP_PENDING_STAY = (
    "🔒 Prima che possa scaricare i link di questo gruppo, un amministratore "
    "del bot deve approvarlo: ho inviato la richiesta. Fino ad allora non "
    "leggo i messaggi del gruppo."
)
GROUP_PENDING_LEAVE = (
    "🔒 Questo bot è ad accesso riservato: ho chiesto a un amministratore del "
    "bot di approvare il gruppo ed esco. Quando sarà approvato potrete "
    "aggiungermi di nuovo."
)
GROUP_STILL_PENDING = (
    "⏳ Questo gruppo è in attesa dell'approvazione di un amministratore del bot."
)
GROUP_ADMINS_ONLY = (
    "🔒 Solo gli amministratori del bot possono aggiungermi ai gruppi: esco."
)
GROUP_REFUSED = (
    "Questo gruppo non è stato approvato da un amministratore del bot: esco."
)
GROUP_BLOCKED = "Non posso restare in questo gruppo: esco."
USER_APPROVED = (
    "✅ Accesso approvato: ora puoi mandarmi il link di un video o di un post. "
    "/help per i dettagli."
)
USER_REFUSED = "La tua richiesta di accesso al bot è stata rifiutata."
USER_REVOKED = "Non sei più autorizzato a usare questo bot."
ADDER_APPROVED = "✅ Il gruppo {chat} è stato approvato: ora puoi aggiungermi."
ADDER_REFUSED = "La richiesta per il gruppo {chat} è stata rifiutata."
ADMIN_ADDED = (
    "🛡️ Sei amministratore del bot: riceverai le richieste di accesso. "
    "/admin per i comandi."
)
ADMIN_REMOVED = "Non sei più amministratore del bot."
ADMIN_ONLY = "Comando riservato agli amministratori del bot."
PAIRING_OK = "✅ Ora sei amministratore del bot. /admin per i comandi."
PAIRING_BAD = "Codice non valido o scaduto."
PAIRING_USAGE = "Usa /abbina seguito dal codice mostrato nella console."
PAIRING_TOO_MANY = "Troppi tentativi: riprova più tardi."
PAIRING_IN_GROUP = (
    "Il codice di abbinamento va mandato al bot in una chat privata: l'ho "
    "annullato. Generane un altro dalla console."
)
NO_ADMINS_LOG = (
    "No administrator of the bot: access requests are only listed in the "
    "console (Autorizzazioni). Set BOT_ADMIN_IDS or name one from the console"
)

_POLICY_WORDS = {
    "private": {"aperto": "open", "approvazione": "approval", "chiuso": "closed"},
    "groups": {"aperto": "open", "approvazione": "approval", "solo_admin": "admins"},
    "pending_groups": {"resta": "stay", "esci": "leave"},
}
_POLICY_NAMES = {"privati": "private", "gruppi": "groups", "attesa": "pending_groups"}
_POLICY_LABELS = {
    "private": {
        "open": "aperto a tutti",
        "approval": "approvazione degli amministratori",
        "closed": "solo utenti autorizzati",
    },
    "groups": {
        "open": "chiunque può aggiungere il bot",
        "approval": "approvazione degli amministratori",
        "admins": "solo gli amministratori del bot",
    },
    "pending_groups": {
        "stay": "il bot resta e non legge i messaggi",
        "leave": "il bot esce finché non viene approvato",
    },
}
_STATUS_LABELS = {
    "none": "nessuna richiesta",
    "pending": "in attesa",
    "allowed": "autorizzato",
    "refused": "rifiutato",
    "blocked": "bloccato",
}
_OUTCOME = {
    "allowed": "✅ Approvato",
    "refused": "❌ Rifiutato",
    "blocked": "🚫 Bloccato",
}
_VERBS = {"a": "allow", "r": "refuse", "b": "block"}
_KINDS = {"u": "user", "c": "chat"}
_CALLBACK_RE = re.compile(r"^acc:([arb]):([uc]):(-?[0-9]{1,16})$")
_YES = frozenset({"si", "sì", "s", "yes", "y", "on", "true", "1"})
_NO = frozenset({"no", "n", "off", "false", "0"})


def keyboard(kind: str, subject_id: int) -> dict[str, Any]:
    """The Approve / Refuse / Block buttons of a request message."""
    letter = "u" if kind == "user" else "c"
    allow = "✅ Autorizza" if kind == "user" else "✅ Approva"
    return {
        "inline_keyboard": [
            [
                {"text": allow, "callback_data": f"acc:a:{letter}:{subject_id}"},
                {"text": "❌ Rifiuta", "callback_data": f"acc:r:{letter}:{subject_id}"},
                {"text": "🚫 Blocca", "callback_data": f"acc:b:{letter}:{subject_id}"},
            ]
        ]
    }


def actor_label(actor: str | None) -> str:
    """Who decided, for the admins: a Telegram admin, the console, a policy."""
    text = str(actor or "")
    if text.startswith("telegram:"):
        try:
            user_id = int(text.split(":", 1)[1])
        except ValueError:
            return text
        return access.user_label(access.get_user(user_id), user_id)
    if text.startswith("policy:"):
        return "criterio di accesso"
    if text in ("config", "migration"):
        return "configurazione"
    # Console users (e-mail addresses with OAuth) are not shown on Telegram.
    return "la console"


def request_text(kind: str, subject_id: int) -> str | None:
    """The request message for the admins (None: no longer waiting)."""
    if kind == "user":
        row = access.get_user(subject_id)
        if row is None or row["status"] != "pending":
            return None
        return f"🔔 Richiesta di accesso al bot\nUtente: {access.user_label(row)}"
    row = access.get_chat(subject_id)
    if row is None or row["status"] != "pending":
        return None
    lines = ["🔔 Richiesta di approvazione", access.chat_label(row)]
    adder = row.get("added_by")
    if adder:
        lines.append(
            "Aggiunto da: " + access.user_label(access.get_user(int(adder)), int(adder))
        )
    return "\n".join(lines)


def outcome_text(kind: str, subject_id: int, status: str, actor: str | None) -> str:
    if kind == "user":
        label = "Utente: " + access.user_label(access.get_user(subject_id), subject_id)
    else:
        label = access.chat_label(access.get_chat(subject_id), subject_id)
    verdict = _OUTCOME.get(status, status)
    return f"{label}\n{verdict} da {actor_label(actor)}"


def _message_id(result: Mapping[str, Any]) -> int | None:
    """The id of the message a sendMessage call created (None if unknown)."""
    sent = result.get("result")
    message_id = sent.get("message_id") if isinstance(sent, Mapping) else None
    return message_id if isinstance(message_id, int) else None


class _Throttle:
    """At most one action per key every ``interval`` seconds (in memory)."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self._seen: OrderedDict[Any, float] = OrderedDict()

    def allow(self, key: Any, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        last = self._seen.get(key)
        if last is not None and current - last < self.interval:
            return False
        self._seen[key] = current
        self._seen.move_to_end(key)
        while len(self._seen) > _MAX_TRACKED:
            self._seen.popitem(last=False)
        return True

    def clear(self) -> None:
        self._seen.clear()


_notices = _Throttle(NOTICE_INTERVAL_SECONDS)
_leaves = _Throttle(LEAVE_RETRY_SECONDS)


class _Attempts:
    """Wrong pairing codes per user in the last hour (in memory)."""

    def __init__(self) -> None:
        self._tries: OrderedDict[int, list[float]] = OrderedDict()

    def blocked(self, user_id: int, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        recent = [t for t in self._tries.get(user_id, []) if current - t < 3600]
        self._tries[user_id] = recent
        return len(recent) >= PAIRING_ATTEMPTS_PER_HOUR

    def fail(self, user_id: int, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        self._tries.setdefault(user_id, []).append(current)
        self._tries.move_to_end(user_id)
        while len(self._tries) > _MAX_TRACKED:
            self._tries.popitem(last=False)

    def clear(self) -> None:
        self._tries.clear()


_pairing_attempts = _Attempts()


def _reset_for_tests() -> None:
    _notices.clear()
    _leaves.clear()
    _pairing_attempts.clear()


# ---------------------------------------------------------------------------
# Telegram helpers
# ---------------------------------------------------------------------------
async def _say(
    token: str,
    chat_id: int,
    text: str,
    *,
    reply_to: int | None = None,
    reply_markup: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    result = await telegram_api.send_message(
        token, chat_id, text, reply_to_message_id=reply_to, reply_markup=reply_markup
    )
    if not result.get("ok"):
        logger.info(
            "Could not send an access message to chat=%s: %s",
            chat_id,
            telegram_api.redact(result.get("description"), token),
        )
    return result


async def _leave(token: str, chat: ChatInfo, text: str | None) -> bool:
    """Say ``text`` (not in channels) and leave the chat; True once left."""
    if text and chat.chat_type in GROUP_TYPES:
        await _say(token, chat.chat_id, text)
    result = await telegram_api.leave_chat(token, chat.chat_id)
    description = str(result.get("description") or "").lower()
    gone = "not a member" in description or "chat not found" in description
    if result.get("ok") or gone:
        await db.aio(access.on_bot_removed, chat.chat_id)
        logger.info("Left %s %s (access control)", chat.chat_type, chat.chat_id)
        return True
    logger.warning(
        "Could not leave %s %s: %s",
        chat.chat_type,
        chat.chat_id,
        telegram_api.redact(result.get("description"), token),
    )
    return False


def _welcome_text(
    bot_info: Mapping[str, Any] | None, sites: str, *, admin: bool
) -> str:
    reads_all = bool((bot_info or {}).get("can_read_all_group_messages"))
    username = (bot_info or {}).get("username")
    return handlers.welcome_text(
        sites,
        needs_admin_hint=not (admin or reads_all),
        bot_username=username if isinstance(username, str) else None,
    )


async def _sites() -> str:
    from . import providers

    return await asyncio.to_thread(providers.supported_sites_text)


def _wake(agent: Any) -> None:
    if agent is not None:
        with contextlib.suppress(Exception):
            agent.wake()


# ---------------------------------------------------------------------------
# The gate
# ---------------------------------------------------------------------------
def _explicit(message: Message, bot_info: Mapping[str, Any] | None) -> bool:
    """A command addressed to this bot, or a mention of it."""
    username = handlers._bot_username(bot_info)
    command = handlers._parse_command(message)
    if command is not None:
        return command.mention is not None and handlers._addressed_to_bot(
            command, username
        )
    return handlers._mentions_bot(message, username)


async def gate(
    message: Message,
    bot: Bot,
    *,
    edited: bool = False,
    agent: Any = None,
    bot_info: Mapping[str, Any] | None = None,
) -> bool:
    """Whether the bot may handle ``message`` (it answers or leaves if not).

    Only messages with a text or a caption are considered: service messages
    (members joining, the bot being added, pinned messages, ...) and media
    without a caption have nothing for the link handlers and must not create
    requests. An edited message never creates a request.
    """
    if message.text is None and message.caption is None:
        return False
    chat = message.chat
    token = bot.token
    if chat.type == PRIVATE:
        person = Person.of(message.from_user)
        if person is None:
            return False
        verdict = await db.aio(access.check_private, person, create=not edited)
        if verdict is PrivateVerdict.ALLOW:
            return True
        if edited or verdict is PrivateVerdict.BLOCKED:
            return False
        if verdict is PrivateVerdict.REQUESTED:
            _wake(agent)
            _notices.allow(("private", chat.id))
            await _say(token, chat.id, PRIVATE_REQUESTED.format(user_id=person.user_id))
            return False
        if not _notices.allow(("private", chat.id)):
            return False
        text = {
            PrivateVerdict.PENDING: PRIVATE_PENDING,
            PrivateVerdict.REFUSED: PRIVATE_REFUSED,
            PrivateVerdict.CLOSED: PRIVATE_CLOSED.format(user_id=person.user_id),
        }[verdict]
        await _say(token, chat.id, text)
        return False
    if chat.type not in ACCESS_CHAT_TYPES:
        return False
    info = ChatInfo.of(chat)
    sender = Person.of(message.from_user)
    sender_chat = getattr(message.sender_chat, "id", None)
    verdict = await db.aio(
        access.check_chat,
        info,
        sender,
        sender_chat_id=sender_chat if isinstance(sender_chat, int) else None,
    )
    if verdict is GroupVerdict.ALLOW:
        return True
    if verdict is GroupVerdict.IGNORE_USER:
        return False
    if verdict is GroupVerdict.REQUESTED:
        _wake(agent)
        if chat.type in GROUP_TYPES and _notices.allow(("chat", chat.id)):
            await _say(token, chat.id, GROUP_PENDING_STAY)
        return False
    if verdict is GroupVerdict.PENDING:
        if (
            not edited
            and chat.type in GROUP_TYPES
            and _explicit(message, bot_info)
            and _notices.allow(("chat", chat.id))
        ):
            await _say(token, chat.id, GROUP_STILL_PENDING, reply_to=message.message_id)
        return False
    # LEAVE: refused, blocked, or waiting with pending_groups=leave.
    if _leaves.allow(chat.id):
        row = await db.aio(access.get_chat, chat.id)
        status = (row or {}).get("status")
        text = {
            "pending": GROUP_PENDING_LEAVE,
            "refused": GROUP_REFUSED,
            "blocked": GROUP_BLOCKED,
        }.get(str(status), GROUP_BLOCKED)
        await _leave(token, info, text)
    return False


class AccessGate(BaseMiddleware):
    """Inner middleware: the handler runs only when :func:`gate` allows it."""

    def __init__(self, *, edited: bool = False) -> None:
        self.edited = edited

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if not isinstance(event, Message):
            return await handler(event, data)
        bot = data.get("bot")
        if bot is None:
            return None
        allowed = await gate(
            event,
            bot,
            edited=self.edited,
            agent=data.get("access_agent"),
            bot_info=data.get("bot_info"),
        )
        if not allowed:
            return None
        return await handler(event, data)


# ---------------------------------------------------------------------------
# Handlers that run before the link handlers
# ---------------------------------------------------------------------------
async def on_bot_added(
    event: ChatMemberUpdated,
    bot: Bot,
    bot_info: dict[str, Any] | None = None,
    access_agent: Any = None,
) -> None:
    """The bot joined a group or channel: greet it, ask the admins or leave."""
    info = ChatInfo.of(event.chat)
    adder = Person.of(event.from_user)
    verdict = await db.aio(access.on_bot_added, info, adder)
    _wake(access_agent)
    logger.info(
        "Added to %s chat=%s: %s", event.chat.type, event.chat.id, verdict.value
    )
    token = bot.token
    is_group = event.chat.type in GROUP_TYPES
    if verdict is JoinVerdict.WELCOME:
        if is_group:
            admin = event.new_chat_member.status in ("administrator", "creator")
            await _say(
                token,
                info.chat_id,
                _welcome_text(bot_info, await _sites(), admin=admin),
            )
        return
    if verdict is JoinVerdict.PENDING_STAY:
        if is_group:
            await _say(token, info.chat_id, GROUP_PENDING_STAY)
        return
    text = {
        JoinVerdict.PENDING_LEAVE: GROUP_PENDING_LEAVE,
        JoinVerdict.ADMINS_ONLY: GROUP_ADMINS_ONLY,
        JoinVerdict.REFUSED: GROUP_REFUSED,
        JoinVerdict.BLOCKED: GROUP_BLOCKED,
    }[verdict]
    await _leave(token, info, text)


async def on_bot_removed(event: ChatMemberUpdated) -> None:
    await db.aio(access.on_bot_removed, event.chat.id)
    logger.info("Removed from %s chat=%s", event.chat.type, event.chat.id)


async def on_migration(message: Message) -> None:
    """A group became a supergroup: the new chat id inherits the status."""
    if message.migrate_to_chat_id:
        await db.aio(access.migrate_chat, message.chat.id, message.migrate_to_chat_id)
    elif message.migrate_from_chat_id:
        await db.aio(access.migrate_chat, message.migrate_from_chat_id, message.chat.id)


def _command_args(message: Message) -> list[str]:
    text = message.text or ""
    return text.split()[1:]


def _forwarded(message: Message) -> bool:
    return getattr(message, "forward_origin", None) is not None


async def _blocked(person: Person) -> bool:
    row = await db.aio(access.get_user, person.user_id)
    return bool(row and row["status"] == "blocked" and not row["is_admin"])


async def is_pairing_command(
    message: Message, bot_info: dict[str, Any] | None = None
) -> bool:
    """``/abbina`` written by a user (in any chat: in a group the code is
    cancelled, it was exposed)."""
    if _forwarded(message) or message.chat.type == "channel":
        return False
    command = handlers._parse_command(message)
    return (
        command is not None
        and command.name == PAIRING_COMMAND
        and handlers._addressed_to_bot(command, handlers._bot_username(bot_info))
    )


async def on_pairing(message: Message, bot: Bot, access_agent: Any = None) -> None:
    """``/abbina <code>``: become an administrator with the GUI's code."""
    person = Person.of(message.from_user)
    if person is None:
        return
    token = bot.token
    args = _command_args(message)
    # The code must not stay in the chat history.
    with contextlib.suppress(Exception):
        await telegram_api.delete_message(token, message.chat.id, message.message_id)
    if message.chat.type != PRIVATE:
        if args and await db.aio(
            access.cancel_pairing, actor=f"telegram:{person.user_id}"
        ):
            logger.warning("Pairing code sent in chat %s: cancelled", message.chat.id)
            await _say(token, message.chat.id, PAIRING_IN_GROUP)
        return
    if await _blocked(person):
        return
    if not args:
        await _say(token, message.chat.id, PAIRING_USAGE)
        return
    if _pairing_attempts.blocked(person.user_id):
        await _say(token, message.chat.id, PAIRING_TOO_MANY)
        return
    ok = await db.aio(access.claim_pairing, person, " ".join(args))
    if not ok:
        _pairing_attempts.fail(person.user_id)
        logger.warning("Wrong or expired pairing code from user %s", person.user_id)
        await _say(token, message.chat.id, PAIRING_BAD)
        return
    _wake(access_agent)
    await _say(token, message.chat.id, PAIRING_OK)


async def is_admin_command(
    message: Message, bot_info: dict[str, Any] | None = None
) -> bool:
    if message.chat.type != PRIVATE or _forwarded(message):
        return False
    command = handlers._parse_command(message)
    return (
        command is not None
        and command.name in _ADMIN_NAMES
        and handlers._addressed_to_bot(command, handlers._bot_username(bot_info))
    )


def _parse_id(text: str) -> int | None:
    try:
        value = int(text)
    except ValueError:
        return None
    return value if value != 0 and abs(value) < 2**53 else None


def _yes_no(text: str) -> bool | None:
    word = text.strip().lower()
    if word in _YES:
        return True
    if word in _NO:
        return False
    return None


def _policies_text(pol: Mapping[str, Any]) -> str:
    lines = ["Criteri di accesso:"]
    names = {"private": "privati", "groups": "gruppi", "pending_groups": "attesa"}
    for name, word in names.items():
        value = pol[name]
        italian = next(
            (it for it, en in _POLICY_WORDS[name].items() if en == value), value
        )
        source = "" if pol["sources"][name] == "database" else " (predefinito)"
        lines.append(
            f"• {word}: {italian} — {_POLICY_LABELS[name].get(value, value)}{source}"
        )
    lines.append(
        "Per cambiarli: /criteri privati aperto|approvazione|chiuso, "
        "/criteri gruppi aperto|approvazione|solo_admin, /criteri attesa resta|esci "
        "(predefinito per tornare alla configurazione)."
    )
    return "\n".join(lines)


def _admin_help(summary: Mapping[str, Any], pol: Mapping[str, Any]) -> str:
    lines = [
        "🛡️ Amministrazione del bot",
        (
            f"Richieste in attesa: {summary['pending']} · amministratori: "
            f"{summary['admins']}"
        ),
        "",
        _policies_text(pol),
        "",
        "Comandi:",
    ]
    lines += [f"/{name} — {text}" for name, text in ADMIN_COMMANDS]
    lines.append(
        "Gli ID positivi sono utenti, quelli negativi gruppi e canali "
        "(li trovi in /richieste, /utenti e /gruppi)."
    )
    return "\n".join(lines)


def _user_line(row: Mapping[str, Any]) -> str:
    extra = ""
    if row.get("is_admin"):
        extra = " · amministratore" + (
            " (gruppi senza conferma)" if row.get("auto_approve_groups") else ""
        )
    status = _STATUS_LABELS.get(str(row.get("status")), str(row.get("status")))
    return f"• {access.user_label(row)} — {status}{extra}"


def _chat_line(row: Mapping[str, Any]) -> str:
    status = _STATUS_LABELS.get(str(row.get("status")), str(row.get("status")))
    member = "" if row.get("is_member") else " · il bot non è nel gruppo"
    return f"• {access.chat_label(row)} — {status}{member}"


async def _admin_reply(
    token: str,
    chat_id: int,
    text: str,
    *,
    reply_markup: Mapping[str, Any] | None = None,
) -> None:
    await _say(token, chat_id, text, reply_markup=reply_markup)


async def _decide(
    subject_id: int, decision: str, actor: str
) -> tuple[str, dict[str, Any]]:
    """Decide on a user (positive id) or chat (negative id)."""
    if subject_id > 0:
        result = await db.aio(access.decide_user, subject_id, decision, actor=actor)
        return "user", result
    result = await db.aio(access.decide_chat, subject_id, decision, actor=actor)
    return "chat", result


async def on_admin_command(
    message: Message,
    bot: Bot,
    access_agent: Any = None,
) -> None:
    person = Person.of(message.from_user)
    token = bot.token
    chat_id = message.chat.id
    if person is None:
        return
    if not await db.aio(access.is_admin, person.user_id):
        if not await _blocked(person) and _notices.allow(("admin-only", chat_id)):
            await _say(token, chat_id, ADMIN_ONLY)
        return
    command = handlers._parse_command(message)
    assert command is not None
    name = command.name
    args = _command_args(message)
    actor = f"telegram:{person.user_id}"
    logger.info("Admin command /%s from user %s", name, person.user_id)
    try:
        if name == "admin":
            summary = await db.aio(access.counts)
            pol = await db.aio(access.policies)
            await _admin_reply(token, chat_id, _admin_help(summary, pol))
        elif name == "richieste":
            await _list_requests(token, chat_id)
        elif name == "utenti":
            status = _status_arg(args)
            page = await db.aio(
                access.list_users, status=status, admins=None, limit=LIST_LIMIT
            )
            await _send_list(token, chat_id, "Utenti", page, _user_line)
        elif name == "admins":
            page = await db.aio(access.list_users, admins=True, limit=LIST_LIMIT)
            await _send_list(token, chat_id, "Amministratori", page, _user_line)
        elif name == "gruppi":
            status = _status_arg(args)
            page = await db.aio(access.list_chats, status=status, limit=LIST_LIMIT)
            await _send_list(token, chat_id, "Gruppi e canali", page, _chat_line)
        elif name in ("autorizza", "rifiuta", "blocca"):
            subject = _parse_id(args[0]) if args else None
            if subject is None:
                await _admin_reply(token, chat_id, f"Usa /{name} <id>.")
                return
            decision = {"autorizza": "allow", "rifiuta": "refuse", "blocca": "block"}[
                name
            ]
            kind, result = await _decide(subject, decision, actor)
            _wake(access_agent)
            key = "user" if kind == "user" else "chat"
            row = result[key]
            label = access.user_label(row) if kind == "user" else access.chat_label(row)
            if not result["changed"]:
                status = _STATUS_LABELS.get(str(row.get("status")), "")
                await _admin_reply(token, chat_id, f"{label}: già {status}.")
            else:
                outcome = _OUTCOME[str(row["status"])]
                await _admin_reply(token, chat_id, f"{outcome}: {label}.")
        elif name == "promuovi":
            subject = _parse_id(args[0]) if args else None
            if subject is None or subject < 0:
                await _admin_reply(token, chat_id, "Usa /promuovi <id utente> [si|no].")
                return
            auto = _yes_no(args[1]) if len(args) > 1 else None
            row = await db.aio(
                access.add_admin,
                subject,
                actor=actor,
                source="bot",
                auto_approve_groups=auto,
            )
            _wake(access_agent)
            await _admin_reply(
                token,
                chat_id,
                f"🛡️ {access.user_label(row)} è amministratore del bot"
                + (
                    " e aggiunge il bot ai gruppi senza conferma."
                    if row.get("auto_approve_groups")
                    else ": i gruppi che aggiunge richiedono una conferma."
                ),
            )
        elif name == "rimuovi_admin":
            subject = _parse_id(args[0]) if args else None
            if subject is None or subject < 0:
                await _admin_reply(token, chat_id, "Usa /rimuovi_admin <id utente>.")
                return
            row = await db.aio(access.remove_admin, subject, actor=actor)
            _wake(access_agent)
            await _admin_reply(
                token,
                chat_id,
                f"{access.user_label(row)} non è più amministratore del bot.",
            )
        elif name == "autoapprova":
            target, value = person.user_id, None
            if len(args) == 1:
                value = _yes_no(args[0])
            elif len(args) >= 2:
                parsed = _parse_id(args[0])
                target = parsed if parsed and parsed > 0 else 0
                value = _yes_no(args[1])
            if not target or value is None:
                await _admin_reply(token, chat_id, "Usa /autoapprova [<id>] si|no.")
                return
            row = await db.aio(access.set_auto_approve, target, value, actor=actor)
            await _admin_reply(
                token,
                chat_id,
                f"{access.user_label(row)}: "
                + (
                    "i gruppi a cui aggiunge il bot sono approvati subito."
                    if value
                    else "i gruppi a cui aggiunge il bot richiedono una conferma."
                ),
            )
        elif name == "criteri":
            await _policy_command(token, chat_id, args, actor)
    except access.AccessError as exc:
        await _admin_reply(token, chat_id, str(exc))


def _status_arg(args: Sequence[str]) -> str | None:
    if not args:
        return None
    word = args[0].lower()
    mapping = {
        "attesa": "pending",
        "autorizzati": "allowed",
        "rifiutati": "refused",
        "bloccati": "blocked",
    }
    return mapping.get(word, word if word in access.CHAT_STATUSES else None)


async def _send_list(
    token: str,
    chat_id: int,
    title: str,
    page: Mapping[str, Any],
    line: Callable[[Mapping[str, Any]], str],
) -> None:
    items = page["items"]
    if not items:
        await _admin_reply(token, chat_id, f"{title}: nessuno.")
        return
    lines = [f"{title} ({page['total']}):", *(line(item) for item in items)]
    if page["total"] > len(items):
        lines.append(f"… e altri {page['total'] - len(items)}: vedi la console.")
    await _admin_reply(token, chat_id, "\n".join(lines))


async def _list_requests(token: str, chat_id: int) -> None:
    waiting = await db.aio(access.pending)
    items = [("user", row["user_id"]) for row in waiting["users"]] + [
        ("chat", row["chat_id"]) for row in waiting["chats"]
    ]
    if not items:
        await _admin_reply(token, chat_id, "Nessuna richiesta in attesa.")
        return
    for kind, subject_id in items[:REQUESTS_LIMIT]:
        text = await db.aio(request_text, kind, int(subject_id))
        if text is None:
            continue
        result = await _say(
            token, chat_id, text, reply_markup=keyboard(kind, int(subject_id))
        )
        message_id = _message_id(result)
        if result.get("ok") and isinstance(message_id, int):
            await db.aio(access.add_notice, kind, int(subject_id), chat_id, message_id)
    if len(items) > REQUESTS_LIMIT:
        await _admin_reply(
            token,
            chat_id,
            f"Altre {len(items) - REQUESTS_LIMIT} richieste in attesa: vedi la console.",
        )


async def _policy_command(
    token: str, chat_id: int, args: Sequence[str], actor: str
) -> None:
    if not args:
        pol = await db.aio(access.policies)
        await _admin_reply(token, chat_id, _policies_text(pol))
        return
    name = _POLICY_NAMES.get(args[0].lower())
    if name is None or len(args) < 2:
        await _admin_reply(
            token, chat_id, "Usa /criteri privati|gruppi|attesa <valore>."
        )
        return
    word = args[1].lower()
    value = (
        "default"
        if word in ("predefinito", "default")
        else _POLICY_WORDS[name].get(word)
    )
    if value is None:
        choices = ", ".join([*_POLICY_WORDS[name], "predefinito"])
        await _admin_reply(token, chat_id, f"Valori possibili: {choices}.")
        return
    pol = await db.aio(access.set_policies, **{name: value}, actor=actor)
    await _admin_reply(token, chat_id, _policies_text(pol))


async def on_callback(query: CallbackQuery, bot: Bot, access_agent: Any = None) -> None:
    """An admin pressed Approve / Refuse / Block on a request message."""
    token = bot.token
    match = _CALLBACK_RE.match(query.data or "")
    if match is None:
        await telegram_api.answer_callback_query(token, query.id)
        return
    person = Person.of(query.from_user)
    if person is None or not await db.aio(access.is_admin, person.user_id):
        await telegram_api.answer_callback_query(
            token, query.id, ADMIN_ONLY, show_alert=True
        )
        return
    verb, kind_letter, raw_id = match.groups()
    kind = _KINDS[kind_letter]
    subject_id = int(raw_id)
    if (kind == "user") != (subject_id > 0):
        await telegram_api.answer_callback_query(token, query.id)
        return
    actor = f"telegram:{person.user_id}"
    try:
        _kind, result = await _decide(subject_id, _VERBS[verb], actor)
    except access.AccessError as exc:
        await telegram_api.answer_callback_query(
            token, query.id, str(exc), show_alert=True
        )
        return
    _wake(access_agent)
    row = result["user" if kind == "user" else "chat"]
    status = str(row.get("status"))
    if result["changed"]:
        await telegram_api.answer_callback_query(token, query.id, _OUTCOME[status])
        return
    await telegram_api.answer_callback_query(
        token, query.id, f"Già deciso: {_STATUS_LABELS.get(status, status)}"
    )
    # Nothing to run in the outbox: update this message now.
    message = query.message
    if isinstance(message, Message):
        text = await db.aio(
            outcome_text, kind, subject_id, status, row.get("decided_by")
        )
        await telegram_api.edit_message_text(
            token, message.chat.id, message.message_id, text
        )


def create_router() -> Router:
    """The access handlers (include it before the link handlers' router)."""
    router = Router(name="access-control")
    router.message.register(on_migration, F.migrate_to_chat_id | F.migrate_from_chat_id)
    router.message.register(on_pairing, is_pairing_command)
    router.message.register(on_admin_command, is_admin_command)
    router.callback_query.register(
        on_callback, F.data.startswith(f"{CALLBACK_PREFIX}:")
    )
    router.my_chat_member.register(
        on_bot_added,
        ChatMemberUpdatedFilter(JOIN_TRANSITION),
        F.chat.type.in_(ACCESS_CHAT_TYPES),
    )
    router.my_chat_member.register(
        on_bot_removed,
        ChatMemberUpdatedFilter(LEAVE_TRANSITION),
        F.chat.type.in_(ACCESS_CHAT_TYPES),
    )
    return router


# ---------------------------------------------------------------------------
# The outbox runner
# ---------------------------------------------------------------------------
class _Retry(Exception):
    """A Telegram call failed for a reason that may go away (retry later)."""


def _check(result: Mapping[str, Any]) -> bool:
    """True when ok; False for a final refusal; :class:`_Retry` otherwise."""
    if result.get("ok"):
        return True
    code = result.get("error_code")
    if code in (400, 403):
        return False
    raise _Retry(str(result.get("description") or code or "network error"))


class AccessAgent:
    """Runs the access outbox in the bot process (see module doc)."""

    def __init__(self, token: str, *, poll_seconds: float = POLL_SECONDS) -> None:
        self.token = token
        self.poll_seconds = poll_seconds
        self.bot_info: dict[str, Any] | None = None
        self._wake: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._last_prune = 0.0

    def wake(self) -> None:
        if self._wake is not None:
            self._wake.set()

    async def start(self) -> None:
        """Sync ``BOT_ADMIN_IDS`` (before any update is handled), then run the
        outbox in the background (the admins' menus first)."""
        if self._task is not None:
            return
        self._wake = asyncio.Event()
        admins = await self._sync_admins()
        self._task = asyncio.get_running_loop().create_task(
            self._loop(admins), name="access-outbox"
        )

    async def stop(self) -> None:
        self._stopping = True
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await task

    async def _sync_admins(self) -> list[int]:
        try:
            await db.aio(access.sync_config_admins, config.BOT_ADMIN_IDS)
            admins = await db.aio(access.admin_ids)
            pol = await db.aio(access.policies)
        except Exception:
            logger.warning("Cannot read the administrators of the bot", exc_info=True)
            return []
        if not admins:
            logger.warning(NO_ADMINS_LOG)
        logger.info(
            "Access control: private %s, groups %s, waiting groups %s, %d admin(s)",
            pol["private"],
            pol["groups"],
            pol["pending_groups"],
            len(admins),
        )
        return admins

    async def _loop(self, admins: Sequence[int] = ()) -> None:
        event = self._wake
        assert event is not None
        for user_id in admins:
            if self._stopping:
                return
            with contextlib.suppress(Exception):
                await self._admin_menu(user_id, admin=True)
        while not self._stopping:
            event.clear()
            try:
                await self.run_once()
            except Exception:  # task boundary: keep running
                logger.exception("Access outbox error")
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self.poll_seconds):
                    await event.wait()

    async def run_once(self) -> int:
        """Run the due outbox rows; how many were handled."""
        rows = await db.aio(access.claim_outbox)
        for row in rows:
            error: str | None = None
            try:
                await self._run(row["kind"], row["payload"])
            except _Retry as exc:
                error = str(exc)[:300]
            except Exception as exc:
                logger.exception(
                    "Access outbox row %s (%s) failed", row["id"], row["kind"]
                )
                error = type(exc).__name__
            await db.aio(
                access.finish_outbox, row["id"], error=error, attempts=row["attempts"]
            )
        now = time.monotonic()
        if now - self._last_prune > 3600:
            self._last_prune = now
            with contextlib.suppress(Exception):
                await db.aio(access.prune_outbox)
        return len(rows)

    async def _run(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind == access.OUTBOX_NOTIFY:
            await self._notify(str(payload.get("subject")), int(payload["id"]))
        elif kind == access.OUTBOX_INFO:
            await self._info(payload)
        elif kind == access.OUTBOX_CHAT:
            await self._chat_decided(payload)
        elif kind == access.OUTBOX_USER:
            await self._user_decided(payload)
        elif kind == access.OUTBOX_ADMIN:
            await self._admin_changed(payload)
        else:
            logger.warning("Unknown access outbox kind %r", kind)

    async def _notify(self, kind: str, subject_id: int) -> None:
        text = await db.aio(request_text, kind, subject_id)
        if text is None:
            return  # decided before the message went out
        admins = await db.aio(access.admin_ids)
        if not admins:
            logger.info("Access request %s %s: no admin to tell", kind, subject_id)
            return
        retry = False
        # On a retry, the admins who already got this request are skipped.
        reached = await db.aio(access.notice_admins, kind, subject_id)
        for admin_id in admins:
            if admin_id in reached:
                continue
            result = await telegram_api.send_message(
                self.token, admin_id, text, reply_markup=keyboard(kind, subject_id)
            )
            try:
                ok = _check(result)
            except _Retry:
                retry = True
                continue
            message_id = _message_id(result)
            if ok and isinstance(message_id, int):
                await db.aio(access.add_notice, kind, subject_id, admin_id, message_id)
            elif not ok:
                logger.info(
                    "Admin %s cannot get access requests (start a chat with the"
                    " bot): %s",
                    admin_id,
                    telegram_api.redact(result.get("description"), self.token),
                )
        if retry:
            raise _Retry("an admin could not be reached")

    async def _info(self, payload: Mapping[str, Any]) -> None:
        if payload.get("event") != "admins_only":
            return
        chat_id = int(payload["chat_id"])
        chat = await db.aio(access.get_chat, chat_id)
        user_id = payload.get("user_id")
        who = (
            access.user_label(await db.aio(access.get_user, int(user_id)), int(user_id))
            if user_id
            else "Qualcuno"
        )
        text = (
            f"ℹ️ {who} ha provato ad aggiungermi a {access.chat_label(chat, chat_id)}: "
            "solo gli amministratori del bot possono farlo, quindi sono uscito."
        )
        markup = {
            "inline_keyboard": [
                [
                    {
                        "text": "✅ Autorizza il gruppo",
                        "callback_data": f"acc:a:c:{chat_id}",
                    }
                ]
            ]
        }
        for admin_id in await db.aio(access.admin_ids):
            result = await _say(self.token, admin_id, text, reply_markup=markup)
            message_id = _message_id(result)
            if result.get("ok") and message_id is not None:
                # Edited like a request once someone decides on the group.
                await db.aio(access.add_notice, "chat", chat_id, admin_id, message_id)

    async def _edit_notices(
        self, kind: str, subject_id: int, status: str, actor: str | None
    ) -> None:
        notices = await db.aio(access.take_notices, kind, subject_id)
        if not notices:
            return
        text = await db.aio(outcome_text, kind, subject_id, status, actor)
        for notice in notices:
            await telegram_api.edit_message_text(
                self.token, int(notice["admin_id"]), int(notice["message_id"]), text
            )

    async def _chat_decided(self, payload: Mapping[str, Any]) -> None:
        chat_id = int(payload["chat_id"])
        status = str(payload.get("status"))
        previous = payload.get("previous")
        row = await db.aio(access.get_chat, chat_id)
        if row is None:
            return
        if row["status"] != status:
            return  # changed again since: the newer row handles it
        info = ChatInfo(
            chat_id,
            str(row.get("chat_type") or ""),
            row.get("title"),
            row.get("username"),
        )
        adder = row.get("added_by")
        label = access.chat_label(row)
        if payload.get("quiet"):
            pass  # decided when the bot was added: only the notices change
        elif status == "allowed":
            if row.get("is_member"):
                if info.chat_type in GROUP_TYPES:
                    result = await _say(
                        self.token,
                        chat_id,
                        _welcome_text(self.bot_info, await _sites(), admin=False),
                    )
                    _check(result)
            elif adder and previous in ("pending", "refused"):
                await _say(self.token, int(adder), ADDER_APPROVED.format(chat=label))
        elif status in ("refused", "blocked"):
            if row.get("is_member"):
                text = GROUP_REFUSED if status == "refused" else GROUP_BLOCKED
                if not await _leave(self.token, info, text):
                    raise _Retry("could not leave the chat")
            if adder and previous == "pending":
                await _say(self.token, int(adder), ADDER_REFUSED.format(chat=label))
        await self._edit_notices("chat", chat_id, status, payload.get("actor"))

    async def _user_decided(self, payload: Mapping[str, Any]) -> None:
        user_id = int(payload["user_id"])
        status = str(payload.get("status"))
        previous = payload.get("previous")
        row = await db.aio(access.get_user, user_id)
        if row is None or row["status"] != status:
            return
        text = None
        if status == "allowed" and previous != "allowed":
            text = USER_APPROVED
        elif status == "refused":
            text = USER_REVOKED if previous == "allowed" else USER_REFUSED
        if text:
            result = await telegram_api.send_message(self.token, user_id, text)
            _check(result)
        await self._edit_notices("user", user_id, status, payload.get("actor"))

    async def _admin_changed(self, payload: Mapping[str, Any]) -> None:
        user_id = int(payload["user_id"])
        admin = bool(payload.get("admin"))
        await self._admin_menu(user_id, admin=admin)
        if payload.get("actor") == f"telegram:{user_id}":
            return  # pairing: the user already got the answer
        result = await telegram_api.send_message(
            self.token, user_id, ADMIN_ADDED if admin else ADMIN_REMOVED
        )
        _check(result)

    async def _admin_menu(self, user_id: int, *, admin: bool) -> None:
        """The admin commands in the menu of an admin's private chat."""
        scope = {"type": "chat", "chat_id": user_id}
        if admin:
            result = await telegram_api.set_my_commands(
                self.token,
                [{"command": n, "description": d} for n, d in ADMIN_BOT_COMMANDS],
                scope=scope,
            )
        else:
            result = await telegram_api.delete_my_commands(self.token, scope=scope)
        if not result.get("ok"):
            logger.info(
                "Could not update the command menu of admin %s: %s",
                user_id,
                telegram_api.redact(result.get("description"), self.token),
            )
