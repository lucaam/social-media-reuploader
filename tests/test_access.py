"""Access control rules (src/access.py) on a real temporary database."""

import json
import sqlite3

import pytest

from src import access, config, db
from src.access import (
    AccessError,
    ChatInfo,
    GroupVerdict,
    JoinVerdict,
    Person,
    PrivateVerdict,
)

ALICE = Person(101, "alice", "Alice", "Rossi")
BOB = Person(202, "bob", "Bob", None)
ADMIN = Person(900, "boss", "Capo", None)
GROUP = ChatInfo(-1001, "supergroup", "Amici", None)
CHANNEL = ChatInfo(-1002, "channel", "Notizie", "notizie")


@pytest.fixture(autouse=True)
def database(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    # The real defaults (tests/conftest.py opens them for the other tests).
    monkeypatch.setattr(config, "ACCESS_PRIVATE_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_PENDING_GROUPS", "stay")
    db.init_db()


def outbox():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT kind, payload FROM access_outbox ORDER BY id"
        ).fetchall()
    return [(row["kind"], json.loads(row["payload"])) for row in rows]


def events(prefix="access_"):
    return [e for e in db.list_events_after(0) if str(e.get("type")).startswith(prefix)]


def age(table, key, value, seconds):
    """Move a row's decided_at into the past."""
    past = db.iso_from_ts(db.ts_from_iso(db.now_iso()) - seconds)
    column = "user_id" if table == "tg_users" else "chat_id"
    with db.write() as conn:
        conn.execute(
            f"UPDATE {table} SET decided_at = ? WHERE {column} = ?", (past, value)
        )


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------
def test_policies_default_to_the_configuration():
    pol = access.policies()
    assert (pol["private"], pol["groups"], pol["pending_groups"]) == (
        "approval",
        "approval",
        "stay",
    )
    assert pol["sources"] == {
        "private": "config",
        "groups": "config",
        "pending_groups": "config",
    }


def test_set_policies_stores_them_and_default_goes_back(monkeypatch):
    pol = access.set_policies(groups="admins", pending_groups="leave", actor="gui")
    assert pol["groups"] == "admins" and pol["pending_groups"] == "leave"
    assert pol["sources"]["groups"] == "database"
    assert pol["updated"]["groups"]["by"] == "gui"
    # A new default from the configuration does not override the stored one.
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "open")
    assert access.policies()["groups"] == "admins"
    pol = access.set_policies(groups="default", actor="gui")
    assert pol["groups"] == "open" and pol["sources"]["groups"] == "config"
    (changed,) = [e for e in events() if e["type"] == "access_policy_changed"][-1:]
    assert changed["changed"] == {"groups": "open"}


@pytest.mark.parametrize(
    "kwargs", [{"private": "admins"}, {"groups": "closed"}, {"pending_groups": "x"}]
)
def test_invalid_policy_values_are_refused(kwargs):
    with pytest.raises(AccessError):
        access.set_policies(actor="gui", **kwargs)


# ---------------------------------------------------------------------------
# Private chats
# ---------------------------------------------------------------------------
def test_unknown_user_asks_once_and_the_admins_are_told():
    assert access.check_private(ALICE) is PrivateVerdict.REQUESTED
    user = access.get_user(ALICE.user_id)
    assert user["status"] == "pending" and user["username"] == "alice"
    assert user["first_name"] == "Alice" and user["requested_at"]
    assert outbox() == [("notify_request", {"id": 101, "subject": "user"})]
    # Later messages do not create a second request.
    assert access.check_private(ALICE) is PrivateVerdict.PENDING
    assert len(outbox()) == 1
    assert [e["type"] for e in events()] == ["access_requested"]


def test_authorised_users_and_admins_are_served():
    access.decide_user(ALICE.user_id, "allow", actor="gui")
    assert access.check_private(ALICE) is PrivateVerdict.ALLOW
    access.add_admin(ADMIN.user_id, actor="gui", source="gui")
    assert access.check_private(ADMIN) is PrivateVerdict.ALLOW


