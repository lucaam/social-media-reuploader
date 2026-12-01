"""Admin GUI hardening: idle sessions, request body cap, request throttling
and the uvicorn flags of every deployment file (src.gui_auth + deploy files).
"""

import asyncio
import json
import re
import sqlite3
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from starlette.responses import RedirectResponse
from starlette.websockets import WebSocketDisconnect

from src import db, gui, gui_auth
from src.gui_auth import AuthSettings

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "admin-token-0123456789abcdef"
SAME = {"Origin": "http://testserver"}
BEARER = {"Authorization": f"Bearer {TOKEN}"}
CAP = gui_auth.MAX_REQUEST_BODY
TOO_LARGE = {"detail": "Richiesta troppo grande"}


@pytest.fixture(autouse=True)
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "requests.db"
    monkeypatch.setenv("REQUESTS_DB", str(path))
    db.init_db()
    return path


def settings(**overrides):
    values = {"secret_key": "k" * 40, "admin_token": TOKEN}
    values.update(overrides)
    return AuthSettings(**values)


def logged_in(app=None):
    client = TestClient(app or gui.create_app(settings()))
    assert client.post("/login", json={"token": TOKEN}, headers=SAME).status_code == 200
    return client


def set_session_times(**columns):
    assignments = ", ".join(f"{name} = ?" for name in columns)
    with db.write() as conn:
        conn.execute(f"UPDATE gui_sessions SET {assignments}", tuple(columns.values()))


def ago(seconds):
    return db.iso_from_ts(time.time() - seconds)


def session_rows():
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT id, revoked_at, revoked_by, last_seen_at FROM gui_sessions"
        ).fetchall()
    return [dict(row) for row in rows]


def events(kind):
    return [event for event in db.list_events_after(0) if event["type"] == kind]


class OAuthProvider:
    def __init__(self, email):
        self.email = email

    async def authorize_redirect(self, request, redirect_uri):
        return RedirectResponse("/auth")

    async def authorize_access_token(self, request):
        userinfo = {"sub": "u", "email": self.email, "email_verified": True}
        return {"access_token": "t", "userinfo": userinfo}


# ---------------------------------------------------------------------------
# Idle timeout
# ---------------------------------------------------------------------------
def test_an_idle_session_is_revoked_and_the_caller_is_anonymous():
    client = logged_in()
    assert client.get("/api/requests").status_code == 200
    (row,) = session_rows()
    session_id = row["id"]
    before = db.latest_event_id()
    set_session_times(last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 5))

    me = client.get("/api/me").json()
    assert me["authenticated"] is False
    assert me["session"] is None
    (row,) = session_rows()
    assert row["revoked_by"] == "gui:idle" == gui_auth.IDLE_ACTOR
    assert row["revoked_at"] is not None
    revoked = db.list_events_after(before)
    assert [e["type"] for e in revoked] == ["gui_sessions_revoked"]
    assert revoked[0]["session_ids"] == [session_id]
    assert revoked[0]["actor"] == "gui:idle"
    # anonymous from now on, without revoking (or logging) it again
    assert client.get("/api/requests").status_code == 401
    assert client.post("/api/queue/cancel", json={}, headers=SAME).status_code == 401
    assert db.latest_event_id() == revoked[0]["id"]
    assert db.list_gui_sessions() == []


def test_the_idle_time_counts_from_creation_when_never_seen():
    client = logged_in()
    set_session_times(
        created_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 1), last_seen_at=None
    )
    assert client.get("/api/me").json()["authenticated"] is False
    (row,) = session_rows()
    assert row["revoked_by"] == "gui:idle"


def test_a_session_used_in_time_stays_and_is_touched():
    client = logged_in()
    set_session_times(last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT - 60))
    me = client.get("/api/me").json()
    assert me["is_admin"] is True
    (row,) = session_rows()
    assert row["revoked_at"] is None
    assert db.ts_from_iso(row["last_seen_at"]) == pytest.approx(time.time(), abs=60)
    assert me["session"]["last_seen_at"] == row["last_seen_at"]


