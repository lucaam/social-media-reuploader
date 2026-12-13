"""Access control of the bot: who may use it, in which groups and channels.

State lives in the shared SQLite database (tables of schema version 8, see
``db._migration_8_access_control``), so the bot and the GUI see the same
thing; this module is the only one that reads or writes it.

* **Administrators of the bot** (``tg_users.is_admin``): Telegram users who
  approve groups and users, from the bot (private chat: buttons on the
  request messages and the admin commands) or from the GUI. They come from
  ``BOT_ADMIN_IDS`` (``admin_source`` ``"config"``, not removable elsewhere),
  the GUI, the admin commands, or a pairing code made in the GUI. Each one
  has ``auto_approve_groups``: whether a group they add the bot to is
  approved at once or still needs a confirmation.
* **Users** (private chats) and **chats** (groups, supergroups, channels)
  have a status: ``pending`` (an admin must decide), ``allowed``,
  ``refused`` (a new request is possible after
  :data:`REQUEST_COOLDOWN_SECONDS`) or ``blocked`` (never again). Users also
  have ``none`` (known, e.g. they added the bot to a group, no request).
* **Policies** (:func:`policies`): ``private`` (``open`` / ``approval`` /
  ``closed``), ``groups`` (``open`` / ``approval`` / ``admins``) and
  ``pending_groups`` (``stay``: the bot stays in a waiting group and ignores
  its messages; ``leave``: it leaves, and once approved it can be added
  again). Defaults from the configuration, changes stored in the database.
* **Outbox** (``access_outbox``): what the bot must do on Telegram after a
  decision, whoever made it (the GUI has no bot token): greet or leave a
  group, tell the user, notify the admins, edit the request messages. The
  bot's :class:`src.access_bot.AccessAgent` runs it.

The functions are blocking (SQLite): call them with ``db.aio`` from async
code. Names and usernames of Telegram users and titles of groups are stored
only for the access control (shown in the GUI and in the admins' messages).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import sqlite3
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from . import config, db

logger = logging.getLogger(__name__)

__all__ = [
    "AccessError",
    "ChatInfo",
    "GroupVerdict",
    "JoinVerdict",
    "Person",
    "PrivateVerdict",
    "add_admin",
    "admin_ids",
    "cancel_pairing",
    "chat_label",
    "check_chat",
    "check_private",
    "claim_outbox",
    "claim_pairing",
    "counts",
    "create_pairing",
    "decide_chat",
    "decide_user",
    "finish_outbox",
    "get_chat",
    "get_user",
    "is_admin",
    "list_chats",
    "list_users",
    "migrate_chat",
    "on_bot_added",
    "on_bot_removed",
    "pairing_status",
    "pending",
    "policies",
    "remove_admin",
    "set_auto_approve",
    "set_policies",
    "sync_config_admins",
    "user_label",
]

PRIVATE_POLICIES = ("open", "approval", "closed")
GROUP_POLICIES = ("open", "approval", "admins")
PENDING_MODES = ("stay", "leave")
USER_STATUSES = ("none", "pending", "allowed", "refused", "blocked")
CHAT_STATUSES = ("pending", "allowed", "refused", "blocked")
# What an admin chooses -> the status it gives.
DECISIONS = {"allow": "allowed", "refuse": "refused", "block": "blocked"}
CHAT_TYPES = frozenset({"group", "supergroup", "channel"})
# A refused user or group can ask again after this long (re-adding the bot or
# writing to it); before, the bot answers that the request was refused.
REQUEST_COOLDOWN_SECONDS = 86400
# Request messages sent to the admins per hour; beyond, requests are only
# listed (/richieste, GUI): someone creating accounts or groups in a loop
# cannot flood the admins.
NOTIFY_LIMIT_PER_HOUR = 20
# Pairing code (GUI -> /abbina): lifetime and wrong attempts before it is
# dropped.
PAIRING_TTL_SECONDS = 600
PAIRING_MAX_FAILURES = 10
PAIRING_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O, 1/I
PAIRING_LENGTH = 10  # 50 bits
OUTBOX_MAX_ATTEMPTS = 5
OUTBOX_KEEP_DAYS = 7.0
MAX_NAME_LENGTH = 128
MAX_PAGE_SIZE = 200
# Outbox kinds (src.access_bot runs them).
OUTBOX_NOTIFY = "notify_request"
OUTBOX_INFO = "notify_info"
OUTBOX_CHAT = "chat_decision"
OUTBOX_USER = "user_decision"
OUTBOX_ADMIN = "admin_changed"

_SETTING_KEYS = {
    "private": ("private_policy", PRIVATE_POLICIES, "ACCESS_PRIVATE_POLICY"),
    "groups": ("group_policy", GROUP_POLICIES, "ACCESS_GROUP_POLICY"),
    "pending_groups": ("pending_groups", PENDING_MODES, "ACCESS_PENDING_GROUPS"),
}
_PAIRING_KEY = "pairing"


class AccessError(Exception):
    """A change the access rules do not allow; the text is for the admin."""


@dataclass(frozen=True)
class Person:
    """A Telegram user as the bot sees it (aiogram ``User``)."""

    user_id: int
    username: str | None = None
    first_name: str | None = None
    last_name: str | None = None

    @classmethod
    def of(cls, user: Any) -> Person | None:
        """From an aiogram ``User`` (None for no user or a bot)."""
        if user is None or getattr(user, "is_bot", False):
            return None
        user_id = getattr(user, "id", None)
        if not isinstance(user_id, int) or user_id <= 0:
            return None
        return cls(
            user_id,
            _clean(getattr(user, "username", None)),
            _clean(getattr(user, "first_name", None)),
            _clean(getattr(user, "last_name", None)),
        )


@dataclass(frozen=True)
class ChatInfo:
    """A group, supergroup or channel as the bot sees it (aiogram ``Chat``)."""

    chat_id: int
    chat_type: str
    title: str | None = None
    username: str | None = None

    @classmethod
    def of(cls, chat: Any) -> ChatInfo:
        return cls(
            int(chat.id),
            str(getattr(chat, "type", "") or ""),
            _clean(getattr(chat, "title", None)),
            _clean(getattr(chat, "username", None)),
        )


class PrivateVerdict(StrEnum):
    """What the bot does with a private message (:func:`check_private`)."""

    ALLOW = "allow"
    REQUESTED = "requested"  # a request was just created: tell the user
    PENDING = "pending"  # waiting for an admin
    REFUSED = "refused"  # refused recently (cooldown)
    CLOSED = "closed"  # policy "closed": only authorised users
    BLOCKED = "blocked"  # ignore silently


class GroupVerdict(StrEnum):
    """What the bot does with a message of a group or channel."""

    ALLOW = "allow"
    PENDING = "pending"  # waiting: ignore the message
    REQUESTED = "requested"  # unknown chat, request just created: ignore it
    LEAVE = "leave"  # refused, blocked, or waiting with pending_groups=leave
    IGNORE_USER = "ignore_user"  # allowed chat, blocked sender


class JoinVerdict(StrEnum):
    """What the bot does when it is added to a chat (:func:`on_bot_added`)."""

    WELCOME = "welcome"  # allowed: greet
    PENDING_STAY = "pending_stay"  # request sent, stay and wait
    PENDING_LEAVE = "pending_leave"  # request sent, leave
    ADMINS_ONLY = "admins_only"  # only bot admins may add it: leave
    REFUSED = "refused"  # refused recently: leave
    BLOCKED = "blocked"  # blocked chat: leave


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def _clean(value: Any) -> str | None:
    """Names and titles are user input: no control or format characters
    (bidi overrides, zero-width), single spaces, at most MAX_NAME_LENGTH."""
    if not isinstance(value, str):
        return None
    visible = "".join(
        ch for ch in value if unicodedata.category(ch) not in ("Cc", "Cf", "Co", "Cs")
    )
    text = " ".join(visible.split())
    return text[:MAX_NAME_LENGTH] or None


def _now() -> str:
    return db.now_iso()


def _age_seconds(iso: str | None, now_iso: str) -> float | None:
    if not iso:
        return None
    try:
        return db.ts_from_iso(now_iso) - db.ts_from_iso(iso)
    except ValueError:
        return None


def _row(conn: sqlite3.Connection, sql: str, params: Iterable[Any]) -> dict | None:
    found = conn.execute(sql, tuple(params)).fetchone()
    return dict(found) if found is not None else None


def _user_row(conn: sqlite3.Connection, user_id: int) -> dict | None:
    return _row(conn, "SELECT * FROM tg_users WHERE user_id = ?", (user_id,))


def _chat_row(conn: sqlite3.Connection, chat_id: int) -> dict | None:
    return _row(conn, "SELECT * FROM tg_chats WHERE chat_id = ?", (chat_id,))


def _valid_user_id(user_id: Any) -> int:
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        raise AccessError("ID utente non valido")
    if user_id <= 0 or user_id >= 2**53:
        raise AccessError("ID utente non valido: è un numero positivo")
    return user_id


def _valid_chat_id(chat_id: Any) -> int:
    if isinstance(chat_id, bool) or not isinstance(chat_id, int):
        raise AccessError("ID del gruppo non valido")
    if chat_id >= 0 or chat_id <= -(2**53):
        raise AccessError("ID del gruppo non valido: è un numero negativo")
    return chat_id


def _event(conn: sqlite3.Connection, event_type: str, **payload: Any) -> None:
    db._append_event(conn, event_type, payload, db.now_iso())


def _enqueue(conn: sqlite3.Connection, kind: str, **payload: Any) -> int:
    cur = conn.execute(
        "INSERT INTO access_outbox (kind, payload, created_at) VALUES (?, ?, ?)",
        (kind, json.dumps(payload, separators=(",", ":"), sort_keys=True), _now()),
    )
    return int(cur.lastrowid)


def _notify_budget_left(conn: sqlite3.Connection, now_iso: str) -> bool:
    since = db.iso_from_ts(db.ts_from_iso(now_iso) - 3600)
    (sent,) = conn.execute(
        "SELECT COUNT(*) FROM access_outbox WHERE kind IN (?, ?) AND created_at >= ?",
        (OUTBOX_NOTIFY, OUTBOX_INFO, since),
    ).fetchone()
    return int(sent) < NOTIFY_LIMIT_PER_HOUR


def _request_notice(conn: sqlite3.Connection, kind: str, subject_id: int) -> None:
    """Queue the request message to the admins (within the hourly budget)."""
    now = _now()
    if not _notify_budget_left(conn, now):
        logger.warning(
            "More than %d access requests in the last hour: %s %s is listed in "
            "/richieste and in the console without a message to the admins",
            NOTIFY_LIMIT_PER_HOUR,
            kind,
            subject_id,
        )
        return
    _enqueue(conn, OUTBOX_NOTIFY, subject=kind, id=subject_id)


def _upsert_person(conn: sqlite3.Connection, person: Person, now: str) -> dict:
    """Insert or refresh the names of a user; the stored row."""
    conn.execute(
        """INSERT INTO tg_users (user_id, username, first_name, last_name, status,
                                 created_at, updated_at)
           VALUES (?, ?, ?, ?, 'none', ?, ?)
           ON CONFLICT(user_id) DO UPDATE SET
               username = excluded.username,
               first_name = COALESCE(excluded.first_name, tg_users.first_name),
               last_name = excluded.last_name,
               updated_at = excluded.updated_at""",
        (
            person.user_id,
            person.username,
            person.first_name,
            person.last_name,
            now,
            now,
        ),
    )
    row = _user_row(conn, person.user_id)
    assert row is not None
    return row


def _ensure_user(conn: sqlite3.Connection, user_id: int, now: str) -> dict:
    conn.execute(
        """INSERT OR IGNORE INTO tg_users (user_id, status, created_at, updated_at)
           VALUES (?, 'none', ?, ?)""",
        (user_id, now, now),
    )
    row = _user_row(conn, user_id)
    assert row is not None
    return row


def _upsert_chat(
    conn: sqlite3.Connection, chat: ChatInfo, now: str, *, status: str
) -> dict:
    """Insert a chat (with ``status``) or refresh its type, title and username."""
    conn.execute(
        """INSERT INTO tg_chats (chat_id, chat_type, title, username, status,
                                 created_at, updated_at)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(chat_id) DO UPDATE SET
               chat_type = COALESCE(excluded.chat_type, tg_chats.chat_type),
               title = COALESCE(excluded.title, tg_chats.title),
               username = excluded.username,
               updated_at = excluded.updated_at""",
        (
            chat.chat_id,
            chat.chat_type or None,
            chat.title,
            chat.username,
            status,
            now,
            now,
        ),
    )
    row = _chat_row(conn, chat.chat_id)
    assert row is not None
    return row


def user_label(row: Mapping[str, Any] | None, user_id: int | None = None) -> str:
    """``"Mario Rossi @mario (ID 123)"`` (whatever is known)."""
    row = row or {}
    uid = row.get("user_id", user_id)
    name = " ".join(
        part for part in (row.get("first_name"), row.get("last_name")) if part
    )
    parts = [name] if name else []
    if row.get("username"):
        parts.append(f"@{row['username']}")
    parts.append(f"(ID {uid})" if parts else f"ID {uid}")
    return " ".join(parts)


_CHAT_TYPE_LABELS = {
    "group": "gruppo",
    "supergroup": "supergruppo",
    "channel": "canale",
}


def chat_label(row: Mapping[str, Any] | None, chat_id: int | None = None) -> str:
    """``"«Amici» (supergruppo, ID -100123)"`` (whatever is known)."""
    row = row or {}
    cid = row.get("chat_id", chat_id)
    kind = _CHAT_TYPE_LABELS.get(str(row.get("chat_type") or ""), "gruppo")
    title = row.get("title")
    if title:
        return f"«{title}» ({kind}, ID {cid})"
    return f"{kind} ID {cid}"


def _row_view(row: Mapping[str, Any]) -> dict[str, Any]:
    view = dict(row)
    for key in ("is_admin", "auto_approve_groups", "is_member"):
        if key in view:
            view[key] = bool(view[key])
    return view


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------
def _stored_settings(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    rows = conn.execute(
        "SELECT key, value, updated_at, updated_by FROM access_settings"
    ).fetchall()
    return {row["key"]: dict(row) for row in rows}


def _policies(conn: sqlite3.Connection) -> dict[str, Any]:
    stored = _stored_settings(conn)
    result: dict[str, Any] = {"sources": {}, "defaults": {}, "updated": {}}
    for name, (key, choices, setting) in _SETTING_KEYS.items():
        default = str(getattr(config, setting, choices[1]))
        if default not in choices:
            default = choices[1]
        row = stored.get(key)
        value = row["value"] if row and row["value"] in choices else None
        result[name] = value or default
        result["defaults"][name] = default
        result["sources"][name] = "database" if value else "config"
        result["updated"][name] = (
            {"at": row["updated_at"], "by": row["updated_by"]} if value else None
        )
    return result


def policies() -> dict[str, Any]:
    """``{"private", "groups", "pending_groups", "defaults", "sources",
    "updated"}``: the effective policies, the configured defaults, whether
    each comes from the database or the configuration, and who changed it."""
    with db.connect() as conn:
        return _policies(conn)


def set_policies(
    *,
    private: str | None = None,
    groups: str | None = None,
    pending_groups: str | None = None,
    actor: str,
) -> dict[str, Any]:
    """Change some policies (``"default"``: back to the configuration).

    Raises :class:`AccessError` for an unknown value. Returns
    :func:`policies` after the change.
    """
    wanted = {"private": private, "groups": groups, "pending_groups": pending_groups}
    changes: dict[str, str] = {}
    for name, value in wanted.items():
        if value is None:
            continue
        key, choices, _setting = _SETTING_KEYS[name]
        text = str(value).strip().lower()
        if text != "default" and text not in choices:
            raise AccessError(
                f"Valore non valido per {name}: usa {', '.join(choices)} o default"
            )
        changes[name] = text
    now = _now()
    with db.write() as conn:
        before = _policies(conn)
        for name, value in changes.items():
            key = _SETTING_KEYS[name][0]
            if value == "default":
                conn.execute("DELETE FROM access_settings WHERE key = ?", (key,))
            else:
                conn.execute(
                    """INSERT INTO access_settings (key, value, updated_at, updated_by)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                           updated_at = excluded.updated_at,
                           updated_by = excluded.updated_by""",
                    (key, value, now, actor),
                )
        after = _policies(conn)
        changed = {
            name: after[name] for name in _SETTING_KEYS if before[name] != after[name]
        }
        if changed or changes:
            _event(
                conn,
                db.EventType.ACCESS_POLICY_CHANGED,
                actor=actor,
                changed=changed,
            )
    if changed:
        logger.warning("%s changed the access policies: %s", actor, changed)
    return after


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------
def get_user(user_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = _user_row(conn, user_id)
    return _row_view(row) if row else None


def get_chat(chat_id: int) -> dict[str, Any] | None:
    with db.connect() as conn:
        row = _chat_row(conn, chat_id)
    return _row_view(row) if row else None


def is_admin(user_id: int | None) -> bool:
    if not isinstance(user_id, int) or user_id <= 0:
        return False
    with db.connect() as conn:
        found = conn.execute(
            "SELECT 1 FROM tg_users WHERE user_id = ? AND is_admin = 1", (user_id,)
        ).fetchone()
    return found is not None


def admin_ids() -> list[int]:
    """The administrators of the bot (who get the request messages)."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT user_id FROM tg_users WHERE is_admin = 1 ORDER BY user_id"
        ).fetchall()
    return [int(row["user_id"]) for row in rows]