def test_blocked_users_are_ignored_whatever_the_policy():
    access.decide_user(BOB.user_id, "block", actor="gui")
    assert access.check_private(BOB) is PrivateVerdict.BLOCKED
    access.set_policies(private="open", actor="gui")
    assert access.check_private(BOB) is PrivateVerdict.BLOCKED


def test_open_policy_serves_unknown_users_without_a_record():
    access.set_policies(private="open", actor="gui")
    assert access.check_private(ALICE) is PrivateVerdict.ALLOW
    assert access.get_user(ALICE.user_id) is None


def test_closed_policy_creates_no_request():
    access.set_policies(private="closed", actor="gui")
    assert access.check_private(ALICE) is PrivateVerdict.CLOSED
    assert access.get_user(ALICE.user_id) is None and outbox() == []


def test_refused_user_can_ask_again_only_after_the_cooldown():
    access.check_private(ALICE)
    access.decide_user(ALICE.user_id, "refuse", actor="gui")
    assert access.check_private(ALICE) is PrivateVerdict.REFUSED
    age("tg_users", "user_id", ALICE.user_id, access.REQUEST_COOLDOWN_SECONDS + 5)
    assert access.check_private(ALICE) is PrivateVerdict.REQUESTED
    assert access.get_user(ALICE.user_id)["status"] == "pending"


def test_request_messages_are_capped_per_hour(monkeypatch, caplog):
    monkeypatch.setattr(access, "NOTIFY_LIMIT_PER_HOUR", 2)
    for user_id in (1, 2, 3, 4):
        assert access.check_private(Person(user_id)) is PrivateVerdict.REQUESTED
    assert [p["id"] for kind, p in outbox() if kind == "notify_request"] == [1, 2]
    assert len(access.pending()["users"]) == 4
    assert "listed in /richieste" in caplog.text


# ---------------------------------------------------------------------------
# Decisions
# ---------------------------------------------------------------------------
def test_decide_user_records_who_and_queues_the_message():
    access.check_private(ALICE)
    result = access.decide_user(ALICE.user_id, "allow", actor="admin@example.com")
    assert result["changed"] and result["previous"] == "pending"
    assert result["user"]["status"] == "allowed"
    assert result["user"]["decided_by"] == "admin@example.com"
    assert outbox()[-1] == (
        "user_decision",
        {
            "actor": "admin@example.com",
            "previous": "pending",
            "status": "allowed",
            "user_id": 101,
        },
    )
    again = access.decide_user(ALICE.user_id, "allow", actor="gui")
    assert not again["changed"] and len(outbox()) == 2


def test_decide_user_creates_unknown_users_by_id():
    result = access.decide_user(555, "allow", actor="gui")
    assert result["previous"] == "none" and result["user"]["status"] == "allowed"


@pytest.mark.parametrize("bad", [0, -5, 2**53, True, "12"])
def test_decide_user_refuses_invalid_ids(bad):
    with pytest.raises(AccessError):
        access.decide_user(bad, "allow", actor="gui")


def test_admins_cannot_be_refused_or_blocked():
    access.add_admin(ADMIN.user_id, actor="gui", source="gui")
    with pytest.raises(AccessError, match="amministratore"):
        access.decide_user(ADMIN.user_id, "block", actor="gui")


def test_unknown_decision_is_refused():
    with pytest.raises(AccessError):
        access.decide_user(ALICE.user_id, "maybe", actor="gui")
    with pytest.raises(AccessError):
        access.decide_chat(GROUP.chat_id, "allow-ish", actor="gui")


def test_decide_chat_in_advance_and_by_id():
    result = access.decide_chat(-100555, "allow", actor="gui")
    assert result["previous"] is None and result["chat"]["status"] == "allowed"
    assert result["chat"]["is_member"] is False
    with pytest.raises(AccessError):
        access.decide_chat(555, "allow", actor="gui")  # a user id