def test_background_refreshes_are_not_activity():
    # the console marks its own timer / live-event / resync reloads: a tab
    # left open must not keep the session alive by itself
    client = logged_in()
    seen = ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT - 120)
    set_session_times(last_seen_at=seen)
    background = {gui_auth.BACKGROUND_HEADER: "1"}
    for path in ("/api/dashboard", "/api/requests", "/api/me", "/api/worker"):
        response = client.get(path, headers=background)
        assert response.status_code == 200, path
    assert session_rows()[0]["last_seen_at"] == seen
    assert client.get("/api/me", headers=background).json()["session"][
        "last_seen_at"
    ] == (seen)
    # still checked: once idle for too long, a background request ends it
    set_session_times(last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 1))
    assert client.get("/api/requests", headers=background).status_code == 401
    assert session_rows()[0]["revoked_by"] == "gui:idle"
    # any other value, or none, is a user request
    client = logged_in()
    set_session_times(last_seen_at=seen)
    assert client.get("/api/me", headers={gui_auth.BACKGROUND_HEADER: "0"}).is_success
    assert session_rows()[-1]["last_seen_at"] != seen


def test_the_idle_timeout_can_be_disabled():
    app = gui.create_app(settings(session_idle_timeout=0.0))
    client = logged_in(app)
    set_session_times(created_at=ago(11 * 3600), last_seen_at=ago(11 * 3600))
    me = client.get("/api/me").json()
    assert me["is_admin"] is True
    assert me["session"]["idle_timeout_seconds"] == 0
    assert me["session"]["idle_expires_at"] is None
    assert session_rows()[0]["revoked_at"] is None


def test_a_short_idle_timeout_from_the_environment(monkeypatch):
    loaded = AuthSettings.from_env(
        {
            "SECRET_KEY": "x" * 40,
            "ADMIN_TOKEN": TOKEN,
            "SESSION_IDLE_TIMEOUT_SECONDS": "300",
        }
    )
    client = logged_in(gui.create_app(loaded))
    set_session_times(last_seen_at=ago(299))
    assert client.get("/api/me").json()["session"]["idle_timeout_seconds"] == 300
    set_session_times(last_seen_at=ago(301))
    assert client.get("/api/me").json()["authenticated"] is False


def test_idle_oauth_sessions_end_too():
    db.add_user(email="boss@example.com", role="admin")
    app = gui.create_app(
        settings(admin_token=None),
        oauth_registry=SimpleNamespace(provider=OAuthProvider("boss@example.com")),
    )
    client = TestClient(app)
    client.get("/login")
    assert client.get("/api/me").json()["auth"] == "oauth"
    set_session_times(last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 1))
    assert client.get("/api/users").status_code == 401
    (row,) = session_rows()
    assert row["revoked_by"] == "gui:idle"


def test_logout_of_an_idle_session_is_harmless():
    client = logged_in()
    set_session_times(last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 1))
    response = client.post("/logout", json={}, headers=SAME)
    assert response.json() == {"ok": True}
    assert len(events("gui_sessions_revoked")) == 1
    assert events("gui_logout") == []


def test_session_principal_idle_hooks_and_database_errors(caplog):
    config = settings(session_idle_timeout=600.0)
    session: dict = {}
    session_id = gui_auth.start_token_session(session, config)
    record = dict(db.get_gui_session(gui_auth.session_hash(session["sid"])))
    revoked, touched = [], []

    def principal(**kwargs):
        return gui_auth.session_principal(
            session,
            config,
            oauth_enabled=False,
            lookup_session=lambda _hash: record,
            touch_session=touched.append,
            revoke_session=revoked.append,
            **kwargs,
        )

    record["last_seen_at"] = ago(599)
    assert principal().session_id == session_id and revoked == []
    assert touched == [session_id]
    record["last_seen_at"] = ago(120)
    assert principal(record_activity=False).is_admin is True
    assert touched == [session_id]  # not counted as activity
    record["last_seen_at"] = ago(601)
    assert principal() == gui_auth.ANONYMOUS
    assert revoked == [session_id]
    assert touched == [session_id]

    def broken(_session_id):
        raise sqlite3.OperationalError("database is locked")

    anonymous = gui_auth.session_principal(
        session,
        config,
        oauth_enabled=False,
        lookup_session=lambda _hash: record,
        revoke_session=broken,
    )
    assert anonymous == gui_auth.ANONYMOUS
    assert "Could not revoke idle GUI session" in caplog.text
    # garbage timestamps never keep a session alive
    record.update(last_seen_at="garbage", created_at=None)
    assert principal() == gui_auth.ANONYMOUS
    assert gui_auth.idle_deadline(record, 0) is None


