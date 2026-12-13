"""Admin GUI JSON API of the bot's access control (/api/access/*)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from src import access, config, db, gui
from src.access import ChatInfo, Person
from src.gui_auth import AuthSettings

TOKEN = "admin-token-0123456789abcdef"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "requests.db"
    monkeypatch.setenv("REQUESTS_DB", str(path))
    monkeypatch.setattr(config, "ACCESS_PRIVATE_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_GROUP_POLICY", "approval")
    monkeypatch.setattr(config, "ACCESS_PENDING_GROUPS", "stay")
    db.init_db()
    return path


@pytest.fixture
def client():
    app = gui.create_app(AuthSettings(secret_key="k" * 40, admin_token=TOKEN))
    return TestClient(app, headers=BEARER)


def outbox_kinds():
    with db.connect() as conn:
        return [
            row[0] for row in conn.execute("SELECT kind FROM access_outbox ORDER BY id")
        ]


def test_every_access_route_needs_an_admin():
    app = gui.create_app(AuthSettings(secret_key="k" * 40, admin_token=TOKEN))
    anonymous = TestClient(app)
    for method, path in [
        ("get", "/api/access"),
        ("get", "/api/access/requests"),
        ("get", "/api/access/users"),
        ("get", "/api/access/chats"),
        ("post", "/api/access/users"),
        ("post", "/api/access/pairing"),
        ("post", "/api/access/policies"),
        ("post", "/api/access/admins"),
    ]:
        kwargs = {"json": {}} if method == "post" else {}
        response = getattr(anonymous, method)(path, **kwargs)
        assert response.status_code in (401, 403), path
    assert access.counts() == {"users": {}, "chats": {}, "admins": 0, "pending": 0}
    assert not access.pairing_status()["active"]


def test_overview(client):
    access.check_private(Person(1, "a"))
    access.add_admin(9, actor="test", source="gui")
    body = client.get("/api/access").json()
    assert body["policies"]["private"] == "approval"
    assert body["policies"]["sources"]["groups"] == "config"
    assert body["counts"]["pending"] == 1 and body["counts"]["admins"] == 1
    assert body["pairing"] == {"active": False, "expires_at": None}
    assert body["limits"]["pairing_ttl_seconds"] == access.PAIRING_TTL_SECONDS


def test_requests_and_decisions(client):
    access.check_private(Person(101, "alice", "Alice"))
    access.on_bot_added(ChatInfo(-1001, "supergroup", "Amici"), Person(101, "alice"))
    waiting = client.get("/api/access/requests").json()
    assert [u["user_id"] for u in waiting["users"]] == [101]
    assert [c["chat_id"] for c in waiting["chats"]] == [-1001]
    assert waiting["chats"][0]["added_by_label"] == "Alice @alice (ID 101)"

    response = client.post("/api/access/users/101/decision", json={"decision": "allow"})
    assert response.status_code == 200
    body = response.json()
    assert body["changed"] and body["previous"] == "pending"
    assert (
        body["user"]["status"] == "allowed"
        and body["user"]["decided_by"] == "gui:bearer"
    )

    response = client.post(
        "/api/access/chats/-1001/decision", json={"decision": "block"}
    )
    assert response.json()["chat"]["status"] == "blocked"
    assert outbox_kinds()[-2:] == ["user_decision", "chat_decision"]
    assert client.get("/api/access/requests").json() == {"users": [], "chats": []}


def test_add_users_and_chats_by_id(client):
    response = client.post("/api/access/users", json={"user_id": 555})
    assert response.json()["user"]["status"] == "allowed"
    response = client.post(
        "/api/access/chats", json={"chat_id": -100777, "decision": "allow"}
    )
    assert response.json()["chat"]["status"] == "allowed"
    assert response.json()["chat"]["is_member"] is False


@pytest.mark.parametrize(
    "path, body",
    [
        ("/api/access/users", {"user_id": -5}),
        ("/api/access/users", {"user_id": 2**53}),
        ("/api/access/users", {"user_id": 5, "extra": 1}),
        ("/api/access/chats", {"chat_id": 5}),
        ("/api/access/admins", {"user_id": 0}),
    ],
)
def test_invalid_ids_are_rejected(client, path, body):
    assert client.post(path, json=body).status_code == 422


def test_unknown_decision_is_a_400_with_the_reason(client):
    response = client.post(
        "/api/access/users", json={"user_id": 5, "decision": "maybe"}
    )
    assert response.status_code == 400
    assert "Decisione non valida" in response.json()["detail"]


def test_decision_on_unknown_records_is_a_404(client):
    assert (
        client.post(
            "/api/access/users/5/decision", json={"decision": "allow"}
        ).status_code
        == 404
    )
    assert (
        client.post(
            "/api/access/chats/-5/decision", json={"decision": "allow"}
        ).status_code
        == 404
    )


def test_admins(client):
    response = client.post(
        "/api/access/admins", json={"user_id": 900, "auto_approve_groups": True}
    )
    user = response.json()["user"]
    assert (
        user["is_admin"]
        and user["auto_approve_groups"]
        and user["admin_source"] == "gui"
    )
    response = client.post(
        "/api/access/admins/900", json={"auto_approve_groups": False}
    )
    assert response.json()["user"]["auto_approve_groups"] is False
    listed = client.get("/api/access/users", params={"admins": "true"}).json()
    assert [u["user_id"] for u in listed["items"]] == [900]
    response = client.post("/api/access/admins/900/remove")
    assert response.json()["user"]["is_admin"] is False
    response = client.post("/api/access/admins/900/remove")
    assert response.status_code == 400


def test_config_admins_cannot_be_removed(client):
    access.sync_config_admins([42])
    response = client.post("/api/access/admins/42/remove")
    assert response.status_code == 400
    assert "BOT_ADMIN_IDS" in response.json()["detail"]


def test_admins_cannot_be_blocked_from_the_console(client):
    client.post("/api/access/admins", json={"user_id": 900})
    response = client.post("/api/access/users/900/decision", json={"decision": "block"})
    assert response.status_code == 400


def test_policies(client):
    response = client.post(
        "/api/access/policies", json={"groups": "admins", "pending_groups": "leave"}
    )
    policies = response.json()["policies"]
    assert policies["groups"] == "admins" and policies["pending_groups"] == "leave"
    assert policies["updated"]["groups"]["by"] == "gui:bearer"
    response = client.post("/api/access/policies", json={"groups": "default"})
    assert response.json()["policies"]["groups"] == "approval"
    response = client.post("/api/access/policies", json={"private": "everyone"})
    assert response.status_code == 400


def test_pairing_code_is_shown_once(client):
    response = client.post("/api/access/pairing")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    code = body["code"]
    assert len(code) == 11 and body["ttl_seconds"] == access.PAIRING_TTL_SECONDS
    overview = client.get("/api/access").json()
    assert overview["pairing"]["active"] is True
    assert code not in json.dumps(overview)
    assert access.claim_pairing(Person(77), code)
    assert client.post("/api/access/pairing/cancel").json()["cancelled"] is False


def test_lists_filter_and_page(client):
    for user_id in range(1, 6):
        access.check_private(Person(user_id, f"user{user_id}"))
    access.decide_user(3, "allow", actor="gui")
    body = client.get(
        "/api/access/users", params={"status": "pending", "limit": 2}
    ).json()
    assert body["total"] == 4 and len(body["items"]) == 2
    body = client.get("/api/access/users", params={"q": "user3"}).json()
    assert [u["user_id"] for u in body["items"]] == [3]
    assert (
        client.get("/api/access/users", params={"status": "weird"}).status_code == 400
    )
    assert client.get("/api/access/chats", params={"limit": 0}).status_code == 422


def test_cross_site_writes_are_refused():
    """Cookie sessions must be same-origin for unsafe requests (CSRF)."""
    app = gui.create_app(AuthSettings(secret_key="k" * 40, admin_token=TOKEN))
    browser = TestClient(app)
    login = browser.post(
        "/login", data={"token": TOKEN}, headers={"Origin": "http://testserver"}
    )
    assert login.status_code in (200, 303)
    response = browser.post(
        "/api/access/users",
        json={"user_id": 5},
        headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
    )
    assert response.status_code == 403
    assert access.get_user(5) is None