# ---------------------------------------------------------------------------
# Groups and channels
# ---------------------------------------------------------------------------
def test_group_added_by_a_user_waits_for_approval():
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.PENDING_STAY
    chat = access.get_chat(GROUP.chat_id)
    assert chat["status"] == "pending" and chat["is_member"] is True
    assert chat["added_by"] == ALICE.user_id and chat["title"] == "Amici"
    assert outbox() == [("notify_request", {"id": GROUP.chat_id, "subject": "chat"})]
    assert access.check_chat(GROUP, BOB) is GroupVerdict.PENDING
    # The adder is known (names for the console) but has no private access.
    assert access.get_user(ALICE.user_id)["status"] == "none"


def test_pending_groups_leave_mode():
    access.set_policies(pending_groups="leave", actor="gui")
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.PENDING_LEAVE
    assert access.check_chat(GROUP, BOB) is GroupVerdict.LEAVE


def test_admin_without_auto_approve_still_needs_a_confirmation():
    access.add_admin(ADMIN.user_id, actor="gui", source="gui")
    assert access.on_bot_added(GROUP, ADMIN) is JoinVerdict.PENDING_STAY


def test_admin_with_auto_approve_adds_groups_at_once():
    access.add_admin(ADMIN.user_id, actor="gui", source="gui", auto_approve_groups=True)
    assert access.on_bot_added(GROUP, ADMIN) is JoinVerdict.WELCOME
    chat = access.get_chat(GROUP.chat_id)
    assert chat["status"] == "allowed" and chat["decided_by"] == "telegram:900"
    assert outbox()[-1][0] != "notify_request"
    assert access.check_chat(GROUP, BOB) is GroupVerdict.ALLOW


def test_admins_only_policy_makes_the_bot_leave_and_tells_the_admins_once():
    access.set_policies(groups="admins", actor="gui")
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.ADMINS_ONLY
    assert access.get_chat(GROUP.chat_id)["status"] == "refused"
    infos = [p for kind, p in outbox() if kind == "notify_info"]
    assert infos == [{"chat_id": GROUP.chat_id, "event": "admins_only", "user_id": 101}]
    access.on_bot_removed(GROUP.chat_id)
    # Added again at once: refused recently, no new message to the admins.
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.REFUSED
    assert len([k for k, _ in outbox() if k == "notify_info"]) == 1


def test_admins_only_policy_with_an_admin_still_asks_without_auto_approve():
    access.set_policies(groups="admins", actor="gui")
    access.add_admin(ADMIN.user_id, actor="gui", source="gui")
    assert access.on_bot_added(GROUP, ADMIN) is JoinVerdict.PENDING_STAY


def test_open_group_policy_accepts_any_group():
    access.set_policies(groups="open", actor="gui")
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.WELCOME
    assert access.get_chat(GROUP.chat_id)["decided_by"] == "policy:open"


def test_blocked_group_is_left_even_with_the_open_policy():
    access.decide_chat(GROUP.chat_id, "block", actor="gui")
    access.set_policies(groups="open", actor="gui")
    assert access.on_bot_added(GROUP, ADMIN) is JoinVerdict.BLOCKED
    assert access.check_chat(GROUP, BOB) is GroupVerdict.LEAVE


def test_refused_group_can_be_requested_again_after_the_cooldown():
    access.on_bot_added(GROUP, ALICE)
    access.decide_chat(GROUP.chat_id, "refuse", actor="gui")
    access.on_bot_removed(GROUP.chat_id)
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.REFUSED
    age("tg_chats", "chat_id", GROUP.chat_id, access.REQUEST_COOLDOWN_SECONDS + 5)
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.PENDING_STAY
    assert [k for k, _ in outbox()].count("notify_request") == 2


def test_blocked_user_cannot_request_groups():
    access.decide_user(BOB.user_id, "block", actor="gui")
    assert access.on_bot_added(GROUP, BOB) is JoinVerdict.REFUSED
    assert "notify_request" not in [k for k, _ in outbox()]


def test_approved_in_advance_group_is_welcome():
    access.decide_chat(GROUP.chat_id, "allow", actor="gui")
    assert access.on_bot_added(GROUP, ALICE) is JoinVerdict.WELCOME


