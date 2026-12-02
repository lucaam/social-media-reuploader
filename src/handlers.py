"""aiogram handlers of the bot: links in messages, commands, group welcome.

The same :class:`aiogram.Router` serves polling and webhook mode (see
:func:`src.bot.create_dispatcher`). Handlers receive the worker pool
(``pool``) and the bot's getMe answer (``bot_info``, set at startup) from the
dispatcher's workflow data and never touch the database or the network
themselves, except for short Telegram replies.

Link pipeline for every message, edited message, channel post and edited
channel post::

    urls = providers.extract_urls(text or caption, entities or caption_entities)
    skip Telegram links (t.me, ...)
    check = await providers.check_link_async(url)
    supported   -> await pool.submit(chat_id, check.match.url, ..., provider=check.match)
    unsupported -> counted (metrics) and logged; ONE Italian reply per message
                   (one sentence per kind of refusal, naming the link's host)
                   + a reaction, only where config.UNSUPPORTED_LINK_REPLY allows it

Also:

* ``/scarica`` (``/scarica@bot``) or a mention of the bot sent as a *reply*
  to a message: when it has no links of its own, the links of the replied
  message are processed as if that message had just been sent (its id, its
  sender and its text as the description). With the group privacy mode on,
  commands addressed to the bot are what Telegram delivers.
* ``/start`` and ``/help``: the full help in private chats, a short group
  text when addressed to the bot (``/help@bot``) in groups.
* In private chats a message without links gets a short hint (at most once
  every :data:`HINT_INTERVAL_SECONDS` per chat).
* Automatic forwards of a linked channel's posts into its discussion group
  are ignored: the channel post itself is processed in the channel.
* The description (caption) of the media is the message text without its
  links, the bot's commands and the mentions of the bot.

Privacy: the text of a message is never logged at INFO level (only chat id,
message id, the number of links and the host of refused links) and messages
without links are never stored.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple, Protocol
from urllib.parse import urlsplit

from aiogram import Bot, F, Router
from aiogram.filters import JOIN_TRANSITION, ChatMemberUpdatedFilter
from aiogram.types import ChatMemberUpdated, ErrorEvent, Message

from . import config, metrics, providers, telegram_api
from .providers import LinkCheck, ProviderMatch, Rejection

logger = logging.getLogger(__name__)

__all__ = [
    "ALLOWED_UPDATES",
    "BOT_COMMANDS",
    "GROUP_BOT_COMMANDS",
    "HINT_INTERVAL_SECONDS",
    "REJECT_REACTION",
    "SubmitPool",
    "create_router",
    "group_help_text",
    "handle_links",
    "help_text",
    "private_hint_text",
    "refusal_sentence",
    "should_reply_unsupported",
    "unsupported_reply_text",
    "welcome_text",
]

# Update types the bot asks Telegram for (getUpdates and setWebhook).
ALLOWED_UPDATES: tuple[str, ...] = (
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "my_chat_member",
)
# Reaction added to a message whose links cannot be downloaded.
REJECT_REACTION = "\U0001f44e"  # 👎
PRIVATE = "private"
GROUP_TYPES = frozenset({"group", "supergroup"})
# Links considered per message (the rest is ignored); bounds the work a
# single message can cause.
DEFAULT_MAX_LINKS_PER_MESSAGE = 10
# A private message without links gets the hint at most this often per chat.
HINT_INTERVAL_SECONDS = 600.0
_MAX_HINT_CHATS = 4096
_MIB = 1024 * 1024
DOWNLOAD_COMMAND = "scarica"
HELP_COMMANDS = frozenset({"start", "help"})
# Command menus registered with setMyCommands at startup (src.bot).
BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("start", "Come funziono e quali siti supporto"),
    ("help", "Guida, siti supportati e limiti"),
)
GROUP_BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    (DOWNLOAD_COMMAND, "Rispondi a un messaggio con un link per scaricarlo"),
    ("help", "Come funziono nei gruppi"),
)


class SubmitPool(Protocol):
    """What the handlers need from :class:`src.worker.WorkerPool`."""

    async def submit(
        self,
        chat_id: int,
        url: str,
        *,
        chat_type: str | None = None,
        user_id: int | None = None,
        original_message_id: int | None = None,
        description: str | None = None,
        provider: ProviderMatch | None = None,
    ) -> Any: ...


# ---------------------------------------------------------------------------
# User facing texts (Italian)
# ---------------------------------------------------------------------------
# Most specific reason first: a reply lists one sentence per distinct refusal.
_REASON_ORDER = (
    Rejection.COLLECTION,
    Rejection.BLOCKED,
    Rejection.BROKEN,
    Rejection.REMOVED,
    Rejection.UNRESOLVED,
    Rejection.INVALID,
    Rejection.UNSUPPORTED,
)
_REASON_TEXT = {
    Rejection.COLLECTION: (
        "Questo è il link di un profilo, di un canale o di una playlist: "
        "mandami il link di un singolo video o post."
    ),
    Rejection.BLOCKED: (
        "I link di questo sito sono stati disattivati dall'amministratore del bot."
    ),
    Rejection.BROKEN: (
        "Al momento non riesco a scaricare da questo sito: il supporto è "
        "temporaneamente fuori servizio. Riprova più avanti."
    ),
    Rejection.REMOVED: (
        "Questo link di condivisione non porta a nessun contenuto: forse è "
        "scaduto o il contenuto è stato rimosso."
    ),
    Rejection.UNRESOLVED: (
        "Non riesco ad aprire questo link di condivisione in questo momento: "
        "riprova tra qualche minuto oppure mandami il link diretto del video o "
        "del post."
    ),
    Rejection.INVALID: "Link non valido: controlla di averlo copiato per intero.",
    Rejection.UNSUPPORTED: "Questo sito non è supportato. Posso scaricare da {sites}.",
}
# Content of a supported site that the bot recognises but does not download
# (providers.page_kind).
_KIND_TEXT = {
    "tiktok_photo": (
        "I post di foto di TikTok non sono supportati: posso inviare solo video."
    ),
    "instagram_story": "Le storie di Instagram non sono supportate.",
    "facebook_story": "Le storie di Facebook non sono supportate.",
}
# A page of a supported site that is not a single video or post (a profile,
# a feed, a search...): (what the link is not, what the bot downloads).
_SITE_PAGE_TEXT = "Questo link non è {item}. Di {site} posso scaricare solo {items}."
_SITE_ITEMS = {
    "twitter": ("un post", "i singoli post"),
    "reddit": ("un post", "i singoli post"),
    "bluesky": ("un post", "i singoli post"),
    "youtube": ("un video", "i singoli video"),
    "tiktok": ("un video", "i singoli video"),
    "vimeo": ("un video", "i singoli video"),
    "instagram": ("un post o un reel", "i singoli post e reel"),
}
_DEFAULT_SITE_ITEMS = ("un singolo video o post", "i singoli video e post")


def _sentence_after_label(sentence: str) -> str:
    """``"Questo ..."`` -> ``"questo ..."`` (after ``"host: "``); not acronyms."""
    if sentence[:2].isupper() and sentence[:2].isalpha():
        return sentence
    return sentence[:1].lower() + sentence[1:]


def refusal_sentence(check: LinkCheck | Rejection, sites: str) -> str:
    """The Italian sentence for one refused link (without its host).

    ``check`` is the :class:`LinkCheck` of the link (a bare
    :class:`Rejection` gives the generic sentence of that reason). Pages of
    a supported site that are not a video or post get a sentence naming
    that site instead of "site not supported" (which would contradict the
    list of supported sites); TikTok photo posts and stories get their own.
    ``sites`` is :func:`src.providers.supported_sites_text`. Calls the
    (blocking, offline) provider lookups: run it off the event loop.
    """
    if isinstance(check, Rejection):
        reason = check if check in _REASON_TEXT else Rejection.UNSUPPORTED
        return _REASON_TEXT[reason].format(sites=sites)
    reason = check.reason or Rejection.UNSUPPORTED
    if reason in (Rejection.UNSUPPORTED, Rejection.COLLECTION) and check.url:
        kind = providers.page_kind(check.url)
        if kind in _KIND_TEXT:
            return _KIND_TEXT[kind]
    if reason is Rejection.UNSUPPORTED and check.url:
        site = providers.supported_site(check.url)
        if site is not None:
            item, items = _SITE_ITEMS.get(site, _DEFAULT_SITE_ITEMS)
            name = providers.site_display_name(site)
            return _SITE_PAGE_TEXT.format(item=item, site=name, items=items)
    return _REASON_TEXT.get(reason, _REASON_TEXT[Rejection.UNSUPPORTED]).format(
        sites=sites
    )


def _display_host(url: str) -> str:
    """``"https://www.example.com/x"`` -> ``"example.com"`` (``""`` if none)."""
    try:
        host = (urlsplit(url).hostname or "") if url else ""
    except ValueError:
        return ""
    return host.rstrip(".").removeprefix("www.")


class _Refusal(NamedTuple):
    reason: Rejection
    host: str  # "" when unknown
    sentence: str


def _refusals(checks: Iterable[LinkCheck | Rejection], sites: str) -> list[_Refusal]:
    refusals = []
    for check in checks:
        if check is Rejection.TELEGRAM:
            continue
        if isinstance(check, Rejection):
            refusals.append(_Refusal(check, "", refusal_sentence(check, sites)))
            continue
        reason = check.reason or Rejection.UNSUPPORTED
        if reason is Rejection.TELEGRAM:
            continue
        sentence = refusal_sentence(check, sites)
        refusals.append(_Refusal(reason, _display_host(check.url), sentence))
    return refusals


def unsupported_reply_text(
    checks: Iterable[LinkCheck | Rejection], sites: str = ""
) -> str:
    """The single reply for the refused links of one message.

    One line per distinct sentence (most specific reason first), prefixed by
    the hosts of the links it is about: ``"example.com: questo sito non è
    supportato. Posso scaricare da ..."``. ``checks`` are the
    :class:`LinkCheck` of the refused links (bare :class:`Rejection` values
    give the generic sentences without a host). ``sites`` is
    :func:`src.providers.supported_sites_text`. Telegram links are not a
    refusal. Blocking (provider lookups): run it off the event loop.
    """
    grouped: dict[str, tuple[int, list[str]]] = {}
    for refusal in _refusals(checks, sites):
        rank = _REASON_ORDER.index(refusal.reason)
        current_rank, hosts = grouped.setdefault(refusal.sentence, (rank, []))
        grouped[refusal.sentence] = (min(rank, current_rank), hosts)
        if refusal.host not in hosts:
            hosts.append(refusal.host)
    lines = []
    for sentence, (_rank, hosts) in sorted(
        grouped.items(), key=lambda item: item[1][0]
    ):
        named = [host for host in hosts if host]
        if named and len(named) == len(hosts):
            lines.append(f"{_join_italian(named)}: {_sentence_after_label(sentence)}")
        else:
            lines.append(sentence)
    return "\n".join(lines) or _REASON_TEXT[Rejection.UNSUPPORTED].format(sites=sites)


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def duration_text(seconds: float) -> str:
    """``5400`` -> ``"90 minuti"``, ``3600`` -> ``"1 ora"`` (Italian)."""
    seconds = max(0, round(seconds))
    if seconds and seconds % 86400 == 0:
        return _plural(seconds // 86400, "giorno", "giorni")
    if seconds >= 3600 and seconds % 3600 == 0:
        return _plural(seconds // 3600, "ora", "ore")
    if seconds >= 60 and seconds % 60 == 0:
        return _plural(seconds // 60, "minuto", "minuti")
    return _plural(seconds, "secondo", "secondi")


def _window_text(seconds: int) -> str:
    """``60`` -> ``"al minuto"``, ``10`` -> ``"ogni 10 secondi"``."""
    units = (
        (86400, "al giorno", "giorni"),
        (3600, "all'ora", "ore"),
        (60, "al minuto", "minuti"),
        (1, "al secondo", "secondi"),
    )
    for unit, single, plural in units:
        if seconds % unit == 0:
            count = seconds // unit
            return single if count == 1 else f"ogni {count} {plural}"
    return f"ogni {seconds} secondi"  # pragma: no cover - unit 1 always matches


def _join_italian(items: Sequence[str]) -> str:
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " e " + items[-1]


def rate_limits_text(limits: Iterable[Sequence[int]]) -> str | None:
    """``((1, 10), (3, 60))`` -> ``"1 link ogni 10 secondi e 3 al minuto"``."""
    parts: list[str] = []
    for count, seconds in limits:
        window = _window_text(int(seconds))
        parts.append(f"{count} link {window}" if not parts else f"{count} {window}")
    return _join_italian(parts) or None


def _download_command(username: str | None) -> str:
    return f"/{DOWNLOAD_COMMAND}@{username}" if username else f"/{DOWNLOAD_COMMAND}"


def help_text(
    sites: str,
    *,
    reads_all_group_messages: bool = False,
    bot_username: str | None = None,
) -> str:
    """Answer to /start and /help in private chats.

    ``reads_all_group_messages`` is getMe's ``can_read_all_group_messages``
    (the group privacy mode is off): the "Gruppi" paragraph says whether
    the bot sees every link of a group.
    """
    max_mb = max(1, getattr(config, "TELEGRAM_MAX_FILE_SIZE", 50 * _MIB) // _MIB)
    max_duration = int(getattr(config, "MAX_DURATION_SECONDS", 0) or 0)
    pending = int(getattr(config, "MAX_PENDING_PER_CHAT", 3) or 0)
    duplicate_window = int(getattr(config, "DUPLICATE_WINDOW_SECONDS", 0) or 0)
    limits = rate_limits_text(getattr(config, "RATE_LIMITS", ()) or ())
    command = _download_command(bot_username)

    cannot = ["dirette"]
    if max_duration > 0:
        cannot.append(f"video più lunghi di {duration_text(max_duration)}")
    cannot.append("contenuti privati o che richiedono l'accesso")
    lines = [
        (
            "Ciao! 👋 Mandami il link di un video o di un post e te lo rimando "
            "qui come file, così puoi guardarlo direttamente su Telegram."
        ),
        "",
        f"Siti supportati: {sites}.",
        "",
        "Come funziona",
        (
            "• Puoi mandare più link nello stesso messaggio, anche nella "
            "didascalia di una foto o di un video."
        ),
        f"• I file più grandi di {max_mb} MB vengono compressi prima dell'invio.",
        f"• Non posso scaricare {_join_italian(cannot)}.",
        "",
        "Limiti",
    ]
    if pending > 0:
        lines.append(
            f"• Al massimo {pending} link in lavorazione alla volta per ogni chat."
        )
    if limits:
        lines.append(f"• Al massimo {limits} per ogni chat.")
        lines.append(
            "• Se superi un limite di poco il link resta in coda e lo scarico appena "
            "possibile, altrimenti ti dico quando riprovare."
        )
    if duplicate_window > 0:
        lines.append(
            "• Lo stesso link mandato di nuovo nella stessa chat entro "
            f"{duration_text(duplicate_window)} non viene ripubblicato."
        )
    if lines[-1] == "Limiti":
        lines.append("• Nessun limite al numero di link.")
    if reads_all_group_messages:
        groups = (
            "Aggiungimi a un gruppo: vedo tutti i link che vengono mandati e "
            "pubblico lì i video e i post. Se ne ho saltato uno, rispondi al suo "
            f"messaggio con {command}."
        )
    else:
        groups = (
            "Aggiungimi a un gruppo: nei gruppi vedo i link solo se sono "
            "amministratore oppure se la modalità privacy del bot è disattivata. "
            f"Altrimenti rispondi al messaggio con il link scrivendo {command}."
        )
    lines += [
        "",
        "Gruppi",
        groups,
        "",
        "Privacy",
        (
            "Per elaborare un link salvo l'ID della chat e del messaggio, l'ID "
            "Telegram di chi l'ha mandato, il link e il testo del messaggio che "
            "lo accompagna (lo uso come didascalia). I messaggi senza link "
            "non vengono salvati."
        ),
    ]
    if not getattr(config, "KEEP_DOWNLOADED_FILES", False):
        lines[-1] += " I file scaricati vengono cancellati dopo l'invio."
    return "\n".join(lines)


def group_help_text(
    *, reads_all_group_messages: bool = False, bot_username: str | None = None
) -> str:
    """Answer to ``/help@bot`` and ``/start@bot`` in groups (short)."""
    command = _download_command(bot_username)
    lines = [
        (
            "Quando qualcuno manda qui il link di un video o di un post, lo "
            "scarico e lo pubblico nel gruppo."
        ),
        f"Per un link già mandato, rispondi al suo messaggio con {command}.",
    ]
    if not reads_all_group_messages:
        lines.append(
            "Vedo tutti i link solo se sono amministratore del gruppo (oppure se "
            f"la modalità privacy del bot è disattivata); altrimenti usa {command}."
        )
    lines.append("Scrivimi /help in privato per i dettagli.")
    return "\n".join(lines)


def private_hint_text(names: Sequence[str] = ()) -> str:
    """Hint for a private message without links."""
    shown = list(names[:3])
    sites = f" ({', '.join(shown)}, …)" if shown else ""
    return (
        f"Mandami un link a un video o a un post{sites} e te lo rimando qui. "
        "/help per i dettagli."
    )


_SCARICA_USAGE = (
    "Rispondi con {command} a un messaggio che contiene il link di un video o "
    "di un post e lo scarico."
)
_REPLY_WITHOUT_LINKS = "Il messaggio a cui hai risposto non contiene link."


def welcome_text(
    sites: str, *, needs_admin_hint: bool, bot_username: str | None = None
) -> str:
    """Message posted when the bot is added to a group or supergroup."""
    lines = [
        "Ciao! 👋 Grazie per avermi aggiunto.",
        (
            f"Quando qualcuno manda il link di un video ({sites}) lo scarico e "
            "lo pubblico qui. Agli altri messaggi non rispondo."
        ),
    ]
    if needs_admin_hint:
        lines.append(
            "Per vedere i link devo essere amministratore del gruppo (oppure la "
            "modalità privacy del bot deve essere disattivata). Altrimenti "
            "rispondete al messaggio con il link scrivendo "
            f"{_download_command(bot_username)}."
        )
    lines.append(
        "Non posso scaricare contenuti privati o che richiedono l'accesso. "
        "Scrivimi /help in privato per sapere come funziono."
    )
    return "\n".join(lines)


async def _sites_text() -> str:
    # Walks yt-dlp's extractor list (loads it on first use): keep it off the loop.
    return await asyncio.to_thread(providers.supported_sites_text)


# ---------------------------------------------------------------------------
# Policy helpers
# ---------------------------------------------------------------------------
def should_reply_unsupported(chat_type: str | None, *, explicit: bool = False) -> bool:
    """Whether refused links are answered in a chat of this type.

    ``config.UNSUPPORTED_LINK_REPLY``: ``"private"`` (default, private chats
    only), ``"always"`` or ``"never"``. ``explicit``: the user asked the bot
    for these links (``/scarica`` or a mention of the bot, with the links or
    in reply to them), which is answered unless the policy is ``"never"``.
    """
    policy = str(getattr(config, "UNSUPPORTED_LINK_REPLY", "private")).lower()
    if policy == "always":
        return True
    if policy == "never":
        return False
    return explicit or chat_type == PRIVATE


def _max_links_per_message() -> int:
    value = getattr(config, "MAX_LINKS_PER_MESSAGE", DEFAULT_MAX_LINKS_PER_MESSAGE)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return DEFAULT_MAX_LINKS_PER_MESSAGE


def _edit_too_old(message: Message, now: float | None = None) -> bool:
    """Edits are honoured only within ``config.DUPLICATE_WINDOW_SECONDS``.

    Older messages may have lost their request rows (history cleared or
    pruned), so an edit could otherwise post their links again. A window of
    0 (duplicate detection disabled) sets no limit, like the worker.
    """
    window = float(getattr(config, "DUPLICATE_WINDOW_SECONDS", 0) or 0)
    sent_at = message.date.timestamp() if message.date else None
    if sent_at is None or window <= 0:
        return False
    current = time.time() if now is None else now
    return current - sent_at > window


def _text_and_entities(message: Message) -> tuple[str | None, list[Any] | None]:
    if message.text is not None:
        return message.text, message.entities
    return message.caption, message.caption_entities


def _status_name(result: Any) -> str:
    status = getattr(result, "status", result)
    return str(getattr(status, "value", status))


def _bot_username(bot_info: Mapping[str, Any] | None) -> str | None:
    username = (bot_info or {}).get("username")
    return username if isinstance(username, str) and username else None


def _reads_all(bot_info: Mapping[str, Any] | None) -> bool:
    return bool((bot_info or {}).get("can_read_all_group_messages"))


_COMMAND_RE = re.compile(r"/([A-Za-z0-9_]{1,32})(?:@([A-Za-z0-9_]{1,64}))?(?=\s|$)")


@dataclass(frozen=True)
class _Command:
    name: str  # lowercase, without "/"
    mention: str | None  # "bot" of "/cmd@bot"


def _parse_command(message: Message) -> _Command | None:
    """The bot command a message starts with (``/scarica@bot ...``)."""
    text, _entities = _text_and_entities(message)
    found = _COMMAND_RE.match(text or "")
    if found is None:
        return None
    return _Command(found.group(1).lower(), found.group(2))


def _addressed_to_bot(command: _Command, username: str | None) -> bool:
    """A command without mention, or one naming this bot (any case)."""
    if command.mention is None:
        return True
    return username is not None and command.mention.casefold() == username.casefold()


def _mentions_bot(message: Message, username: str | None) -> bool:
    if not username:
        return False
    text, _entities = _text_and_entities(message)
    if not text:
        return False
    handle = re.compile(rf"(?<![\w@])@{re.escape(username)}(?!\w)", re.IGNORECASE)
    return handle.search(text) is not None


def _reply_target(
    message: Message, bot_info: Mapping[str, Any] | None
) -> Message | None:
    """The message a reply points the bot at (not a forum topic, not the bot's)."""
    target = message.reply_to_message
    if target is None or target.forum_topic_created is not None:
        return None
    bot_id = (bot_info or {}).get("id")
    sender = target.from_user
    if bot_id is not None and sender is not None and sender.id == bot_id:
        return None  # the bot's own post
    return target


class _HintThrottle:
    """At most one hint per chat every :data:`HINT_INTERVAL_SECONDS`."""

    def __init__(self) -> None:
        self._sent: dict[int, float] = {}

    def allow(self, chat_id: int, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        last = self._sent.get(chat_id)
        if last is not None and current - last < HINT_INTERVAL_SECONDS:
            return False
        if len(self._sent) >= _MAX_HINT_CHATS:
            self._sent = {
                chat: sent
                for chat, sent in self._sent.items()
                if current - sent < HINT_INTERVAL_SECONDS
            }
        self._sent[chat_id] = current
        return True

    def clear(self) -> None:
        self._sent.clear()


_hints = _HintThrottle()


# ---------------------------------------------------------------------------
# Link handling
# ---------------------------------------------------------------------------
def _message_urls(text: str | None, entities: list[Any] | None) -> list[str]:
    return providers.extract_urls(text, entities) if text else []


async def handle_links(
    message: Message,
    bot: Bot,
    pool: SubmitPool,
    *,
    edited: bool = False,
    bot_info: Mapping[str, Any] | None = None,
) -> None:
    """Submit the supported links of ``message`` and answer refused ones.

    ``bot_info`` is the bot's getMe answer (its username identifies the
    commands and mentions addressed to it).
    """
    chat = message.chat
    if message.is_automatic_forward:
        # A linked channel's post copied into its discussion group: the
        # channel post itself is processed in the channel.
        logger.debug(
            "Ignoring an automatic forward chat=%s message=%s",
            chat.id,
            message.message_id,
        )
        return
    if edited and _edit_too_old(message):
        logger.debug(
            "Ignoring an edit of an old message chat=%s message=%s",
            chat.id,
            message.message_id,
        )
        return
    username = _bot_username(bot_info)
    command = _parse_command(message)
    if command is not None and not _addressed_to_bot(command, username):
        return  # a command for another bot
    text, entities = _text_and_entities(message)
    all_urls = _message_urls(text, entities)
    source = message
    # The user asked the bot itself: /scarica or a mention of the bot (not
    # in channels, where a refusal would be posted to every subscriber).
    explicit = chat.type != "channel" and (
        (command is not None and command.name == DOWNLOAD_COMMAND)
        or (command is None and _mentions_bot(message, username))
    )
    if not all_urls:
        if edited:
            return
        target = _reply_target(message, bot_info) if explicit else None
        if target is not None:
            source = target
            text, entities = _text_and_entities(target)
            all_urls = _message_urls(text, entities)
        if not all_urls:
            await _answer_without_links(bot, message, command, target, username)
            return
    urls = [url for url in all_urls if not providers.is_telegram_link(url)]
    if not urls:
        return
    limit = _max_links_per_message()
    if len(urls) > limit:
        logger.info(
            "chat=%s message=%s has %d links; only the first %d are considered",
            chat.id,
            source.message_id,
            len(urls),
            limit,
        )
        urls = urls[:limit]

    checks = await _check_links(source, urls)
    description = providers.message_description(text, entities, bot_username=username)
    submitted: Counter[str] = Counter()  # submit status -> count
    refused: list[LinkCheck] = []
    for check in checks:
        if check.match is not None:
            submitted[await _submit(pool, source, check.match, description)] += 1
            continue
        reason = check.reason or Rejection.UNSUPPORTED
        if reason is not Rejection.TELEGRAM:
            refused.append(replace(check, reason=reason))
    if refused:
        await asyncio.to_thread(_record_refused, source, refused)

    logger.info(
        "chat=%s message=%s%s%s: %d link(s), submitted %s, refused %d",
        chat.id,
        source.message_id,
        " (edited)" if edited else "",
        f" (asked by message {message.message_id})" if source is not message else "",
        len(urls),
        dict(sorted(submitted.items())),
        len(refused),
    )
    if (
        refused
        and not edited
        and should_reply_unsupported(chat.type, explicit=explicit)
    ):
        await _reply_refused(bot, source, refused, react=not submitted)


def _record_refused(message: Message, refused: Sequence[LinkCheck]) -> None:
    """Count and log the refused links (blocking: offline provider lookups)."""
    for check in refused:
        reason = check.reason or Rejection.UNSUPPORTED
        site = providers.site_of(None, check.url) if check.url else None
        metrics.record_submit(reason.value, site=site)
        logger.info(
            "Refused link chat=%s message=%s: reason=%s site=%s host=%s",
            message.chat.id,
            message.message_id,
            reason.value,
            site or "-",
            telegram_api.redact(_display_host(check.url)) or "-",
        )


async def _answer_without_links(
    bot: Bot,
    message: Message,
    command: _Command | None,
    target: Message | None,
    username: str | None,
) -> None:
    """A message without links: the /scarica usage, or the private hint."""
    chat = message.chat
    if chat.type == "channel":
        return
    if command is not None and command.name == DOWNLOAD_COMMAND:
        text = (
            _REPLY_WITHOUT_LINKS
            if target is not None
            else _SCARICA_USAGE.format(command=_download_command(username))
        )
        await _send_text(bot, chat.id, text, reply_to=message.message_id)
        return
    text, _entities = _text_and_entities(message)
    if chat.type != PRIVATE or command is not None or not text:
        return
    if not _hints.allow(chat.id):
        return
    names = await asyncio.to_thread(providers.supported_site_names)
    await _send_text(bot, chat.id, private_hint_text(names))


async def _check_links(message: Message, urls: Sequence[str]) -> list[LinkCheck]:
    """Check every link concurrently; a failing check refuses only its link."""
    results = await asyncio.gather(
        *(providers.check_link_async(url) for url in urls), return_exceptions=True
    )
    checks: list[LinkCheck] = []
    for url, result in zip(urls, results, strict=True):
        if not isinstance(result, BaseException):
            checks.append(result)
            continue
        if not isinstance(result, Exception):
            raise result  # CancelledError and friends
        logger.error(
            "Could not check a link of chat=%s message=%s: %s",
            message.chat.id,
            message.message_id,
            type(result).__name__,
            exc_info=result,
        )
        checks.append(LinkCheck(url=url, match=None, reason=Rejection.UNSUPPORTED))
    return checks


async def _submit(
    pool: SubmitPool,
    message: Message,
    match: ProviderMatch,
    description: str | None,
) -> str:
    """Hand one link of ``message`` to the worker; returns the submit status name."""
    chat = message.chat
    try:
        result = await pool.submit(
            chat.id,
            match.url,
            chat_type=chat.type,
            user_id=message.from_user.id if message.from_user else None,
            original_message_id=message.message_id,
            description=description,
            provider=match,
        )
    except Exception:
        logger.exception(
            "Could not submit a %s link of chat=%s message=%s",
            match.key,
            chat.id,
            message.message_id,
        )
        return "error"
    status = _status_name(result)
    logger.debug(
        "Submitted %s link of chat=%s message=%s -> %s",
        match.key,
        chat.id,
        message.message_id,
        status,
    )
    return status


def _refusal_reply(refused: Sequence[LinkCheck]) -> str:
    """The reply text (blocking: provider lookups and the list of sites)."""
    sites = ""
    if any(check.reason is Rejection.UNSUPPORTED for check in refused):
        sites = providers.supported_sites_text()
    return unsupported_reply_text(refused, sites)


async def _reply_refused(
    bot: Bot, message: Message, refused: Sequence[LinkCheck], *, react: bool
) -> None:
    """One reply for the whole message (+ a reaction when nothing was accepted).

    The reaction is skipped when another link of the message was accepted:
    a bot has a single reaction per message and the worker uses it to show
    progress.
    """
    chat_id, message_id = message.chat.id, message.message_id
    text = await asyncio.to_thread(_refusal_reply, refused)
    result = await telegram_api.send_message(
        bot.token, chat_id, text, reply_to_message_id=message_id
    )
    if not result.get("ok"):
        logger.warning(
            "Could not answer refused links in chat=%s: %s",
            chat_id,
            telegram_api.redact(result.get("description"), bot.token),
        )
    if not react:
        return
    result = await telegram_api.set_message_reaction(
        bot.token, chat_id, message_id, REJECT_REACTION
    )
    if not result.get("ok"):
        logger.info(
            "Could not react to message %s in chat=%s: %s",
            message_id,
            chat_id,
            telegram_api.redact(result.get("description"), bot.token),
        )


async def _send_text(
    bot: Bot, chat_id: int, text: str, *, reply_to: int | None = None
) -> None:
    result = await telegram_api.send_message(
        bot.token, chat_id, text, reply_to_message_id=reply_to
    )
    if not result.get("ok"):
        logger.warning(
            "Could not send a message to chat=%s: %s",
            chat_id,
            telegram_api.redact(result.get("description"), bot.token),
        )


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------
async def on_message(
    message: Message,
    bot: Bot,
    pool: SubmitPool,
    bot_info: dict[str, Any] | None = None,
) -> None:
    await handle_links(message, bot, pool, bot_info=bot_info)


async def on_edited_message(
    message: Message,
    bot: Bot,
    pool: SubmitPool,
    bot_info: dict[str, Any] | None = None,
) -> None:
    await handle_links(message, bot, pool, edited=True, bot_info=bot_info)


async def help_command(
    message: Message, bot_info: dict[str, Any] | None = None
) -> bool:
    """Filter: ``/start`` or ``/help`` for this bot.

    In private chats with or without the bot's name; in groups only as
    ``/help@bot`` (a bare ``/help`` may be meant for another bot).
    """
    command = _parse_command(message)
    if command is None or command.name not in HELP_COMMANDS:
        return False
    if message.chat.type == PRIVATE:
        return _addressed_to_bot(command, _bot_username(bot_info))
    if message.chat.type in GROUP_TYPES:
        username = _bot_username(bot_info)
        return command.mention is not None and _addressed_to_bot(command, username)
    return False


async def on_start_or_help(
    message: Message, bot: Bot, bot_info: dict[str, Any] | None = None
) -> None:
    logger.info("chat=%s: /start or /help", message.chat.id)
    reads_all = _reads_all(bot_info)
    username = _bot_username(bot_info)
    if message.chat.type == PRIVATE:
        text = help_text(
            await _sites_text(),
            reads_all_group_messages=reads_all,
            bot_username=username,
        )
        await _send_text(bot, message.chat.id, text)
        return
    text = group_help_text(reads_all_group_messages=reads_all, bot_username=username)
    await _send_text(bot, message.chat.id, text, reply_to=message.message_id)


async def on_added_to_group(
    event: ChatMemberUpdated, bot: Bot, bot_info: dict[str, Any] | None = None
) -> None:
    """Greet a group once, when the bot becomes a member of it."""
    is_admin = event.new_chat_member.status in ("administrator", "creator")
    logger.info("Added to %s chat=%s", event.chat.type, event.chat.id)
    text = welcome_text(
        await _sites_text(),
        needs_admin_hint=not (is_admin or _reads_all(bot_info)),
        bot_username=_bot_username(bot_info),
    )
    await _send_text(bot, event.chat.id, text)


async def on_error(event: ErrorEvent) -> bool:
    """Log handler failures (aiogram would otherwise re-raise them)."""
    logger.error(
        "Error while handling update %s: %s",
        event.update.update_id,
        type(event.exception).__name__,
        exc_info=event.exception,
    )
    return True


def create_router() -> Router:
    """A new router with every handler (a router belongs to one dispatcher)."""
    router = Router(name="social-media-reuploader")
    router.message.register(on_start_or_help, help_command)
    router.message.register(on_message)
    router.edited_message.register(on_edited_message)
    router.channel_post.register(on_message)
    router.edited_channel_post.register(on_edited_message)
    router.my_chat_member.register(
        on_added_to_group,
        ChatMemberUpdatedFilter(JOIN_TRANSITION),
        F.chat.type.in_(GROUP_TYPES),
    )
    router.errors.register(on_error)
    return router


def _reset_for_tests() -> None:
    """Forget which chats got the hint."""
    _hints.clear()