def _search(q: str | None, columns: Iterable[str]) -> tuple[str, list[Any]]:
    text = (q or "").strip().lstrip("@")
    if not text:
        return "", []
    pattern = f"%{db._escape_like(text.lower())}%"
    clauses = [
        f"LOWER(COALESCE({column}, '')) LIKE ? ESCAPE '\\'" for column in columns
    ]
    params: list[Any] = [pattern] * len(clauses)
    id_column = "user_id" if "first_name" in columns else "chat_id"
    try:
        number = int(text)
    except ValueError:
        number = None
    if number is not None and abs(number) < 2**63:
        clauses.append(f"{id_column} = ?")
        params.append(number)
    return "(" + " OR ".join(clauses) + ")", params


def _page(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(MAX_PAGE_SIZE, int(limit))), max(0, int(offset))


def list_users(
    *,
    status: str | None = None,
    admins: bool | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Telegram users the access control knows, most recently updated first."""
    where: list[str] = []
    params: list[Any] = []
    if status:
        if status not in USER_STATUSES:
            raise AccessError("Stato non valido")
        where.append("status = ?")
        params.append(status)
    if admins is not None:
        where.append("is_admin = ?")
        params.append(1 if admins else 0)
    clause, extra = _search(q, ("username", "first_name", "last_name"))
    if clause:
        where.append(clause)
        params.extend(extra)
    sql_where = f" WHERE {' AND '.join(where)}" if where else ""
    limit, offset = _page(limit, offset)
    with db.connect() as conn:
        (total,) = conn.execute(
            f"SELECT COUNT(*) FROM tg_users{sql_where}", params
        ).fetchone()
        rows = conn.execute(
            f"SELECT * FROM tg_users{sql_where}"
            " ORDER BY is_admin DESC, updated_at DESC, user_id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    return {"total": int(total), "items": [_row_view(dict(row)) for row in rows]}


def list_chats(
    *,
    status: str | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Groups and channels the access control knows, most recent first.

    Each item has ``added_by_label`` (who added the bot, when known).
    """
    where: list[str] = ["c.migrated_to IS NULL"]
    params: list[Any] = []
    if status:
        if status not in CHAT_STATUSES:
            raise AccessError("Stato non valido")
        where.append("c.status = ?")
        params.append(status)
    clause, extra = _search(q, ("c.title", "c.username"))
    if clause:
        where.append(clause.replace("chat_id = ?", "c.chat_id = ?"))
        params.extend(extra)
    sql_where = f" WHERE {' AND '.join(where)}"
    limit, offset = _page(limit, offset)
    with db.connect() as conn:
        (total,) = conn.execute(
            f"SELECT COUNT(*) FROM tg_chats c{sql_where}", params
        ).fetchone()
        rows = conn.execute(
            "SELECT c.*, u.username AS adder_username, u.first_name AS"
            " adder_first_name, u.last_name AS adder_last_name"
            f" FROM tg_chats c LEFT JOIN tg_users u ON u.user_id = c.added_by"
            f"{sql_where} ORDER BY c.updated_at DESC, c.chat_id LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
    items = []
    for row in rows:
        item = _row_view(dict(row))
        adder = {
            "user_id": item.pop("added_by", None),
            "username": item.pop("adder_username", None),
            "first_name": item.pop("adder_first_name", None),
            "last_name": item.pop("adder_last_name", None),
        }
        item["added_by"] = adder["user_id"]
        item["added_by_label"] = user_label(adder) if adder["user_id"] else None
        items.append(item)
    return {"total": int(total), "items": items}


def pending() -> dict[str, Any]:
    """The requests waiting for a decision: ``{"users": [...], "chats": [...]}``."""
    users = list_users(status="pending", limit=MAX_PAGE_SIZE)["items"]
    chats = list_chats(status="pending", limit=MAX_PAGE_SIZE)["items"]
    return {"users": users, "chats": chats}


def counts() -> dict[str, Any]:
    """Users and chats by status, administrators, and waiting requests."""
    with db.connect() as conn:
        users = {
            row["status"]: int(row["n"])
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM tg_users GROUP BY status"
            )
        }
        chats = {
            row["status"]: int(row["n"])
            for row in conn.execute(
                "SELECT status, COUNT(*) AS n FROM tg_chats"
                " WHERE migrated_to IS NULL GROUP BY status"
            )
        }
        (admins,) = conn.execute(
            "SELECT COUNT(*) FROM tg_users WHERE is_admin = 1"
        ).fetchone()
    return {
        "users": users,
        "chats": chats,
        "admins": int(admins),
        "pending": users.get("pending", 0) + chats.get("pending", 0),
    }


# ---------------------------------------------------------------------------
# The bot's checks
# ---------------------------------------------------------------------------
def _cooling_down(row: Mapping[str, Any], now: str) -> bool:
    age = _age_seconds(row.get("decided_at"), now)
    return age is not None and age < REQUEST_COOLDOWN_SECONDS


def check_private(person: Person, *, create: bool = True) -> PrivateVerdict:
    """A private message from ``person``: may the bot serve it?

    Admins and authorised users are served; blocked users are ignored. With
    the ``approval`` policy an unknown user (or one refused more than
    :data:`REQUEST_COOLDOWN_SECONDS` ago) gets a request, sent to the admins;
    ``create=False`` (an edited message) answers ``PENDING`` instead.
    """
    with db.connect() as conn:
        row = _user_row(conn, person.user_id)
        policy = _policies(conn)["private"]
    status = row["status"] if row else "none"
    if row and row["is_admin"]:
        return PrivateVerdict.ALLOW
    if status == "allowed":
        return PrivateVerdict.ALLOW
    if status == "blocked":
        return PrivateVerdict.BLOCKED
    if policy == "open":
        return PrivateVerdict.ALLOW
    now = _now()
    if status == "pending":
        return PrivateVerdict.PENDING
    if status == "refused" and row is not None and _cooling_down(row, now):
        return PrivateVerdict.REFUSED
    if policy == "closed":
        return PrivateVerdict.CLOSED
    if not create:
        return PrivateVerdict.PENDING
    with db.write() as conn:
        row = _upsert_person(conn, person, now)
        if row["is_admin"] or row["status"] in ("allowed", "blocked", "pending"):
            # Decided while we were looking: check again.
            return {
                "allowed": PrivateVerdict.ALLOW,
                "blocked": PrivateVerdict.BLOCKED,
                "pending": PrivateVerdict.PENDING,
            }.get(row["status"], PrivateVerdict.ALLOW)
        conn.execute(
            """UPDATE tg_users SET status = 'pending', requested_at = ?,
                   source = COALESCE(source, 'request'), updated_at = ?
               WHERE user_id = ?""",
            (now, now, person.user_id),
        )
        _request_notice(conn, "user", person.user_id)
        _event(
            conn,
            db.EventType.ACCESS_REQUESTED,
            subject="user",
            id=person.user_id,
        )
    logger.info("Access requested by user %s", person.user_id)
    return PrivateVerdict.REQUESTED


def _known_chat_verdict(
    row: Mapping[str, Any] | None,
    pol: Mapping[str, Any],
    sender_row: Mapping[str, Any] | None,
    sender_chat_row: Mapping[str, Any] | None = None,
) -> GroupVerdict | None:
    """The verdict for a recorded chat; None when it must be (re)classified."""
    if row is None:
        return None
    status = row["status"]
    if status == "allowed":
        blocked = sender_row is not None and sender_row["status"] == "blocked"
        if blocked and not sender_row["is_admin"]:
            return GroupVerdict.IGNORE_USER
        if sender_chat_row is not None and sender_chat_row["status"] == "blocked":
            return GroupVerdict.IGNORE_USER  # posting as a blocked channel
        return GroupVerdict.ALLOW
    if status in ("pending", "refused") and pol["groups"] == "open":
        return None  # anyone may add the bot: serve the chat (allowed below)
    if status == "pending":
        if pol["pending_groups"] == "leave":
            return GroupVerdict.LEAVE
        return GroupVerdict.PENDING
    if status in ("refused", "blocked"):
        return GroupVerdict.LEAVE
    return None


def check_chat(
    chat: ChatInfo, sender: Person | None = None, *, sender_chat_id: int | None = None
) -> GroupVerdict:
    """A message of a group or channel: may the bot read it?

    Allowed chats are served (except the messages of blocked users, also
    when they post as a blocked channel: ``sender_chat_id``); waiting chats
    are ignored (left with ``pending_groups`` ``leave``); refused and blocked
    chats are left. A chat the bot is in without a record (added before the
    access control, or the join update was lost) becomes a request with the
    ``approval`` policy, is served with ``open`` and left with ``admins``
    (nobody knows who added the bot).
    """
    with db.connect() as conn:
        row = _chat_row(conn, chat.chat_id)
        pol = _policies(conn)
        sender_row = _user_row(conn, sender.user_id) if sender else None
        sender_chat_row = (
            _chat_row(conn, sender_chat_id)
            if sender_chat_id is not None and sender_chat_id != chat.chat_id
            else None
        )
    verdict = _known_chat_verdict(row, pol, sender_row, sender_chat_row)
    if verdict is not None:
        return verdict
    now = _now()
    with db.write() as conn:
        current = _chat_row(conn, chat.chat_id)
        verdict = _known_chat_verdict(current, pol, sender_row, sender_chat_row)
        if verdict is not None:
            return verdict  # decided meanwhile
        _upsert_chat(conn, chat, now, status="pending")
        if pol["groups"] == "open":
            conn.execute(
                """UPDATE tg_chats SET status = 'allowed', is_member = 1,
                       source = COALESCE(source, 'open'), decided_at = ?,
                       decided_by = 'policy:open', updated_at = ?
                   WHERE chat_id = ?""",
                (now, now, chat.chat_id),
            )
            return GroupVerdict.ALLOW
        if pol["groups"] == "admins":
            conn.execute(
                """UPDATE tg_chats SET status = 'refused', is_member = 1,
                       source = COALESCE(source, 'message'), decided_at = ?,
                       decided_by = 'policy:admins', updated_at = ?
                   WHERE chat_id = ?""",
                (now, now, chat.chat_id),
            )
            return GroupVerdict.LEAVE
        conn.execute(
            """UPDATE tg_chats SET status = 'pending', is_member = 1,
                   requested_at = ?, decided_at = NULL, decided_by = NULL,
                   source = COALESCE(source, 'message'), updated_at = ?
               WHERE chat_id = ?""",
            (now, now, chat.chat_id),
        )
        _request_notice(conn, "chat", chat.chat_id)
        _event(conn, db.EventType.ACCESS_REQUESTED, subject="chat", id=chat.chat_id)
    logger.info("Unknown %s %s: access requested", chat.chat_type, chat.chat_id)
    if pol["pending_groups"] == "leave":
        return GroupVerdict.LEAVE
    return GroupVerdict.REQUESTED


def on_bot_added(chat: ChatInfo, adder: Person | None) -> JoinVerdict:
    """The bot became a member of ``chat`` (added by ``adder``)."""
    now = _now()
    with db.write() as conn:
        pol = _policies(conn)
        adder_row = _upsert_person(conn, adder, now) if adder else None
        before = _chat_row(conn, chat.chat_id)
        row = _upsert_chat(conn, chat, now, status="pending")
        conn.execute(
            "UPDATE tg_chats SET is_member = 1, added_by = COALESCE(?, added_by),"
            " updated_at = ? WHERE chat_id = ?",
            (adder.user_id if adder else None, now, chat.chat_id),
        )
        status = before["status"] if before else None
        admin = bool(adder_row and adder_row["is_admin"])
        auto = admin and bool(adder_row and adder_row["auto_approve_groups"])

        def allow(by: str, source: str) -> JoinVerdict:
            conn.execute(
                """UPDATE tg_chats SET status = 'allowed', decided_at = ?,
                       decided_by = ?, source = COALESCE(source, ?), updated_at = ?
                   WHERE chat_id = ?""",
                (now, by, source, now, chat.chat_id),
            )
            if status == "pending":
                # A request was already sent (a message arrived before this
                # update): close its messages, without greeting twice.
                _enqueue(
                    conn,
                    OUTBOX_CHAT,
                    chat_id=chat.chat_id,
                    status="allowed",
                    previous="pending",
                    actor=by,
                    quiet=True,
                )
            _event(
                conn,
                db.EventType.ACCESS_DECIDED,
                subject="chat",
                id=chat.chat_id,
                status="allowed",
                actor=by,
            )
            return JoinVerdict.WELCOME

        if status == "blocked":
            return JoinVerdict.BLOCKED
        if status == "allowed":
            return JoinVerdict.WELCOME
        if pol["groups"] == "open":
            return allow("policy:open", "open")
        if auto and adder is not None:
            return allow(f"telegram:{adder.user_id}", "admin")
        if status == "refused" and before is not None and _cooling_down(before, now):
            return JoinVerdict.REFUSED
        blocked_adder = adder_row is not None and adder_row["status"] == "blocked"
        if blocked_adder and not admin and status != "pending":
            # A blocked user cannot ask for groups either: leave, no request.
            conn.execute(
                """UPDATE tg_chats SET status = 'refused', decided_at = ?,
                       decided_by = 'policy:blocked_user', updated_at = ?
                   WHERE chat_id = ?""",
                (now, now, chat.chat_id),
            )
            return JoinVerdict.REFUSED
        if pol["groups"] == "admins" and not admin:
            conn.execute(
                """UPDATE tg_chats SET status = 'refused', decided_at = ?,
                       decided_by = 'policy:admins', updated_at = ?
                   WHERE chat_id = ?""",
                (now, now, chat.chat_id),
            )
            notice_age = _age_seconds(row.get("last_notice_at"), now)
            due = notice_age is None or notice_age >= REQUEST_COOLDOWN_SECONDS
            if due and _notify_budget_left(conn, now):
                conn.execute(
                    "UPDATE tg_chats SET last_notice_at = ? WHERE chat_id = ?",
                    (now, chat.chat_id),
                )
                _enqueue(
                    conn,
                    OUTBOX_INFO,
                    event="admins_only",
                    chat_id=chat.chat_id,
                    user_id=adder.user_id if adder else None,
                )
            _event(
                conn,
                db.EventType.ACCESS_DECIDED,
                subject="chat",
                id=chat.chat_id,
                status="refused",
                actor="policy:admins",
            )
            return JoinVerdict.ADMINS_ONLY
        if status != "pending":
            conn.execute(
                """UPDATE tg_chats SET status = 'pending', requested_at = ?,
                       decided_at = NULL, decided_by = NULL,
                       source = COALESCE(source, 'request'), updated_at = ?
                   WHERE chat_id = ?""",
                (now, now, chat.chat_id),
            )
            _request_notice(conn, "chat", chat.chat_id)
            _event(
                conn,
                db.EventType.ACCESS_REQUESTED,
                subject="chat",
                id=chat.chat_id,
                by=adder.user_id if adder else None,
            )
    logger.info(
        "Added to %s %s by %s: waiting for approval",
        chat.chat_type,
        chat.chat_id,
        adder.user_id if adder else "-",
    )
    if pol["pending_groups"] == "leave":
        return JoinVerdict.PENDING_LEAVE
    return JoinVerdict.PENDING_STAY


def on_bot_removed(chat_id: int) -> None:
    """The bot is no longer a member of ``chat_id`` (left or was removed)."""
    with db.write() as conn:
        conn.execute(
            "UPDATE tg_chats SET is_member = 0, updated_at = ? WHERE chat_id = ?",
            (_now(), chat_id),
        )


def migrate_chat(old_id: int, new_id: int) -> bool:
    """A group became a supergroup (new id): the new id inherits the status.

    The first message of the new supergroup can arrive before the migration
    notice and make a request for the new id: such an automatic request is
    replaced by the old group's decision.
    """
    if old_id == new_id:
        return False
    now = _now()
    with db.write() as conn:
        old = _chat_row(conn, old_id)
        if old is None:
            return False
        new = _chat_row(conn, new_id)
        automatic = (
            new is not None
            and new["status"] == "pending"
            and new["source"] == "message"
            and old["status"] != "pending"
        )
        if new is None or automatic:
            conn.execute("DELETE FROM tg_chats WHERE chat_id = ?", (new_id,))
            conn.execute(
                """INSERT INTO tg_chats (chat_id, chat_type, title, username, status,
                       added_by, is_member, source, requested_at, decided_at,
                       decided_by, created_at, updated_at)
                   SELECT ?, 'supergroup', title, username, status, added_by,
                       1, source, requested_at, decided_at, decided_by,
                       created_at, ?
                   FROM tg_chats WHERE chat_id = ?""",
                (new_id, now, old_id),
            )
            conn.execute(
                "UPDATE access_notices SET subject_id = ? WHERE subject_kind = 'chat'"
                " AND subject_id = ?",
                (new_id, old_id),
            )
        conn.execute(
            "UPDATE tg_chats SET migrated_to = ?, is_member = 0, updated_at = ?"
            " WHERE chat_id = ?",
            (new_id, now, old_id),
        )
    logger.info("Group %s became supergroup %s", old_id, new_id)
    return True


# ---------------------------------------------------------------------------
# Decisions (GUI and admins on Telegram)
# ---------------------------------------------------------------------------
def _decision_status(decision: str) -> str:
    status = DECISIONS.get(str(decision).strip().lower())
    if status is None:
        raise AccessError("Decisione non valida: usa allow, refuse o block")
    return status


def decide_user(user_id: int, decision: str, *, actor: str) -> dict[str, Any]:
    """Authorise (``allow``), refuse or block a user (creating the record).

    Administrators cannot be refused or blocked (remove them first). The
    user is told by the bot (outbox). Returns ``{"user", "previous",
    "changed"}``.
    """
    user_id = _valid_user_id(user_id)
    status = _decision_status(decision)
    now = _now()
    with db.write() as conn:
        row = _ensure_user(conn, user_id, now)
        previous = row["status"]
        if row["is_admin"] and status != "allowed":
            raise AccessError(
                "È un amministratore del bot: toglilo dagli amministratori prima"
            )
        changed = previous != status
        if changed:
            conn.execute(
                """UPDATE tg_users SET status = ?, decided_at = ?, decided_by = ?,
                       source = COALESCE(source, 'admin'), updated_at = ?
                   WHERE user_id = ?""",
                (status, now, actor, now, user_id),
            )
            _enqueue(
                conn,
                OUTBOX_USER,
                user_id=user_id,
                status=status,
                previous=previous,
                actor=actor,
            )
            _event(
                conn,
                db.EventType.ACCESS_DECIDED,
                subject="user",
                id=user_id,
                status=status,
                previous=previous,
                actor=actor,
            )
        row = _user_row(conn, user_id)
    cancelled: list[int] = []
    if changed:
        logger.warning(
            "%s set user %s to %s (was %s)", actor, user_id, status, previous
        )
        if status != "allowed":
            cancelled = _cancel_queued(user_id=user_id, actor=actor)
    return {
        "user": _row_view(row or {}),
        "previous": previous,
        "changed": changed,
        "cancelled": cancelled,
    }


def decide_chat(chat_id: int, decision: str, *, actor: str) -> dict[str, Any]:
    """Approve, refuse or block a group or channel (creating the record).

    Approving a chat the bot is not in authorises it in advance (it is
    accepted when someone adds the bot). Refusing or blocking a chat the bot
    is in makes it leave. Returns ``{"chat", "previous", "changed"}``.
    """
    chat_id = _valid_chat_id(chat_id)
    status = _decision_status(decision)
    now = _now()
    with db.write() as conn:
        # A group that became a supergroup: decide on the supergroup (the
        # buttons of an old request message carry the old id).
        for _hop in range(3):
            found = _chat_row(conn, chat_id)
            if found is None or not found["migrated_to"]:
                break
            chat_id = int(found["migrated_to"])
        conn.execute(
            """INSERT OR IGNORE INTO tg_chats (chat_id, status, source, created_at,
                   updated_at) VALUES (?, ?, 'admin', ?, ?)""",
            (chat_id, "none", now, now),
        )
        row = _chat_row(conn, chat_id)
        assert row is not None
        previous = row["status"]
        changed = previous != status
        if changed:
            conn.execute(
                """UPDATE tg_chats SET status = ?, decided_at = ?, decided_by = ?,
                       updated_at = ?
                   WHERE chat_id = ?""",
                (status, now, actor, now, chat_id),
            )
            _enqueue(
                conn,
                OUTBOX_CHAT,
                chat_id=chat_id,
                status=status,
                previous=previous,
                actor=actor,
            )
            _event(
                conn,
                db.EventType.ACCESS_DECIDED,
                subject="chat",
                id=chat_id,
                status=status,
                previous=None if previous == "none" else previous,
                actor=actor,
            )
        row = _chat_row(conn, chat_id)
    cancelled: list[int] = []
    if changed:
        logger.warning(
            "%s set chat %s to %s (was %s)", actor, chat_id, status, previous
        )
        if status != "allowed":
            cancelled = _cancel_queued(chat_id=chat_id, actor=actor)
    return {
        "chat": _row_view(row or {}),
        "previous": None if previous == "none" else previous,
        "changed": changed,
        "cancelled": cancelled,
    }


def _cancel_queued(
    *, chat_id: int | None = None, user_id: int | None = None, actor: str
) -> list[int]:
    """Cancel the links still queued (or deferred) of a refused or blocked
    chat, or of a refused or blocked user (their private chat and what they
    sent in groups). Jobs already running finish."""
    if chat_id is not None:
        where, params = "chat_id = ?", [chat_id]
    else:
        where, params = "(chat_id = ? OR user_id = ?)", [user_id, user_id]
    with db.connect() as conn:
        rows = conn.execute(
            f"SELECT id FROM requests WHERE status = ? AND {where} LIMIT 5000",
            [db.Status.QUEUED, *params],
        ).fetchall()
    ids = [int(row["id"]) for row in rows]
    if not ids:
        return []
    cancelled = db.cancel_requests(ids, actor=actor)
    if cancelled:
        logger.info(
            "Cancelled %d queued request(s) of %s %s (access)",
            len(cancelled),
            "chat" if chat_id is not None else "user",
            chat_id if chat_id is not None else user_id,
        )
    return cancelled


# ---------------------------------------------------------------------------
# Administrators
# ---------------------------------------------------------------------------
def add_admin(
    user_id: int,
    *,
    actor: str,
    source: str,
    auto_approve_groups: bool | None = None,
) -> dict[str, Any]:
    """Make ``user_id`` an administrator of the bot (authorised too)."""
    user_id = _valid_user_id(user_id)
    now = _now()
    with db.write() as conn:
        row = _ensure_user(conn, user_id, now)
        was_admin = bool(row["is_admin"])
        auto = (
            bool(row["auto_approve_groups"])
            if auto_approve_groups is None
            else bool(auto_approve_groups)
        )
        conn.execute(
            """UPDATE tg_users SET is_admin = 1, status = 'allowed',
                   auto_approve_groups = ?,
                   admin_source = CASE WHEN admin_source = 'config' THEN 'config'
                                       ELSE ? END,
                   decided_at = COALESCE(decided_at, ?),
                   decided_by = COALESCE(decided_by, ?),
                   source = COALESCE(source, ?), updated_at = ?
               WHERE user_id = ?""",
            (int(auto), source, now, actor, source, now, user_id),
        )
        if not was_admin:
            _enqueue(conn, OUTBOX_ADMIN, user_id=user_id, admin=True, actor=actor)
        _event(
            conn,
            db.EventType.ACCESS_ADMIN_CHANGED,
            id=user_id,
            admin=True,
            auto_approve_groups=auto,
            actor=actor,
        )
        row = _user_row(conn, user_id)
    if not was_admin:
        logger.warning("%s made user %s an administrator of the bot", actor, user_id)
    return _row_view(row or {})


def remove_admin(user_id: int, *, actor: str) -> dict[str, Any]:
    """Take the administrator role away (the user stays authorised)."""
    user_id = _valid_user_id(user_id)
    now = _now()
    with db.write() as conn:
        row = _user_row(conn, user_id)
        if row is None or not row["is_admin"]:
            raise AccessError("Non è un amministratore del bot")
        if row["admin_source"] == "config":
            raise AccessError(
                "È in BOT_ADMIN_IDS: toglilo dalla configurazione per rimuoverlo"
            )
        conn.execute(
            """UPDATE tg_users SET is_admin = 0, admin_source = NULL,
                   auto_approve_groups = 0, updated_at = ?
               WHERE user_id = ?""",
            (now, user_id),
        )
        _enqueue(conn, OUTBOX_ADMIN, user_id=user_id, admin=False, actor=actor)
        _event(
            conn,
            db.EventType.ACCESS_ADMIN_CHANGED,
            id=user_id,
            admin=False,
            actor=actor,
        )
        row = _user_row(conn, user_id)
    logger.warning("%s removed user %s from the administrators", actor, user_id)
    return _row_view(row or {})


def set_auto_approve(user_id: int, value: bool, *, actor: str) -> dict[str, Any]:
    """Whether the groups this admin adds the bot to are approved at once."""
    user_id = _valid_user_id(user_id)
    with db.write() as conn:
        row = _user_row(conn, user_id)
        if row is None or not row["is_admin"]:
            raise AccessError("Non è un amministratore del bot")
        conn.execute(
            "UPDATE tg_users SET auto_approve_groups = ?, updated_at = ?"
            " WHERE user_id = ?",
            (1 if value else 0, _now(), user_id),
        )
        _event(
            conn,
            db.EventType.ACCESS_ADMIN_CHANGED,
            id=user_id,
            admin=True,
            auto_approve_groups=bool(value),
            actor=actor,
        )
        row = _user_row(conn, user_id)
    return _row_view(row or {})


def sync_config_admins(ids: Iterable[int]) -> dict[str, list[int]]:
    """Make ``BOT_ADMIN_IDS`` administrators; demote those removed from it."""
    wanted = [int(i) for i in ids if isinstance(i, int) and i > 0]
    now = _now()
    added: list[int] = []
    removed: list[int] = []
    with db.write() as conn:
        for user_id in wanted:
            row = _ensure_user(conn, user_id, now)
            if row["admin_source"] != "config" or not row["is_admin"]:
                if not row["is_admin"]:
                    added.append(user_id)
                conn.execute(
                    """UPDATE tg_users SET is_admin = 1, admin_source = 'config',
                           status = 'allowed', source = COALESCE(source, 'config'),
                           decided_at = COALESCE(decided_at, ?),
                           decided_by = COALESCE(decided_by, 'config'),
                           updated_at = ?
                       WHERE user_id = ?""",
                    (now, now, user_id),
                )
        marks = ",".join("?" * len(wanted))
        sql = "SELECT user_id FROM tg_users WHERE admin_source = 'config'"
        if wanted:
            sql += f" AND user_id NOT IN ({marks})"
        for row in conn.execute(sql, wanted).fetchall():
            removed.append(int(row["user_id"]))
        for user_id in removed:
            conn.execute(
                """UPDATE tg_users SET is_admin = 0, admin_source = NULL,
                       auto_approve_groups = 0, updated_at = ?
                   WHERE user_id = ?""",
                (now, user_id),
            )
        for user_id in added:
            _enqueue(conn, OUTBOX_ADMIN, user_id=user_id, admin=True, actor="config")
        for user_id in removed:
            _enqueue(conn, OUTBOX_ADMIN, user_id=user_id, admin=False, actor="config")
        if added or removed:
            _event(
                conn,
                db.EventType.ACCESS_ADMIN_CHANGED,
                added=added,
                removed=removed,
                actor="config",
            )
    if added or removed:
        logger.info("BOT_ADMIN_IDS: added %s, removed %s", added, removed)
    return {"added": added, "removed": removed}


# ---------------------------------------------------------------------------
# Pairing code (GUI -> /abbina in the bot)
# ---------------------------------------------------------------------------
def _normalize_code(code: str) -> str:
    return "".join(ch for ch in str(code).upper() if ch.isalnum())


def _code_hash(code: str) -> str:
    return hashlib.sha256(f"smr-pairing:{_normalize_code(code)}".encode()).hexdigest()


def create_pairing(*, actor: str) -> dict[str, Any]:
    """A new one-time code: whoever sends ``/abbina <code>`` to the bot in
    private within :data:`PAIRING_TTL_SECONDS` becomes an administrator.

    Replaces the previous code. Only its hash is stored. Returns ``{"code",
    "expires_at"}``.
    """
    raw = "".join(secrets.choice(PAIRING_ALPHABET) for _ in range(PAIRING_LENGTH))
    code = f"{raw[:5]}-{raw[5:]}"
    now = _now()
    expires = db.iso_from_ts(db.ts_from_iso(now) + PAIRING_TTL_SECONDS)
    value = json.dumps(
        {"hash": _code_hash(code), "expires_at": expires, "failures": 0, "by": actor}
    )
    with db.write() as conn:
        conn.execute(
            """INSERT INTO access_settings (key, value, updated_at, updated_by)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(key) DO UPDATE SET value = excluded.value,
                   updated_at = excluded.updated_at, updated_by = excluded.updated_by""",
            (_PAIRING_KEY, value, now, actor),
        )
        _event(conn, db.EventType.ACCESS_PAIRING, action="created", actor=actor)
    logger.warning("%s created a pairing code for a bot administrator", actor)
    return {"code": code, "expires_at": expires}


def _load_pairing(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = _row(
        conn,
        "SELECT value, updated_by FROM access_settings WHERE key = ?",
        (_PAIRING_KEY,),
    )
    if row is None:
        return None
    try:
        value = json.loads(row["value"] or "")
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def pairing_status() -> dict[str, Any]:
    """``{"active": bool, "expires_at": str | None}`` (never the code)."""
    with db.connect() as conn:
        value = _load_pairing(conn)
    if not value:
        return {"active": False, "expires_at": None}
    expires = value.get("expires_at")
    if not isinstance(expires, str) or (_age_seconds(expires, _now()) or 0) >= 0:
        return {"active": False, "expires_at": None}
    return {"active": True, "expires_at": expires}


def cancel_pairing(*, actor: str) -> bool:
    with db.write() as conn:
        cur = conn.execute("DELETE FROM access_settings WHERE key = ?", (_PAIRING_KEY,))
        if cur.rowcount:
            _event(conn, db.EventType.ACCESS_PAIRING, action="cancelled", actor=actor)
    return bool(cur.rowcount)


def claim_pairing(person: Person, code: str) -> bool:
    """``/abbina <code>``: the sender becomes an administrator if it matches.

    The code works once; after :data:`PAIRING_MAX_FAILURES` wrong attempts
    (anyone's) it is dropped.
    """
    now = _now()
    candidate = _code_hash(code)
    with db.write() as conn:
        value = _load_pairing(conn)
        if not value:
            return False
        expires = value.get("expires_at")
        expired = not isinstance(expires, str) or (_age_seconds(expires, now) or 0) >= 0
        stored = value.get("hash")
        if expired or not isinstance(stored, str):
            conn.execute("DELETE FROM access_settings WHERE key = ?", (_PAIRING_KEY,))
            return False
        if not hmac.compare_digest(stored, candidate):
            failures = int(value.get("failures") or 0) + 1
            if failures >= PAIRING_MAX_FAILURES:
                conn.execute(
                    "DELETE FROM access_settings WHERE key = ?", (_PAIRING_KEY,)
                )
                _event(
                    conn,
                    db.EventType.ACCESS_PAIRING,
                    action="dropped",
                    actor=f"telegram:{person.user_id}",
                )
                logger.warning("Pairing code dropped after %d wrong attempts", failures)
            else:
                value["failures"] = failures
                conn.execute(
                    "UPDATE access_settings SET value = ? WHERE key = ?",
                    (json.dumps(value), _PAIRING_KEY),
                )
            return False
        conn.execute("DELETE FROM access_settings WHERE key = ?", (_PAIRING_KEY,))
        _upsert_person(conn, person, now)
        _event(
            conn,
            db.EventType.ACCESS_PAIRING,
            action="claimed",
            actor=f"telegram:{person.user_id}",
        )
    add_admin(person.user_id, actor=f"telegram:{person.user_id}", source="pairing")
    logger.warning(
        "User %s became an administrator with the pairing code", person.user_id
    )
    return True


# ---------------------------------------------------------------------------
# Outbox and notices (run by src.access_bot)
# ---------------------------------------------------------------------------
def claim_outbox(limit: int = 20) -> list[dict[str, Any]]:
    """Due outbox rows (oldest first), payload decoded; ``attempts`` +1."""
    now = _now()
    with db.write() as conn:
        rows = conn.execute(
            """SELECT * FROM access_outbox
               WHERE done_at IS NULL AND (not_before IS NULL OR not_before <= ?)
               ORDER BY id LIMIT ?""",
            (now, int(limit)),
        ).fetchall()
        items = []
        for row in rows:
            conn.execute(
                "UPDATE access_outbox SET attempts = attempts + 1 WHERE id = ?",
                (row["id"],),
            )
            item = dict(row)
            item["attempts"] = int(item["attempts"]) + 1
            try:
                item["payload"] = json.loads(row["payload"])
            except ValueError:
                item["payload"] = {}
            items.append(item)
    return items


def finish_outbox(
    outbox_id: int, *, error: str | None = None, attempts: int = 1
) -> None:
    """Mark a row done, or (``error``) retry it later until it gives up."""
    now = _now()
    with db.write() as conn:
        if error is None or attempts >= OUTBOX_MAX_ATTEMPTS:
            conn.execute(
                "UPDATE access_outbox SET done_at = ?, last_error = ? WHERE id = ?",
                (now, error, outbox_id),
            )
            return
        retry = db.iso_from_ts(db.ts_from_iso(now) + min(300.0, 5.0 * 2**attempts))
        conn.execute(
            "UPDATE access_outbox SET not_before = ?, last_error = ? WHERE id = ?",
            (retry, error[:500], outbox_id),
        )


def prune_outbox(keep_days: float = OUTBOX_KEEP_DAYS) -> int:
    since = db.iso_from_ts(db.ts_from_iso(_now()) - keep_days * 86400)
    with db.write() as conn:
        cur = conn.execute(
            "DELETE FROM access_outbox WHERE done_at IS NOT NULL AND done_at < ?",
            (since,),
        )
        # Request messages older than this are not edited any more.
        conn.execute(
            "DELETE FROM access_notices WHERE created_at < ?",
            (db.iso_from_ts(db.ts_from_iso(_now()) - 30 * 86400),),
        )
    return int(cur.rowcount)


def add_notice(kind: str, subject_id: int, admin_id: int, message_id: int) -> None:
    with db.write() as conn:
        conn.execute(
            """INSERT INTO access_notices (subject_kind, subject_id, admin_id,
                   message_id, created_at) VALUES (?, ?, ?, ?, ?)""",
            (kind, subject_id, admin_id, message_id, _now()),
        )


def notice_admins(kind: str, subject_id: int) -> set[int]:
    """The admins who already have a request message about a subject."""
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT admin_id FROM access_notices WHERE subject_kind = ?"
            " AND subject_id = ?",
            (kind, subject_id),
        ).fetchall()
    return {int(row["admin_id"]) for row in rows}


def take_notices(kind: str, subject_id: int) -> list[dict[str, Any]]:
    """The request messages about a subject (removed: they are edited once)."""
    with db.write() as conn:
        rows = conn.execute(
            "SELECT * FROM access_notices WHERE subject_kind = ? AND subject_id = ?",
            (kind, subject_id),
        ).fetchall()
        conn.execute(
            "DELETE FROM access_notices WHERE subject_kind = ? AND subject_id = ?",
            (kind, subject_id),
        )
    return [dict(row) for row in rows]


def mark_left(chat_id: int) -> None:
    on_bot_removed(chat_id)