def test_unknown_group_message_becomes_a_request():
    assert access.check_chat(GROUP, ALICE) is GroupVerdict.REQUESTED
    assert access.get_chat(GROUP.chat_id)["status"] == "pending"
    assert access.check_chat(GROUP, ALICE) is GroupVerdict.PENDING
    assert [k for k, _ in outbox()] == ["notify_request"]


def test_unknown_group_with_the_open_policy_is_served():
    access.set_policies(groups="open", actor="gui")
    assert access.check_chat(CHANNEL) is GroupVerdict.ALLOW
    assert access.get_chat(CHANNEL.chat_id)["status"] == "allowed"


def test_blocked_users_are_ignored_in_allowed_groups():
    access.decide_chat(GROUP.chat_id, "allow", actor="gui")
    access.decide_user(BOB.user_id, "block", actor="gui")
    assert access.check_chat(GROUP, BOB) is GroupVerdict.IGNORE_USER
    assert access.check_chat(GROUP, ALICE) is GroupVerdict.ALLOW
    assert access.check_chat(GROUP, None) is GroupVerdict.ALLOW


def test_supergroup_migration_keeps_the_status():
    access.decide_chat(-555, "allow", actor="gui")
    assert access.migrate_chat(-555, -100555)
    assert access.get_chat(-100555)["status"] == "allowed"
    assert access.get_chat(-555)["migrated_to"] == -100555
    assert not access.migrate_chat(-777, -100777)  # unknown group


# ---------------------------------------------------------------------------
# Administrators
# ---------------------------------------------------------------------------
def test_add_and_remove_admins():
    user = access.add_admin(
        ADMIN.user_id, actor="gui", source="gui", auto_approve_groups=True
    )
    assert user["is_admin"] and user["status"] == "allowed"
    assert user["auto_approve_groups"] and user["admin_source"] == "gui"
    assert access.is_admin(ADMIN.user_id) and access.admin_ids() == [900]
    assert outbox()[-1] == (
        "admin_changed",
        {"actor": "gui", "admin": True, "user_id": 900},
    )
    user = access.set_auto_approve(ADMIN.user_id, False, actor="gui")
    assert user["auto_approve_groups"] is False
    user = access.remove_admin(ADMIN.user_id, actor="gui")
    assert not user["is_admin"] and user["status"] == "allowed"
    assert not access.is_admin(ADMIN.user_id)
    with pytest.raises(AccessError):
        access.remove_admin(ADMIN.user_id, actor="gui")
    with pytest.raises(AccessError):
        access.set_auto_approve(ALICE.user_id, True, actor="gui")


def test_config_admins_are_synced_and_cannot_be_removed_elsewhere():
    result = access.sync_config_admins([900, 901])
    assert result == {"added": [900, 901], "removed": []}
    with pytest.raises(AccessError, match="BOT_ADMIN_IDS"):
        access.remove_admin(900, actor="gui")
    assert access.sync_config_admins([900, 901]) == {"added": [], "removed": []}
    # Promoting a config admin from the console keeps it a config admin.
    access.add_admin(900, actor="gui", source="gui")
    assert access.get_user(900)["admin_source"] == "config"
    result = access.sync_config_admins([901])
    assert result == {"added": [], "removed": [900]}
    assert not access.is_admin(900) and access.is_admin(901)


# ---------------------------------------------------------------------------
# Pairing
# ---------------------------------------------------------------------------
def test_pairing_code_makes_an_admin_once():
    pairing = access.create_pairing(actor="gui")
    code = pairing["code"]
    assert len(code) == 11 and code[5] == "-"
    assert set(code.replace("-", "")) <= set(access.PAIRING_ALPHABET)
    assert access.pairing_status()["active"]
    with db.connect() as conn:
        (stored,) = conn.execute(
            "SELECT value FROM access_settings WHERE key = 'pairing'"
        ).fetchone()
    assert code not in stored and code.replace("-", "") not in stored
    # Case and dashes do not matter; the code works once.
    assert access.claim_pairing(ALICE, code.lower().replace("-", " "))
    assert access.is_admin(ALICE.user_id)
    assert access.get_user(ALICE.user_id)["admin_source"] == "pairing"
    assert not access.pairing_status()["active"]
    assert not access.claim_pairing(BOB, code)