def recv(ws, timeout=5.0):
    import anyio

    async def _next():
        with anyio.fail_after(timeout):
            return await ws._send_rx.receive()

    message = ws.portal.call(_next)
    ws._raise_on_close(message)
    return json.loads(message["text"])


def test_websocket_rechecks_are_not_activity_and_close_idle_sessions():
    app = gui.create_app(settings(), poll_interval=0.05, ws_recheck_seconds=0.05)
    with TestClient(app) as client:
        assert client.post("/login", json={"token": TOKEN}, headers=SAME).is_success
        seen = ago(120)
        set_session_times(last_seen_at=seen)
        with client.websocket_connect("/ws/updates", headers=SAME) as ws:
            assert recv(ws)["kind"] == "hello"
            time.sleep(0.3)  # several re-checks
            assert session_rows()[0]["last_seen_at"] == seen
            set_session_times(
                last_seen_at=ago(gui_auth.DEFAULT_SESSION_IDLE_TIMEOUT + 1)
            )
            with pytest.raises(WebSocketDisconnect) as closed:
                while True:
                    recv(ws)
            assert closed.value.code == 1008
    (row,) = session_rows()
    assert row["revoked_by"] == "gui:idle"


# ---------------------------------------------------------------------------
# Request body cap
# ---------------------------------------------------------------------------
def test_a_declared_body_over_the_cap_is_refused_before_routing():
    db.create_request(1, "https://example.com/v/1")
    client = TestClient(gui.create_app(settings()))
    body = b"{" + b" " * CAP + b"}"
    for headers in (BEARER, {**BEARER, "Origin": "https://evil.example.com"}):
        response = client.post(
            "/api/queue/cancel",
            content=body,
            headers={**headers, "Content-Type": "application/json"},
        )
        assert response.status_code == 413
        assert response.json() == TOO_LARGE
        assert (
            response.headers["content-security-policy"] == gui.CONTENT_SECURITY_POLICY
        )
    assert db.count_requests(status="queued") == 1
    cookie = logged_in()
    response = cookie.post(
        "/api/queue/cancel",
        content=body,
        headers={**SAME, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json() == TOO_LARGE
    assert db.count_requests(status="queued") == 1
    # unknown routes and other methods are capped too (before routing)
    assert client.put("/nowhere", content=body, headers=BEARER).status_code == 413
    assert cookie.delete("/api/users/1", headers=SAME).status_code != 413


def test_a_streamed_body_without_content_length_is_capped():
    db.create_request(1, "https://example.com/v/1")

    def chunks(total):
        sent = 0
        while sent < total:
            size = min(4096, total - sent)
            sent += size
            yield b" " * size

    client = TestClient(gui.create_app(settings()))
    headers = {**BEARER, "Content-Type": "application/json"}
    over = client.post("/api/queue/cancel", content=chunks(CAP + 1), headers=headers)
    assert over.status_code == 413
    assert over.json() == TOO_LARGE
    assert db.count_requests(status="queued") == 1
    cookie = logged_in()
    over = cookie.post(
        "/api/queue/cancel",
        content=chunks(CAP + 1),
        headers={**SAME, "Content-Type": "application/json"},
    )
    assert over.status_code == 413
    # at the cap the body reaches the application intact (here: valid JSON)
    payload = b"{}" + b" " * (CAP - 2)
    assert len(payload) == CAP
    ok = client.post("/api/queue/cancel", content=iter([payload]), headers=headers)
    assert ok.status_code == 200, ok.text
    assert db.count_requests(status="queued") == 0


def test_the_login_form_keeps_its_own_smaller_limit():
    client = TestClient(gui.create_app(settings()))
    form = {**SAME, "Content-Type": "application/x-www-form-urlencoded"}
    at_limit = b"token=" + b"a" * (gui.MAX_LOGIN_BODY - 6)
    assert len(at_limit) == gui.MAX_LOGIN_BODY
    assert client.post("/login", content=at_limit, headers=form).status_code == 401
    over = client.post("/login", content=at_limit + b"a", headers=form)
    assert over.status_code == 413
    assert over.json() == TOO_LARGE


def test_csrf_is_checked_before_the_body_cap():
    client = logged_in()
    response = client.post(
        "/api/queue/cancel",
        content=b"x" * (CAP + 1),
        headers={"Origin": "https://evil.example.com"},
    )
    assert response.status_code == 403
    assert response.json() == {
        "detail": "Richiesta rifiutata: origine non consentita (CSRF)"
    }


def run_asgi(middleware, scope, messages):
    """Run ``middleware`` on one HTTP request; (status, response body)."""
    pending = list(messages)
    sent = []

    async def receive():
        if pending:
            return pending.pop(0)
        await asyncio.sleep(3600)

    async def send(message):
        sent.append(message)

    asyncio.run(middleware(scope, receive, send))
    start = next((m for m in sent if m["type"] == "http.response.start"), None)
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return (start["status"] if start else None), body


def http_scope(method="POST", path="/x", headers=(), client=("10.0.0.1", 1234)):
    return {
        "type": "http",
        "method": method,
        "path": path,
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": client,
        "scheme": "http",
        "query_string": b"",
    }


def echo_app():
    received = []

    async def app(scope, receive, send):
        body = b""
        while True:
            message = await receive()
            body += message.get("body", b"")
            if not message.get("more_body"):
                break
        received.append(body)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    return app, received


def test_the_body_is_buffered_up_to_the_cap_and_replayed_in_one_piece():
    app, received = echo_app()
    middleware = gui_auth.CSRFMiddleware(app, settings=settings(), max_body=10)
    bearer = [("Authorization", f"Bearer {TOKEN}")]
    chunks = [
        {"type": "http.request", "body": b"12345", "more_body": True},
        {"type": "http.request", "body": b"", "more_body": True},
        {"type": "http.request", "body": b"67890", "more_body": False},
    ]
    assert run_asgi(middleware, http_scope(headers=bearer), chunks) == (200, b"ok")
    assert received == [b"1234567890"]
    over = [*chunks[:2], {"type": "http.request", "body": b"678901", "more_body": True}]
    status, body = run_asgi(middleware, http_scope(headers=bearer), over)
    assert (status, json.loads(body)) == (413, TOO_LARGE)
    declared = [*bearer, ("Content-Length", "11")]
    status, _ = run_asgi(middleware, http_scope(headers=declared), [])
    assert status == 413
    # a client that goes away while sending gets no answer, the app no call
    gone = [chunks[0], {"type": "http.disconnect"}]
    assert run_asgi(middleware, http_scope(headers=bearer), gone) == (None, b"")
    assert received == [b"1234567890"]
    # the body of a safe method is left to the application
    assert run_asgi(middleware, http_scope("GET"), chunks) == (200, b"ok")
    assert received[-1] == b"1234567890"


# ---------------------------------------------------------------------------
# Throttling
# ---------------------------------------------------------------------------
def throttled(response, window=60):
    assert response.status_code == 429
    retry = int(response.headers["retry-after"])
    assert 1 <= retry <= window
    assert response.json() == {
        "detail": f"Troppe richieste: riprova tra {retry} secondi"
    }
    return retry


def test_the_121st_unsafe_cookie_request_in_a_minute_is_throttled():
    client = logged_in()  # the login is the first unsafe request
    for _ in range(gui_auth.MAX_UNSAFE_REQUESTS - 1):
        response = client.post("/api/requests/cancel", json={}, headers=SAME)
        assert response.status_code == 422
    throttled(client.post("/api/requests/cancel", json={}, headers=SAME))
    # the logout too: every unsafe request without the bearer token counts
    throttled(client.post("/logout", json={}, headers=SAME))
    # reads are not limited; bearer requests (scripts) are never limited
    assert client.get("/api/me").json()["is_admin"] is True
    for _ in range(10):
        bearer = client.post("/api/requests/cancel", json={"ids": [1]}, headers=BEARER)
        assert bearer.status_code == 200
    # each application has its own limiter
    assert logged_in().post("/api/queue/cancel", json={}, headers=SAME).is_success


def test_bearer_requests_are_not_throttled_nor_counted():
    client = TestClient(gui.create_app(settings()))
    for _ in range(gui_auth.MAX_UNSAFE_REQUESTS + 10):
        response = client.post(
            "/api/requests/cancel", json={"ids": [1]}, headers=BEARER
        )
        assert response.status_code == 200
    # the whole budget of the same address is still there for the browser
    assert client.post("/login", json={"token": TOKEN}, headers=SAME).is_success
    for _ in range(gui_auth.MAX_UNSAFE_REQUESTS - 1):
        response = client.post("/api/requests/cancel", json={}, headers=SAME)
        assert response.status_code == 422
    throttled(client.post("/api/requests/cancel", json={}, headers=SAME))


def test_refused_cross_origin_requests_do_not_spend_the_budget():
    client = logged_in()
    evil = {"Origin": "https://evil.example.com"}
    for _ in range(gui_auth.MAX_UNSAFE_REQUESTS + 5):
        assert (
            client.post("/api/queue/cancel", json={}, headers=evil).status_code == 403
        )
    assert client.post("/api/queue/cancel", json={}, headers=SAME).is_success


def test_a_bearer_header_without_token_login_is_no_exemption(monkeypatch):
    monkeypatch.setattr(gui_auth, "MAX_UNSAFE_REQUESTS", 3)
    app = gui.create_app(
        settings(admin_token=None),
        oauth_registry=SimpleNamespace(provider=OAuthProvider("x@example.com")),
    )
    client = TestClient(app)
    headers = {**SAME, "Authorization": "Bearer anything"}
    codes = [
        client.post("/logout", json={}, headers=headers).status_code for _ in range(4)
    ]
    assert codes == [200, 200, 200, 429]


def test_login_and_oauth_callback_pages_are_throttled():
    client = TestClient(gui.create_app(settings()))
    for number in range(gui_auth.MAX_LOGIN_PAGE_REQUESTS):
        path = "/login" if number % 2 else "/auth"
        assert client.get(path).status_code in (200, 400)
    throttled(client.get("/login"))
    throttled(client.get("/auth"))
    throttled(client.get("/login?method=token", headers=BEARER))
    # other pages and the API are not limited by it
    for _ in range(5):
        assert client.get("/health").status_code == 200
        assert client.get("/").status_code == 200
    assert client.post("/login", json={"token": TOKEN}, headers=SAME).is_success


def test_throttling_is_per_client_address(monkeypatch):
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr(gui_auth, "MAX_LOGIN_PAGE_REQUESTS", 2)
    client = TestClient(
        ProxyHeadersMiddleware(gui.create_app(settings()), trusted_hosts="*")
    )

    def page(address):
        return client.get("/login", headers={"X-Forwarded-For": address})

    assert [page("198.51.100.1").status_code for _ in range(3)] == [200, 200, 429]
    assert page("198.51.100.2").status_code == 200


def test_login_pages_have_a_budget_shared_by_all_addresses(monkeypatch, caplog):
    # forwardedAllowIps "*": the client chooses its X-Forwarded-For address,
    # so rotating it must not give unbounded IdP round-trips
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    monkeypatch.setattr(gui_auth, "MAX_LOGIN_PAGE_REQUESTS", 2)
    monkeypatch.setattr(gui_auth, "MAX_TOTAL_LOGIN_PAGE_REQUESTS", 5)
    client = TestClient(
        ProxyHeadersMiddleware(gui.create_app(settings()), trusted_hosts="*")
    )

    def page(address, path="/login"):
        return client.get(path, headers={"X-Forwarded-For": address})

    codes = [page(f"198.51.100.{n}").status_code for n in range(5)]
    assert codes == [200] * 5
    with caplog.at_level("WARNING", logger="src.gui_auth"):
        throttled(page("198.51.100.99"))
        throttled(page("198.51.100.98", "/auth"))
    assert "from all client addresses" in caplog.text
    # the other routes are not affected
    assert page("198.51.100.99", "/health").status_code == 200


def test_request_rate_limiter_shared_budget():
    now = [1000.0]
    limiter = gui_auth.RequestRateLimiter(
        max_requests=2, window_seconds=10, max_total_requests=3, clock=lambda: now[0]
    )
    assert limiter.hit("a") is None
    now[0] += 2
    assert limiter.hit("b") is None
    assert limiter.hit("c") is None
    assert limiter.shared_budget_spent()
    assert limiter.hit("d") == pytest.approx(8)  # until the first one expires
    assert len(limiter) == 3  # a refused address is not remembered
    assert limiter.hit("a") == pytest.approx(8)
    now[0] += 8
    assert not limiter.shared_budget_spent()
    assert limiter.hit("d") is None
    assert limiter.hit("a") == pytest.approx(2)  # b and c still count
    now[0] += 2
    assert limiter.hit("a") is None
    assert limiter.hit("a") is None
    assert limiter.hit("a") == pytest.approx(10)  # its own limit (2 in 10 s)
    # the default is well above what one client may use
    assert (
        gui_auth.MAX_TOTAL_LOGIN_PAGE_REQUESTS >= 10 * gui_auth.MAX_LOGIN_PAGE_REQUESTS
    )
    unshared = gui_auth.RequestRateLimiter(max_requests=1, clock=lambda: now[0])
    assert [unshared.hit(str(n)) for n in range(50)] == [None] * 50
    assert not unshared.shared_budget_spent()


def test_request_rate_limiter_window():
    now = [1000.0]
    limiter = gui_auth.RequestRateLimiter(
        max_requests=2, window_seconds=10, max_keys=2, clock=lambda: now[0]
    )
    assert limiter.hit("a") is None
    now[0] += 4
    assert limiter.hit("a") is None
    assert limiter.hit("a") == pytest.approx(6)  # until the first one expires
    assert limiter.hit("a") == pytest.approx(6)  # refused requests do not count
    now[0] += 6
    assert limiter.hit("a") is None
    assert limiter.hit("a") == pytest.approx(4)
    for key in ("b", "c", "d"):
        assert limiter.hit(key) is None
    assert len(limiter) == 2  # bounded memory
    assert limiter.hit("a") is None  # forgotten, so allowed again


def test_route_path_ignores_the_root_path():
    assert gui_auth.route_path({"path": "/login", "root_path": ""}) == "/login"
    assert gui_auth.route_path({"path": "/admin/login", "root_path": "/admin"}) == (
        "/login"
    )
    assert gui_auth.route_path({"path": "/adminx/login", "root_path": "/admin"}) == (
        "/adminx/login"
    )
    assert gui_auth.route_path({"path": "/admin", "root_path": "/admin"}) == "/"


# ---------------------------------------------------------------------------
# uvicorn flags of the deployment files
# ---------------------------------------------------------------------------
UVICORN_FLAGS = ("--no-server-header", "--ws-max-size 65536")


@pytest.mark.parametrize(
    "relative",
    ["Dockerfile", "scripts/run-dev.sh", "scripts/smoke_test_image.sh"],
)
def test_every_gui_command_hides_the_server_header_and_caps_ws_frames(relative):
    text = (ROOT / relative).read_text(encoding="utf-8")
    commands = [line for line in text.splitlines() if "uvicorn src.gui:app" in line]
    assert commands, f"no uvicorn command in {relative}"
    for line in commands:
        for flag in UVICORN_FLAGS:
            assert flag in line, f"{relative}: {line.strip()!r} lacks {flag}"


def test_the_helm_chart_runs_uvicorn_with_the_same_flags():
    template = (
        ROOT / "charts/social-media-reuploader/templates/gui-deployment.yaml"
    ).read_text(encoding="utf-8")
    args = re.findall(r"^\s+- (\S+)$", template.split("args:", 2)[2], re.MULTILINE)
    assert args[:2] == ["uvicorn", "src.gui:app"]
    assert "--proxy-headers" in args and "--forwarded-allow-ips" in args
    assert "--no-server-header" in args
    assert args[args.index("--ws-max-size") + 1] == '"65536"'