def test_pairing_code_is_dropped_after_too_many_wrong_attempts(monkeypatch):
    monkeypatch.setattr(access, "PAIRING_MAX_FAILURES", 3)
    code = access.create_pairing(actor="gui")["code"]
    for _ in range(3):
        assert not access.claim_pairing(BOB, "AAAA-AAAA")
    assert not access.pairing_status()["active"]
    assert not access.claim_pairing(BOB, code)


def test_expired_pairing_code_does_not_work(monkeypatch):
    code = access.create_pairing(actor="gui")["code"]
    later = db.iso_from_ts(
        db.ts_from_iso(db.now_iso()) + access.PAIRING_TTL_SECONDS + 1
    )
    monkeypatch.setattr(access, "_now", lambda: later)
    assert not access.pairing_status()["active"]
    assert not access.claim_pairing(ALICE, code)
    assert not access.is_admin(ALICE.user_id)


def test_cancel_pairing():
    access.create_pairing(actor="gui")
    assert access.cancel_pairing(actor="gui")
    assert not access.pairing_status()["active"]
    assert not access.cancel_pairing(actor="gui")


# ---------------------------------------------------------------------------
# Lists, outbox, migration
# ---------------------------------------------------------------------------
def test_lists_search_and_counts():
    access.check_private(ALICE)
    access.check_private(BOB)
    access.decide_user(BOB.user_id, "allow", actor="gui")
    access.on_bot_added(GROUP, ALICE)
    assert access.list_users(q="@ALI")["total"] == 1
    assert access.list_users(q="202")["items"][0]["user_id"] == 202
    assert access.list_users(status="allowed")["total"] == 1
    chats = access.list_chats(q="amic")
    assert chats["total"] == 1
    assert chats["items"][0]["added_by_label"] == "Alice Rossi @alice (ID 101)"
    summary = access.counts()
    assert summary["pending"] == 2 and summary["users"]["allowed"] == 1
    with pytest.raises(AccessError):
        access.list_users(status="weird")


def test_outbox_claim_retry_and_finish():
    access.check_private(ALICE)
    (row,) = access.claim_outbox()
    assert row["attempts"] == 1 and row["payload"] == {"id": 101, "subject": "user"}
    access.finish_outbox(row["id"], error="network", attempts=row["attempts"])
    assert access.claim_outbox() == []  # retried later
    access.finish_outbox(row["id"])
    assert access.claim_outbox() == []
    with db.connect() as conn:
        (done,) = conn.execute(
            "SELECT done_at FROM access_outbox WHERE id = ?", (row["id"],)
        ).fetchone()
    assert done


def test_outbox_gives_up_after_the_last_attempt():
    access.check_private(ALICE)
    (row,) = access.claim_outbox()
    access.finish_outbox(row["id"], error="boom", attempts=access.OUTBOX_MAX_ATTEMPTS)
    with db.connect() as conn:
        found = conn.execute(
            "SELECT done_at, last_error FROM access_outbox WHERE id = ?", (row["id"],)
        ).fetchone()
    assert found["done_at"] and found["last_error"] == "boom"


def test_notices_are_taken_once():
    access.add_notice("chat", GROUP.chat_id, 900, 55)
    access.add_notice("chat", GROUP.chat_id, 901, 56)
    taken = access.take_notices("chat", GROUP.chat_id)
    assert sorted(n["message_id"] for n in taken) == [55, 56]
    assert access.take_notices("chat", GROUP.chat_id) == []


def test_migration_authorises_the_chats_that_already_used_the_bot(
    tmp_path, monkeypatch
):
    path = tmp_path / "old.db"
    monkeypatch.setenv("REQUESTS_DB", str(path))
    with db.connect() as conn:
        pass  # schema 8
    # Build a version-7 database with requests from a group and a user.
    conn = sqlite3.connect(path)
    for table in (
        "tg_users",
        "tg_chats",
        "access_settings",
        "access_outbox",
        "access_notices",
    ):
        conn.execute(f"DROP TABLE {table}")
    conn.execute("PRAGMA user_version = 7")
    for chat_id, chat_type in (
        (-1009, "supergroup"),
        (-1009, "supergroup"),
        (42, "private"),
        (-7, None),
    ):
        conn.execute(
            "INSERT INTO requests (chat_id, url, status, created_at, chat_type)"
            " VALUES (?, 'https://x', 'done', '2026-01-01T00:00:00.000000+00:00', ?)",
            (chat_id, chat_type),
        )
    conn.commit()
    conn.close()
    db.init_db()
    assert access.get_chat(-1009)["status"] == "allowed"
    assert access.get_chat(-1009)["source"] == "preexisting"
    assert access.get_chat(-7)["status"] == "allowed"
    assert access.get_user(42)["status"] == "allowed"
    assert access.get_user(42)["source"] == "preexisting"
    assert access.counts()["pending"] == 0


# ---------------------------------------------------------------------------
# Configuration helpers
# ---------------------------------------------------------------------------
def test_env_id_list_keeps_valid_ids_and_warns(monkeypatch):
    monkeypatch.setattr(config, "CONFIG_WARNINGS", [])
    monkeypatch.setenv("BOT_ADMIN_IDS", " 123, abc, -5, 123, 9007199254740993, 456 ")
    assert config.env_id_list("BOT_ADMIN_IDS") == (123, 456)
    assert len(config.CONFIG_WARNINGS) == 3
    monkeypatch.delenv("BOT_ADMIN_IDS")
    assert config.env_id_list("BOT_ADMIN_IDS") == ()


def test_env_choice_falls_back_to_the_default(monkeypatch):
    monkeypatch.setattr(config, "CONFIG_WARNINGS", [])
    monkeypatch.setenv("ACCESS_GROUP_POLICY", "Admins")
    assert (
        config.env_choice("ACCESS_GROUP_POLICY", "approval", access.GROUP_POLICIES)
        == "admins"
    )
    monkeypatch.setenv("ACCESS_GROUP_POLICY", "everyone")
    assert (
        config.env_choice("ACCESS_GROUP_POLICY", "approval", access.GROUP_POLICIES)
        == "approval"
    )
    assert "ACCESS_GROUP_POLICY" in config.CONFIG_WARNINGS[0]


def test_summary_reports_the_access_defaults(monkeypatch):
    monkeypatch.setattr(config, "BOT_ADMIN_IDS", (1, 2))
    summary = config.summary()
    assert summary["bot_admins_configured"] == 2
    assert summary["access_group_policy_default"] == "approval"


# ---------------------------------------------------------------------------
# Review fixes
# ---------------------------------------------------------------------------
def test_decision_on_a_migrated_group_applies_to_the_supergroup():
    access.on_bot_added(ChatInfo(-555, "group", "Vecchio"), ALICE)
    access.migrate_chat(-555, -100555)
    result = access.decide_chat(-555, "allow", actor="gui")  # the old button
    assert result["chat"]["chat_id"] == -100555
    assert access.get_chat(-100555)["status"] == "allowed"
    assert [c["chat_id"] for c in access.list_chats()["items"]] == [-100555]
    assert access.pending()["chats"] == [] and access.counts()["pending"] == 0


def test_refusing_or_blocking_cancels_the_queued_links():
    access.decide_chat(GROUP.chat_id, "allow", actor="gui")
    queued = db.create_request(GROUP.chat_id, "https://youtu.be/a", user_id=BOB.user_id)
    deferred = db.create_request(
        GROUP.chat_id, "https://youtu.be/b", not_before="2999-01-01T00:00:00+00:00"
    )
    private = db.create_request(BOB.user_id, "https://youtu.be/c", user_id=BOB.user_id)
    other = db.create_request(-1003, "https://youtu.be/d", user_id=ALICE.user_id)
    result = access.decide_chat(GROUP.chat_id, "block", actor="gui")
    assert sorted(result["cancelled"]) == sorted([queued, deferred])
    result = access.decide_user(BOB.user_id, "block", actor="gui")
    assert result["cancelled"] == [private]
    assert db.get_request(other)["status"] == "queued"
    assert access.decide_user(ALICE.user_id, "allow", actor="gui")["cancelled"] == []


def test_admins_only_notices_share_the_hourly_cap(monkeypatch):
    monkeypatch.setattr(access, "NOTIFY_LIMIT_PER_HOUR", 2)
    access.set_policies(groups="admins", actor="gui")
    for n in range(4):
        access.on_bot_added(ChatInfo(-2000 - n, "group", f"G{n}"), ALICE)
    assert [k for k, _ in outbox()].count("notify_info") == 2


def test_posting_as_a_blocked_channel_is_ignored_in_allowed_groups():
    access.decide_chat(GROUP.chat_id, "allow", actor="gui")
    access.decide_chat(-1007, "block", actor="gui")
    assert (
        access.check_chat(GROUP, None, sender_chat_id=-1007) is GroupVerdict.IGNORE_USER
    )
    assert access.check_chat(GROUP, None, sender_chat_id=-1008) is GroupVerdict.ALLOW
    # The group itself posting (anonymous admin) is the group.
    assert (
        access.check_chat(GROUP, None, sender_chat_id=GROUP.chat_id)
        is GroupVerdict.ALLOW
    )


def test_open_policy_serves_waiting_groups_and_admins_policy_leaves_unknown_ones():
    access.on_bot_added(GROUP, ALICE)
    access.set_policies(groups="open", actor="gui")
    assert access.check_chat(GROUP, BOB) is GroupVerdict.ALLOW
    assert access.get_chat(GROUP.chat_id)["status"] == "allowed"
    access.set_policies(groups="admins", actor="gui")
    assert access.check_chat(CHANNEL) is GroupVerdict.LEAVE
    assert access.get_chat(CHANNEL.chat_id)["status"] == "refused"
    # Only the group's request (made under "approval"): none for the channel.
    assert [k for k, _ in outbox()].count("notify_request") == 1


def test_auto_approval_after_a_request_closes_the_request_quietly():
    access.check_chat(GROUP, ALICE)  # a message came first: request
    access.add_admin(ADMIN.user_id, actor="gui", source="gui", auto_approve_groups=True)
    assert access.on_bot_added(GROUP, ADMIN) is JoinVerdict.WELCOME
    kind, payload = outbox()[-1]
    assert kind == "chat_decision" and payload["quiet"] is True


def test_blocked_adder_does_not_change_a_waiting_group():
    access.on_bot_added(GROUP, ALICE)
    access.decide_user(BOB.user_id, "block", actor="gui")
    assert access.on_bot_added(GROUP, BOB) is JoinVerdict.PENDING_STAY
    assert access.get_chat(GROUP.chat_id)["status"] == "pending"


def test_edited_messages_do_not_create_requests():
    assert access.check_private(ALICE, create=False) is PrivateVerdict.PENDING
    assert access.get_user(ALICE.user_id) is None


def test_names_lose_control_and_format_characters():
    person = Person.of(
        type(
            "U",
            (),
            {
                "id": 5,
                "is_bot": False,
                "username": "x",
                "first_name": "Ad\u202ea\u200b \x07Lov",
                "last_name": None,
            },
        )()
    )
    assert person.first_name == "Ada Lov"


def test_old_notices_are_pruned():
    access.add_notice("user", 1, 900, 5)
    with db.write() as conn:
        conn.execute(
            "UPDATE access_notices SET created_at = '2020-01-01T00:00:00+00:00'"
        )
    access.prune_outbox()
    assert access.take_notices("user", 1) == []
