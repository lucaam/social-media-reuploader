"""Admin GUI JSON API: the additions of the console redesign (spec §6.1, §6.2)."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import tracemalloc
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import anyio
import pytest
from fastapi.testclient import TestClient
from starlette.responses import RedirectResponse

from src import db, gui, gui_queries
from src.gui_auth import AuthSettings

TOKEN = "admin-token-0123456789abcdef"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SAME = {"Origin": "http://testserver"}


@pytest.fixture(autouse=True)
def db_file(tmp_path, monkeypatch):
    path = tmp_path / "requests.db"
    monkeypatch.setenv("REQUESTS_DB", str(path))
    db.init_db()
    return path


def make_app(**overrides):
    values = {"secret_key": "k" * 40, "admin_token": TOKEN}
    values.update(overrides)
    return gui.create_app(AuthSettings(**values))


@pytest.fixture
def client():
    return TestClient(make_app(), headers=BEARER)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def ago(**delta) -> str:
    return iso(datetime.now(UTC) - timedelta(**delta))


def set_columns(request_id, **columns):
    sets = ", ".join(f"{name} = ?" for name in columns)
    with db.write() as conn:
        conn.execute(
            f"UPDATE requests SET {sets} WHERE id = ?", (*columns.values(), request_id)
        )


def make_done(
    chat_id, url, *, duration=None, media=None, original=None, final=None, **kw
):
    request_id = db.create_request(chat_id, url, **kw)
    assert db.claim_request(request_id)
    assert db.mark_done(
        request_id, media_type=media, original_size=original, final_size=final
    )
    if duration is not None:
        set_columns(request_id, processing_duration_seconds=float(duration))
    return request_id


def make_failed(chat_id, url, code="unavailable", **kw):
    request_id = db.create_request(chat_id, url, **kw)
    assert db.claim_request(request_id)
    assert db.mark_failed(request_id, error_code=code, error_message="boom")
    return request_id


def ids(response) -> list[int]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


# ---------------------------------------------------------------------------
# GET /api/requests: sort, filters, has_more
# ---------------------------------------------------------------------------
def test_requests_sort_with_nulls_last_and_id_tiebreak(client):
    a = make_done(1, "https://example.com/a", final=300)
    b = make_done(1, "https://example.com/b", final=100)
    c = db.create_request(1, "https://example.com/c")  # final_size NULL
    d = make_done(1, "https://example.com/d", final=100)
    assert ids(client.get("/api/requests")) == [d, c, b, a]  # default id desc
    page = client.get("/api/requests", params={"sort": "final_size", "order": "asc"})
    assert ids(page) == [b, d, a, c]
    assert page.json()["sort"] == "final_size" and page.json()["order"] == "asc"
    desc = client.get("/api/requests", params={"sort": "final_size", "order": "desc"})
    assert ids(desc) == [a, d, b, c]
    assert ids(client.get("/api/requests", params={"sort": "id", "order": "asc"})) == [
        a,
        b,
        c,
        d,
    ]
    set_columns(a, processing_duration_seconds=5.0)
    set_columns(b, processing_duration_seconds=1.0)
    set_columns(d, processing_duration_seconds=1.0)
    by_duration = client.get(
        "/api/requests", params={"sort": "duration", "order": "asc"}
    )
    assert ids(by_duration) == [b, d, a, c]  # equal durations: id, same direction
    by_duration = client.get("/api/requests", params={"sort": "duration"})
    assert ids(by_duration) == [a, d, b, c]
    for sort in ("created_at", "updated_at", "original_size", "attempts", "not_before"):
        assert client.get("/api/requests", params={"sort": sort}).status_code == 200


@pytest.mark.parametrize(
    ("params", "detail"),
    [
        ({"sort": "url"}, "Ordinamento non valido"),
        ({"sort": "id; DROP TABLE requests"}, "Ordinamento non valido"),
        ({"order": "up"}, None),
        ({"provider": "Bad Provider"}, "Filtro sito non valido"),
        ({"provider": ",".join(f"p{n}" for n in range(13))}, "Filtro sito non valido"),
        ({"media_type": "movie"}, "Filtro tipo non valido"),
        ({"error_code": "x-y"}, "Filtro errore non valido"),
        ({"chat_type": "forum"}, None),
        ({"created_from": "yesterday"}, "Data non valida"),
        ({"created_from": "2026-01-01T10:00:00"}, "Data non valida"),  # no offset
        ({"created_from": "2026-02-30"}, "Data non valida"),
        (
            {"created_from": "2026-03-02", "created_to": "2026-03-01"},
            "Intervallo di date non valido",
        ),
    ],
)
def test_requests_bad_parameters_are_400(client, params, detail):
    response = client.get("/api/requests", params=params)
    assert response.status_code == 400, response.text
    if detail:
        assert response.json() == {"detail": detail}


@pytest.mark.parametrize(
    ("method", "path", "params"),
    [
        ("GET", "/api/requests", {"created_from": "0001-01-01T00:00:00+01:00"}),
        ("GET", "/api/requests", {"created_to": "9999-12-31T23:59:59-01:00"}),
        ("GET", "/api/requests", {"created_from": "9999-12-31T23:59:59-23:59"}),
        ("GET", "/api/requests/export", {"created_to": "0001-01-01T00:00:00+23:59"}),
        ("GET", "/api/events", {"created_from": "0001-01-01T00:30:00+01:00"}),
        ("GET", "/api/events", {"created_from": "9999-12-31T23:59:59-23:59"}),
        (
            "POST",
            "/api/requests/requeue",
            {"status": "failed", "created_from": "0001-01-01T00:00:00+01:00"},
        ),
        (
            "POST",
            "/api/requests/requeue",
            {"status": "failed", "created_to": "9999-12-31T23:59:59-23:59"},
        ),
    ],
)
def test_dates_outside_the_datetime_range_are_400(client, method, path, params):
    # valid ISO values whose UTC conversion overflows (year 0 or 10000)
    if method == "GET":
        response = client.get(path, params=params)
    else:
        response = client.post(path, json=params)
    assert response.status_code == 400, response.text
    assert response.json() == {"detail": "Data non valida"}


def test_requests_out_of_range_parameters_are_422(client):
    for params in (
        {"created_from": "x" * 41},
        {"user_id": 2**63},
        {"provider": "a" * 801},
    ):
        assert client.get("/api/requests", params=params).status_code == 422


def test_requests_every_filter(client):
    now = datetime.now(UTC)
    insta = make_done(
        -100,
        "https://instagram.com/1",
        provider="instagram",
        media="photo",
        chat_type="group",
        user_id=7,
    )
    tiktok = make_failed(
        5,
        "https://tiktok.com/2",
        code="too_large",
        provider="tiktok",
        chat_type="private",
        user_id=8,
    )
    none_provider = db.create_request(5, "https://example.com/3", chat_type="private")
    album = make_done(
        6,
        "https://instagram.com/4",
        provider="instagram",
        media="album",
        chat_type="channel",
    )
    set_columns(insta, created_at=iso(now - timedelta(days=3)))
    set_columns(tiktok, created_at=iso(now - timedelta(days=1)))

    def got(**params):
        return sorted(ids(client.get("/api/requests", params=params)))

    assert got(provider="instagram") == sorted([insta, album])
    assert got(provider="instagram,tiktok") == sorted([insta, tiktok, album])
    assert got(provider="none") == [none_provider]
    assert got(provider="tiktok,none") == sorted([tiktok, none_provider])
    assert got(media_type="photo") == [insta]
    assert got(media_type="album,photo") == sorted([insta, album])
    assert got(media_type="none") == sorted([tiktok, none_provider])
    assert got(error_code="too_large") == [tiktok]
    assert got(chat_type="group,channel") == sorted([insta, album])
    assert got(user_id=7) == [insta]
    assert got(status="done,failed", provider="instagram") == sorted([insta, album])
    day_before = (now - timedelta(days=2)).date().isoformat()
    assert got(created_from=day_before) == sorted([tiktok, none_provider, album])
    assert got(created_to=iso(now - timedelta(days=2))) == [insta]
    assert got(
        created_from=iso(now - timedelta(days=4)),
        created_to=iso(now - timedelta(hours=12)),
    ) == sorted([insta, tiktok])
    # a 'Z' suffix and other offsets are canonicalised
    z = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert got(created_from=z) == sorted([tiktok, none_provider, album])
    plus = (
        (now - timedelta(days=2))
        .astimezone(datetime.now().astimezone().tzinfo)
        .isoformat()
    )
    assert got(created_from=plus) == sorted([tiktok, none_provider, album])


def test_requests_has_more(client):
    for n in range(5):
        db.create_request(1, f"https://example.com/{n}")
    first = client.get("/api/requests", params={"limit": 2}).json()
    assert first["has_more"] is True and first["total"] == 5
    last = client.get("/api/requests", params={"limit": 2, "offset": 4}).json()
    assert last["has_more"] is False and len(last["items"]) == 1
    exact = client.get("/api/requests", params={"limit": 5}).json()
    assert exact["has_more"] is False
    # the response keeps every old field
    assert {"total", "offset", "limit", "items"} <= set(first)


def test_requeue_by_filter_uses_the_new_filters(client):
    keep = make_failed(1, "https://tiktok.com/a", provider="tiktok")
    match = make_failed(1, "https://youtube.com/b", provider="youtube", code="timeout")
    body = {"status": "failed", "provider": "youtube", "error_code": "timeout"}
    result = client.post("/api/requests/requeue", json=body).json()
    assert result["requeued"] == [match]
    assert db.get_request(keep)["status"] == "failed"
    bad = client.post(
        "/api/requests/requeue", json={"status": "failed", "provider": "x y"}
    )
    assert bad.status_code == 400
    assert (
        client.post(
            "/api/requests/requeue", json={"status": "failed", "unknown": 1}
        ).status_code
        == 422
    )
    dated = client.post(
        "/api/requests/requeue",
        json={
            "status": "failed",
            "created_from": "2000-01-01",
            "created_to": "2000-01-02",
        },
    ).json()
    assert dated["requested"] == 0


# ---------------------------------------------------------------------------
# GET /api/requests/facets
# ---------------------------------------------------------------------------
def test_facets(client):
    make_done(1, "https://a/1", provider="instagram", media="video", chat_type="group")
    make_done(1, "https://a/2", provider="instagram", media="video", chat_type="group")
    make_failed(
        2, "https://a/3", code="too_large", provider="tiktok", chat_type="private"
    )
    db.create_request(3, "https://a/4")
    facets = client.get("/api/requests/facets").json()
    assert facets["generated_at"]
    assert facets["statuses"] == [
        {"value": "done", "count": 2},
        {"value": "failed", "count": 1},
        {"value": "queued", "count": 1},
    ]
    assert facets["providers"] == [
        {"value": "instagram", "name": "Instagram", "count": 2},
        {"value": "tiktok", "name": "TikTok", "count": 1},
        {"value": None, "name": None, "count": 1},
    ]
    assert facets["media_types"] == [
        {"value": "video", "count": 2},
        {"value": None, "count": 2},
    ]
    assert facets["error_codes"] == [{"value": "too_large", "count": 1}]
    assert facets["chat_types"] == [
        {"value": "group", "count": 2},
        {"value": "private", "count": 1},
    ]


def test_facets_and_export_are_not_request_ids(client):
    # registered before /api/requests/{request_id}
    assert client.get("/api/requests/facets").status_code == 200
    assert client.get("/api/requests/export").status_code == 200


# ---------------------------------------------------------------------------
# GET /api/requests/export
# ---------------------------------------------------------------------------
def read_csv(response):
    assert response.content.startswith("﻿".encode())
    text = response.content.decode("utf-8-sig")
    assert "\r\n" in text
    return list(csv.reader(io.StringIO(text)))


def test_export_csv(client):
    neutral = make_done(
        -1001, "=cmd|' /C calc'!A0", provider="instagram", description="+1 SUM(A1)"
    )
    db.create_request(5, "-1+1", description="@x")
    db.create_request(5, "\tTAB", description="ok")
    response = client.get("/api/requests/export")
    assert response.status_code == 200
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    disposition = response.headers["content-disposition"]
    assert disposition.startswith('attachment; filename="richieste-')
    assert disposition.endswith('.csv"')
    assert response.headers["x-export-rows"] == "3"
    assert response.headers["x-export-truncated"] == "false"
    assert response.headers["cache-control"] == "no-store"
    rows = read_csv(response)
    assert rows[0] == list(gui_queries.EXPORT_COLUMNS)
    by_id = {row[0]: dict(zip(rows[0], row, strict=True)) for row in rows[1:]}
    first = by_id[str(neutral)]
    assert first["url"] == "'=cmd|' /C calc'!A0"
    assert first["chat_id"] == "-1001"  # a number: never prefixed
    assert first["status"] == "done"
    assert first["compressed"] == ""
    urls = sorted(row["url"] for row in by_id.values())
    assert "'-1+1" in urls and "'\tTAB" in urls
    assert "description" not in rows[0]
    with_text = read_csv(
        client.get("/api/requests/export", params={"include_text": "1"})
    )
    assert with_text[0][-2:] == ["error_message", "description"]
    texts = {row[-1] for row in with_text[1:]}
    assert {"'+1 SUM(A1)", "'@x", "ok"} == texts
    event = [e for e in db.list_events_after(0) if e["type"] == "gui_export"]
    assert len(event) == 2
    assert event[0]["actor"] == "gui:bearer"
    assert event[0]["rows"] == 3 and event[0]["format"] == "csv"
    assert event[0]["truncated"] is False and event[0]["include_text"] is False
    assert event[1]["include_text"] is True


def test_export_booleans_and_filters(client):
    request_id = make_done(
        1, "https://example.com/x", original=10, final=5, provider="youtube"
    )
    db.set_request_fields(request_id, compressed=True)
    db.create_request(1, "https://example.com/y", provider="tiktok")
    rows = read_csv(client.get("/api/requests/export", params={"provider": "youtube"}))
    assert len(rows) == 2
    row = dict(zip(rows[0], rows[1], strict=True))
    assert row["compressed"] == "true"
    assert row["original_size"] == "10"
    assert (
        client.get("/api/requests/export", params={"format": "xml"}).status_code == 400
    )
    assert (
        client.get("/api/requests/export", params={"provider": "x y"}).status_code
        == 400
    )
    assert (
        client.get("/api/requests/export", params={"sort": "nope"}).status_code == 400
    )


def test_export_truncation(client, monkeypatch):
    monkeypatch.setattr(gui, "EXPORT_MAX_ROWS", 2)
    for n in range(3):
        db.create_request(1, f"https://example.com/{n}")
    response = client.get("/api/requests/export")
    assert response.headers["x-export-rows"] == "2"
    assert response.headers["x-export-truncated"] == "true"
    assert len(read_csv(response)) == 3
    event = [e for e in db.list_events_after(0) if e["type"] == "gui_export"][-1]
    assert event["truncated"] is True and event["rows"] == 2


def _fill_long_texts(rows: int, length: int) -> None:
    text = "x" * length
    now = db.now_iso()
    with db.write() as conn:
        conn.executemany(
            "INSERT INTO requests (chat_id, url, status, created_at, updated_at,"
            " description, error_message) VALUES (?, ?, 'failed', ?, ?, ?, ?)",
            [
                (1, f"https://example.com/{n}", now, now, text, text)
                for n in range(rows)
            ],
        )


def _export_body(response) -> tuple[int, bytes]:
    """(size, first bytes) of an export response, its chunks dropped as they
    come (as the server does when it streams them to the client)."""
    if not hasattr(response, "body_iterator"):
        return len(response.body), bytes(response.body[:64])

    async def consume():
        size, head = 0, b""
        async for chunk in response.body_iterator:
            data = chunk.encode() if isinstance(chunk, str) else chunk
            if len(head) < 64:
                head += bytes(data[: 64 - len(head)])
            size += len(data)
        return size, head

    return anyio.run(consume)


@pytest.mark.parametrize("fmt", ["csv", "json"])
def test_export_memory_stays_close_to_the_data(fmt):
    # 3000 rows whose two text columns are as long as the clip limit allows:
    # the peak must stay close to the body, not 7-8 copies of it (a
    # 10001-row export got the 256Mi GUI pod OOM-killed)
    _fill_long_texts(3000, gui_queries.MAX_RAW)
    principal = SimpleNamespace(actor="gui:test")
    filters = gui.request_filters()
    tracemalloc.start()
    try:
        response = gui.export_requests(
            filters, principal, export_format=fmt, include_text=True
        )
        size, head = _export_body(response)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert 3000 * 2 * gui_queries.MAX_RAW < size < 3000 * 2 * gui_queries.MAX_RAW * 1.2
    if fmt == "csv":
        assert head.startswith(b"\xef\xbb\xbfid,created_at")
    else:
        assert head.startswith(b'{"generated_at"')
    assert peak < 2.5 * size, (peak, size)


def test_export_clips_the_texts_in_sql(client, monkeypatch):
    long = "é" * (gui_queries.MAX_RAW + 50)
    db.create_request(1, "https://example.com/a", description=long)
    item = client.get(
        "/api/requests/export", params={"format": "json", "include_text": "1"}
    ).json()["items"][0]
    assert item["description"] == "é" * (gui_queries.MAX_RAW - 1) + "…"
    rows = read_csv(client.get("/api/requests/export", params={"include_text": "1"}))
    assert rows[1][-1] == item["description"]
    # the database returns the clipped text: the full one never reaches Python
    monkeypatch.setattr(gui_queries, "_clip", lambda value, limit: value)
    (row,) = gui_queries.export_rows(10, include_text=True)
    assert row["description"] == item["description"]


@pytest.mark.parametrize("site", ["cross-site", "same-site", "Cross-Site"])
def test_export_refuses_a_cross_site_navigation(site):
    # a link on another site: the SameSite=Lax cookie is sent on top-level
    # navigations, so without this the export (and its audit event in the
    # admin's name) would run
    db.create_request(1, "https://example.com/a")
    client = TestClient(make_app())
    assert client.post("/login", json={"token": TOKEN}, headers=SAME).is_success
    before = db.latest_event_id()
    headers = {"Sec-Fetch-Site": site, "Sec-Fetch-Mode": "navigate"}
    response = client.get("/api/requests/export", headers=headers)
    assert response.status_code == 403
    assert response.json() == {"detail": "Richiesta da un altro sito non consentita"}
    assert "content-disposition" not in response.headers
    assert db.list_events_after(before) == []
    for own in ("same-origin", "none"):
        ok = client.get("/api/requests/export", headers={"Sec-Fetch-Site": own})
        assert ok.status_code == 200, own
        assert ok.headers["x-export-rows"] == "1"


def test_export_json(client):
    first = db.create_request(
        1, "https://example.com/a", provider="tiktok", description="ciao"
    )
    db.create_request(2, "https://example.com/b", provider="youtube")
    response = client.get(
        "/api/requests/export",
        params={
            "format": "json",
            "provider": "tiktok",
            "include_text": "true",
            "sort": "id",
            "order": "asc",
        },
    )
    assert response.headers["content-type"] == "application/json"
    assert response.headers["content-disposition"].endswith('.json"')
    document = response.json()
    assert document["truncated"] is False and document["count"] == 1
    assert document["filters"] == {"provider": ["tiktok"], "sort": "id", "order": "asc"}
    item = document["items"][0]
    assert list(item) == [*gui_queries.EXPORT_COLUMNS, "error_message", "description"]
    assert item["id"] == first and item["description"] == "ciao"
    assert item["created_at"].endswith("+00:00")
    event = [e for e in db.list_events_after(0) if e["type"] == "gui_export"][-1]
    assert event["filters"] == {"provider": ["tiktok"], "sort": "id", "order": "asc"}


# ---------------------------------------------------------------------------
# POST /api/requests/cancel
# ---------------------------------------------------------------------------
def test_cancel_by_ids(client):
    queued = db.create_request(1, "https://example.com/q")
    deferred = db.create_request(1, "https://example.com/d", not_before=ago(hours=-1))
    processing = db.create_request(2, "https://example.com/p")
    assert db.claim_request(processing)
    other = db.create_request(1, "https://example.com/keep")
    before = db.latest_event_id()
    body = {"ids": [queued, deferred, processing, queued, 999999]}
    result = client.post("/api/requests/cancel", json=body).json()
    assert result == {
        "ok": True,
        "requested": 4,
        "cancelled": [queued, deferred],
        "skipped": [processing, 999999],
    }
    assert db.get_request(queued)["status"] == "cancelled"
    assert db.get_request(processing)["status"] == "processing"
    assert db.get_request(other)["status"] == "queued"
    events = db.list_events_after(before)
    cleared = [e for e in events if e["type"] == "queue_cleared"]
    assert len(cleared) == 1
    assert cleared[0]["selection"] is True
    assert cleared[0]["ids"] == [queued, deferred]
    assert cleared[0]["chat_id"] is None
    assert cleared[0]["actor"] == "gui:bearer"
    statuses = [e for e in events if e["type"] == "request_status"]
    assert {e["request_id"] for e in statuses} == {queued, deferred}
    assert all(e["actor"] == "gui:bearer" for e in statuses)
    history = db.get_request_events(queued)
    assert history[0]["event_type"] == "cancelled"
    assert history[0]["details"] == "cancelled by gui:bearer"


def test_cancel_nothing_writes_no_event(client):
    done = make_done(1, "https://example.com/x")
    before = db.latest_event_id()
    result = client.post("/api/requests/cancel", json={"ids": [done]}).json()
    assert result["cancelled"] == [] and result["skipped"] == [done]
    assert db.list_events_after(before) == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"ids": []},
        {"ids": list(range(1001))},
        {"ids": [2**63]},
        {"ids": [1], "x": 1},
    ],
)
def test_cancel_body_validation(client, body):
    assert client.post("/api/requests/cancel", json=body).status_code == 422


# ---------------------------------------------------------------------------
# GET /api/requests/{id} (related, chat_limit) and /timeline
# ---------------------------------------------------------------------------
def test_request_detail_related_and_chat_limit(client):
    url = "https://example.com/same"
    first = db.create_request(-5, url, normalized_url=url)
    other_chat = db.create_request(-6, url, normalized_url=url)
    second = db.create_request(
        -5, url + "?utm=x", normalized_url=url, status="duplicate"
    )
    unrelated = db.create_request(-5, "https://example.com/other")
    detail = client.get(f"/api/requests/{first}").json()
    assert [item["id"] for item in detail["related"]] == [second]
    assert detail["related"][0]["status"] == "duplicate"
    assert detail["related"][0]["created_at"].endswith("+00:00")
    assert detail["chat_limit"] is None
    assert "events" in detail and "requeueable" in detail  # old fields stay
    db.set_chat_blocked_until(-5, ago(minutes=-10))
    limited = client.get(f"/api/requests/{unrelated}").json()["chat_limit"]
    assert limited["blocked"] is True
    assert 500 < limited["remaining_seconds"] <= 600
    db.set_chat_blocked_until(-5, ago(minutes=10))
    expired = client.get(f"/api/requests/{first}").json()["chat_limit"]
    assert expired["blocked"] is False and expired["remaining_seconds"] is None
    assert other_chat not in [item["id"] for item in detail["related"]]


def test_timeline_merges_history_and_log_with_actors(client):
    request_id = make_failed(7, "https://example.com/t", code="timeout")
    db.set_request_fields(request_id, final_size=10)
    assert db.requeue_requests([request_id], actor="gui:token") == [request_id]
    db.add_request_event(request_id, "note", "hello")
    timeline = client.get(f"/api/requests/{request_id}/timeline").json()
    assert timeline["request_id"] == request_id
    assert timeline["truncated"] is False
    items = timeline["items"]
    keys = [(item["at"], item["source"] == "log", item["id"]) for item in items]
    assert keys == sorted(keys)
    sources = {item["source"] for item in items}
    assert sources == {"history", "log"}
    kinds = [item["kind"] for item in items]
    assert kinds[0] in ("request_created", "processing")
    assert (
        "request_created" in kinds
        and "requeued" in kinds
        and "request_updated" in kinds
    )
    requeued = next(item for item in items if item["kind"] == "requeued")
    assert requeued["actor"] == "gui:token"
    assert requeued["details"] == "requeued from failed by gui:token"
    status = [
        item
        for item in items
        if item["kind"] == "request_status" and item["status"] == "queued"
    ]
    assert (
        status
        and status[0]["actor"] == "gui:token"
        and status[0]["previous"] == "failed"
    )
    updated = next(item for item in items if item["kind"] == "request_updated")
    assert updated["fields"] == ["final_size"]
    failed = next(item for item in items if item["kind"] == "failed")
    assert failed["status"] == "failed" and failed["source"] == "history"
    assert set(items[0]) == {
        "at",
        "source",
        "kind",
        "status",
        "previous",
        "details",
        "duration_seconds",
        "actor",
        "error_code",
        "fields",
        "version",
        "backend",
        "id",
    }
    assert client.get("/api/requests/999999/timeline").status_code == 404
    assert client.get("/api/requests/999999/timeline").json() == {
        "detail": "Richiesta non trovata"
    }


def test_timeline_truncation(client, monkeypatch):
    monkeypatch.setattr(gui_queries, "TIMELINE_MAX_ITEMS", 3)
    request_id = db.create_request(1, "https://example.com/many")
    for n in range(4):
        db.add_request_event(request_id, "note", str(n))
    timeline = client.get(f"/api/requests/{request_id}/timeline").json()
    assert timeline["truncated"] is True


# ---------------------------------------------------------------------------
# GET /api/dashboard
# ---------------------------------------------------------------------------
def test_dashboard_on_an_empty_database(client):
    dash = client.get("/api/dashboard").json()
    assert dash["window"]["hours"] == 24
    assert dash["window"]["bucket_seconds"] == 3600
    assert dash["totals"] == {
        "total": 0,
        "done": 0,
        "failed": 0,
        "refused": 0,
        "rate_limited": 0,
        "duplicate": 0,
        "cancelled": 0,
        "aborted": 0,
        "active": 0,
        "outdated_failed": 0,
        "legacy": 0,
        "other": 0,
    }
    assert dash["previous"] == {
        "total": 0,
        "done": 0,
        "failed": 0,
        "outdated_failed": 0,
        "refused": 0,
    }
    assert dash["comparison"] == "none" and dash["first_request_at"] is None
    assert dash["error_codes_rest"] == {"count": 0, "outdated": 0}
    assert dash["refusal_reasons"] == [] and dash["backends"] == []
    assert dash["success_rate"] is None
    assert dash["durations"] == {
        "count": 0,
        "avg": None,
        "p50": None,
        "p95": None,
        "max": None,
    }
    assert dash["current"] == {
        "queued": 0,
        "deferred": 0,
        "running": 0,
        "limited_chats": 0,
    }
    assert (
        dash["providers"] == []
        and dash["error_codes"] == []
        and dash["top_chats"] == []
    )
    assert len(dash["timeseries"]["points"]) in (24, 25)
    assert dash["duration_histogram"]["counts"] == [0] * 7


def test_dashboard_windows_percentiles_and_media(client):
    now = datetime.now(UTC)
    durations = [1, 2, 3, 4, 5, 6, 7, 8, 9, 100]
    media = [
        "video",
        "audio",
        "photo",
        "album",
        None,
        "video",
        "photo",
        "album",
        "video",
        None,
    ]
    for n, (duration, kind) in enumerate(zip(durations, media, strict=True)):
        request_id = make_done(
            -10 if n % 2 else 10,
            f"https://example.com/{n}",
            duration=duration,
            media=kind,
            original=1000,
            final=400,
            provider="instagram" if n < 6 else "tiktok",
            chat_type="group" if n % 2 else "private",
        )
        set_columns(request_id, created_at=iso(now - timedelta(hours=n + 1)))
    failed = make_failed(
        10, "https://example.com/f", code="too_large", provider="tiktok"
    )
    set_columns(failed, created_at=iso(now - timedelta(hours=2)))
    db.create_request(
        -10, "https://example.com/l", status="rate_limited", error_code="rate_limited"
    )
    db.create_request(
        -10, "https://example.com/d", status="duplicate", error_code="duplicate"
    )
    old = make_done(10, "https://example.com/old", duration=50)  # previous window
    set_columns(old, created_at=iso(now - timedelta(hours=30)))
    ancient = make_failed(10, "https://example.com/ancient")
    set_columns(ancient, created_at=iso(now - timedelta(days=5)))
    queued = db.create_request(10, "https://example.com/q")
    db.create_request(10, "https://example.com/later", not_before=ago(hours=-1))
    db.set_chat_blocked_until(-10, ago(minutes=-5))

    dash = client.get("/api/dashboard", params={"hours": 24, "top": 3}).json()
    totals = dash["totals"]
    assert totals["total"] == 15  # 17 rows: old and ancient are outside the window
    assert totals["done"] == 10 and totals["failed"] == 1
    assert (
        totals["rate_limited"] == 1
        and totals["duplicate"] == 1
        and totals["refused"] == 2
    )
    assert totals["active"] == 2
    assert dash["previous"] == {
        "total": 1,
        "done": 1,
        "failed": 0,
        "outdated_failed": 0,
        "refused": 0,
    }
    assert dash["success_rate"] == pytest.approx(10 / 11)
    assert dash["bytes"] == {"downloaded": 10000, "uploaded": 4000}
    d = dash["durations"]
    assert d["count"] == 10 and d["max"] == 100.0 and d["avg"] == pytest.approx(14.5)
    assert d["p50"] == 5.0 and d["p95"] == 100.0  # nearest rank
    assert dash["current"] == {
        "queued": 1,
        "deferred": 1,
        "running": 0,
        "limited_chats": 1,
    }
    assert len(dash["providers"]) <= 3
    assert dash["providers"][0] == {
        "provider": "instagram",
        "name": "Instagram",
        "total": 6,
        "done": 6,
        "failed": 0,
        "refused": 0,
    }
    media_types = {item["media_type"]: item for item in dash["media_types"]}
    assert media_types["video"]["total"] == 3
    assert len(dash["media_types"]) == 3
    full_media = client.get("/api/dashboard", params={"top": 50}).json()["media_types"]
    assert {item["media_type"] for item in full_media} == {
        "video",
        "audio",
        "photo",
        "album",
        "historical",  # done without a media type: recorded by an older version
    }
    # Delivered requests only (the failed, refused and queued rows have none)
    assert sum(item["total"] for item in full_media) == totals["done"]
    assert all(item["done"] == item["total"] for item in full_media)
    assert {"photo", "album"} <= {item["media_type"] for item in full_media}
    # failures only: the refusals are counted by reason
    assert [item["error_code"] for item in dash["error_codes"]] == ["too_large"]
    assert dash["error_codes"][0]["count"] == 1
    assert dash["error_codes"][0]["outdated"] == 0
    assert {item["reason"]: item["count"] for item in dash["refusal_reasons"]} == {
        "rate_limited": 1,
        "duplicate": 1,
    }
    assert all(item["last_at"].endswith("+00:00") for item in dash["error_codes"])
    assert dash["top_chats"][0]["chat_id"] in (10, -10)
    points = dash["timeseries"]["points"]
    assert sum(point["total"] for point in points) == totals["total"]
    for point in points:
        assert (
            point["other"]
            == point["total"] - point["done"] - point["failed"] - point["refused"]
        )
    assert points[0]["t"] <= dash["window"]["start"] <= points[1]["t"]
    assert sum(dash["duration_histogram"]["counts"]) == 10
    assert queued


def test_dashboard_buckets(client):
    week = client.get("/api/dashboard", params={"hours": 168}).json()
    assert week["window"]["bucket_seconds"] == 86400
    assert week["timeseries"]["bucket_seconds"] == 86400
    assert len(week["timeseries"]["points"]) in (7, 8)
    assert all(
        point["t"].endswith("T00:00:00.000000+00:00")
        for point in week["timeseries"]["points"]
    )
    three = client.get("/api/dashboard", params={"hours": 72}).json()
    assert three["window"]["bucket_seconds"] == 3600
    month = client.get("/api/dashboard", params={"hours": 720}).json()
    assert len(month["timeseries"]["points"]) in (30, 31)
    for params in ({"hours": 0}, {"hours": 721}, {"top": 0}, {"top": 51}):
        assert client.get("/api/dashboard", params=params).status_code == 422


def test_dashboard_function_with_a_fixed_now():
    now = datetime(2026, 12, 1, 10, 30, tzinfo=UTC)
    request_id = make_done(1, "https://example.com/x")
    set_columns(request_id, created_at=iso(datetime(2026, 12, 1, 9, 15, tzinfo=UTC)))
    dash = gui_queries.dashboard(hours=24, top=10, now=now)
    assert dash["window"]["start"] == "2026-11-30T10:30:00.000000+00:00"
    assert dash["window"]["end"] == "2026-12-01T10:30:00.000000+00:00"
    points = dash["timeseries"]["points"]
    assert points[0]["t"] == "2026-11-30T10:00:00.000000+00:00"
    assert points[-1]["t"] == "2026-12-01T10:00:00.000000+00:00"
    assert len(points) == 25
    nine = next(point for point in points if point["t"].startswith("2026-12-01T09"))
    assert nine["total"] == 1 and nine["done"] == 1


# ---------------------------------------------------------------------------
# GET /api/chats and /api/chats/{id}
# ---------------------------------------------------------------------------
def test_chats_list_detail_blocked_and_sort(client):
    now = datetime.now(UTC)
    for n in range(3):
        make_done(
            -1001,
            f"https://example.com/g{n}",
            chat_type="group",
            provider="instagram",
            media="video",
        )
    make_failed(-1001, "https://example.com/gf", code="too_large", chat_type="group")
    refused = db.create_request(
        -1001,
        "https://example.com/gr",
        status="rate_limited",
        error_code="rate_limited",
        chat_type="group",
    )
    old_refused = db.create_request(
        -1001, "https://example.com/go", status="rate_limited", chat_type="group"
    )
    set_columns(old_refused, created_at=iso(now - timedelta(days=2)))
    private = db.create_request(111, "https://example.com/p", chat_type="private")
    set_columns(private, created_at=iso(now + timedelta(seconds=5)))
    db.set_chat_blocked_until(-1001, ago(minutes=-30))
    db.reset_chat_limit(-2002)  # a limit row without requests
    listing = client.get("/api/chats").json()
    assert listing["total"] == 3 and listing["blocked_total"] == 1
    assert listing["offset"] == 0 and listing["limit"] == 50
    assert [item["chat_id"] for item in listing["items"]] == [111, -1001, -2002]
    group = next(item for item in listing["items"] if item["chat_id"] == -1001)
    assert group == {
        "chat_id": -1001,
        "chat_type": "group",
        "total": 6,
        "done": 3,
        "failed": 1,
        "refused": 2,
        "refused_24h": 1,
        "active": 0,
        "first_request_at": group["first_request_at"],
        "last_request_at": group["last_request_at"],
        "blocked": True,
        "blocked_until": group["blocked_until"],
        "remaining_seconds": group["remaining_seconds"],
        "reset_at": None,
    }
    assert 1700 < group["remaining_seconds"] <= 1800
    empty = next(item for item in listing["items"] if item["chat_id"] == -2002)
    assert (
        empty["total"] == 0
        and empty["blocked"] is False
        and empty["remaining_seconds"] is None
    )
    assert empty["reset_at"] and empty["last_request_at"] is None

    def chat_ids(**params):
        response = client.get("/api/chats", params=params)
        assert response.status_code == 200, response.text
        return [item["chat_id"] for item in response.json()["items"]]

    assert chat_ids(blocked="1") == [-1001]
    assert chat_ids(blocked="false") == [111, -2002]
    assert chat_ids(sort="total") == [-1001, 111, -2002]
    assert chat_ids(sort="chat_id", order="asc") == [-2002, -1001, 111]
    assert chat_ids(sort="failed") == [-1001, 111, -2002]
    assert chat_ids(sort="refused_24h")[0] == -1001
    assert chat_ids(q="-100") == [-1001]
    assert chat_ids(q="11") == [111]
    assert (
        client.get("/api/chats", params={"limit": 1, "offset": 1}).json()["items"][0][
            "chat_id"
        ]
        == -1001
    )
    for params, status in (
        ({"q": "abc"}, 400),
        ({"q": "1" * 21}, 422),
        ({"sort": "name"}, 400),
        ({"order": "sideways"}, 400),
        ({"limit": 0}, 422),
    ):
        assert client.get("/api/chats", params=params).status_code == status, params
    assert client.get("/api/chats", params={"q": "abc"}).json() == {
        "detail": "Ricerca chat non valida"
    }

    detail = client.get("/api/chats/-1001").json()
    assert detail["chat"]["chat_id"] == -1001 and detail["chat"]["blocked"] is True
    assert detail["providers"][0] == {
        "provider": "instagram",
        "name": "Instagram",
        "count": 3,
    }
    # failures only; the refusals (with or without a code) are listed apart
    assert detail["error_codes"] == [{"error_code": "too_large", "count": 1}]
    assert detail["refusal_reasons"] == [{"reason": "rate_limited", "count": 2}]
    assert {"media_type": "video", "count": 3} in detail["media_types"]
    assert len(detail["recent"]) == 6 and detail["recent"][0]["id"] == old_refused
    assert {"requeueable", "status", "url"} <= set(detail["recent"][0])
    assert refused in [item["id"] for item in detail["recent"]]
    assert client.get("/api/chats/-2002").json()["chat"]["total"] == 0
    missing = client.get("/api/chats/42")
    assert missing.status_code == 404 and missing.json() == {
        "detail": "Chat non trovata"
    }


@contextlib.contextmanager
def traced_statements():
    """The SQL statements (parameters expanded) run by gui_queries inside."""
    statements: list[str] = []
    real_connect = db.connect

    @contextlib.contextmanager
    def connect():
        with real_connect() as conn:
            conn.set_trace_callback(statements.append)
            try:
                yield conn
            finally:
                conn.set_trace_callback(None)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(db, "connect", connect)
        yield statements


def query_plan(sql: str) -> list[str]:
    with db.connect() as conn:
        return [row["detail"] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]


def test_the_chats_page_aggregates_the_requests_once(client):
    # the page, its total and the blocked total came from three full
    # aggregations of the requests table (seconds on a big database)
    for chat in (1, 2, 3):
        db.create_request(chat, f"https://example.com/{chat}")
    db.set_chat_blocked_until(2, ago(minutes=-30))
    with traced_statements() as statements:
        page = gui_queries.chats_page(limit=1)
    scans = [sql for sql in statements if "FROM requests" in sql]
    assert len(scans) == 1, scans
    assert (page["total"], page["blocked_total"]) == (3, 1)
    assert [item["chat_id"] for item in page["items"]] == [3]
    # the totals stay right on a page past the end and with filters
    past = gui_queries.chats_page(limit=10, offset=10)
    assert (past["items"], past["total"], past["blocked_total"]) == ([], 3, 1)
    blocked = gui_queries.chats_page(blocked=True)
    assert [item["chat_id"] for item in blocked["items"]] == [2]
    assert (blocked["total"], blocked["blocked_total"]) == (1, 1)
    searched = gui_queries.chats_page(q="3", blocked=False)
    assert [item["chat_id"] for item in searched["items"]] == [3]
    assert (searched["total"], searched["blocked_total"]) == (1, 1)


def test_chat_detail_reads_only_its_chat(client):
    for chat in (1, 2):
        db.create_request(chat, f"https://example.com/{chat}")
    with traced_statements() as statements:
        assert gui_queries.chat_detail(1)["chat"]["total"] == 1
    (counters,) = [sql for sql in statements if "WITH agg" in sql]
    plan = query_plan(counters)
    # one index range (chat_id=?), not every chat's rows (chat_id>? or a scan)
    reads = [step for step in plan if " requests" in step]
    assert reads and all("(chat_id=?)" in step for step in reads), plan
    db.reset_chat_limit(5)  # a limit row only
    assert gui_queries.chat_detail(5)["chat"]["total"] == 0
    assert gui_queries.chat_detail(6) is None


def test_dashboard_durations_read_the_window_through_the_created_index(client):
    make_done(1, "https://example.com/a", duration=2)
    with traced_statements() as statements:
        gui_queries.dashboard(hours=24)
        gui_queries.duration_histogram(since_iso=ago(hours=24))
    reads = [sql for sql in statements if "processing_duration_seconds" in sql]
    assert len(reads) >= 4, reads
    for sql in reads:
        plan = " ".join(query_plan(sql))
        assert "idx_requests_created" in plan, (sql, plan)


# ---------------------------------------------------------------------------
# GET /api/events: types, actor, admin_only, cursor
# ---------------------------------------------------------------------------
def test_events_types_actor_admin_only_and_dates(client):
    first = db.create_request(1, "https://example.com/1")
    db.add_event("gui_export", actor="gui:token", rows=1)
    db.add_event("history_cleared", actor=None)
    db.cancel_queued(chat_id=1, actor="gui:oauth:anna@example.com")
    db.add_event("custom_event", actor="worker")
    with db.write() as conn:
        conn.execute(
            "INSERT INTO updates (raw, created_at) VALUES (?, ?)",
            ("legacy text", db.now_iso()),
        )

    def page(**params):
        response = client.get("/api/events", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    def types(**params):
        return [item["type"] for item in page(**params)["items"]]

    assert set(types(type="gui_export,history_cleared")) == {
        "gui_export",
        "history_cleared",
    }
    assert types(type="update_created") == ["update_created"]
    assert set(types(type="update_created,custom_event")) == {
        "update_created",
        "custom_event",
    }
    assert page(type="request_created")["total"] == 1
    assert set(types(actor="gui:oauth:anna@example.com")) == {
        "request_status",
        "queue_cleared",
    }
    assert types(actor="nobody") == []
    admin = set(types(admin_only="1"))
    assert admin == {"gui_export", "history_cleared", "request_status", "queue_cleared"}
    assert page(request_id=first)["total"] == 2
    assert page(created_from="2000-01-01")["total"] == 7
    assert page(created_to="2000-01-01")["total"] == 0
    for params in (
        {"type": "Bad-Type"},
        {"type": ",".join(f"t{n}" for n in range(17)).replace("1", "x")},
        {"created_from": "nope"},
    ):
        assert client.get("/api/events", params=params).status_code == 400, params
    for params in ({"actor": "a" * 121}, {"before_id": 2**63}):
        assert client.get("/api/events", params=params).status_code == 422


def test_events_cursor_paging_covers_every_row_once(client):
    for n in range(7):
        db.add_event("custom_event", n=n)
    seen: list[int] = []
    params: dict[str, object] = {"limit": 3}
    pages = 0
    while True:
        body = client.get("/api/events", params=params).json()
        assert body["total"] == 7  # the cursor does not change the total
        seen.extend(item["id"] for item in body["items"])
        pages += 1
        if not body["has_more"]:
            assert body["next_before_id"] is None
            break
        assert body["next_before_id"] == body["items"][-1]["id"]
        params = {"limit": 3, "before_id": body["next_before_id"]}
    assert pages == 3
    assert seen == sorted(seen, reverse=True) and len(seen) == len(set(seen)) == 7
    newest = seen[0]
    after = client.get("/api/events", params={"after_id": seen[2]}).json()
    assert [item["id"] for item in after["items"]] == [newest, seen[1]]
    # offset paging still works
    assert (
        client.get("/api/events", params={"limit": 2, "offset": 6}).json()["has_more"]
        is False
    )


# ---------------------------------------------------------------------------
# Users, sessions, worker, config, WebSocket hello
# ---------------------------------------------------------------------------
class Provider:
    def __init__(self, claims):
        self.claims = claims

    async def authorize_redirect(self, request, redirect_uri):
        return RedirectResponse("/auth")

    async def authorize_access_token(self, request):
        return {"access_token": "t", "userinfo": self.claims}


def oauth_client(claims, **settings):
    values = {"secret_key": "k" * 40, "admin_token": TOKEN}
    values.update(settings)
    app = gui.create_app(
        AuthSettings(**values),
        oauth_registry=SimpleNamespace(provider=Provider(claims)),
    )
    client = TestClient(app, headers=SAME)
    client.get("/login")
    assert client.get("/auth", follow_redirects=False).status_code == 302
    return client


def test_users_search_and_is_self(client):
    anna = db.add_user(username="anna", email="Anna@Example.com", role="admin")
    db.add_user(username="bruno_1", email="bruno@example.com", role="user")
    db.add_user(username=None, email="carla%@example.org", role="user")
    listing = client.get("/api/users").json()
    assert listing["total"] == 3 and listing["admins"] == 1
    assert all(item["is_self"] is False for item in listing["items"])  # bearer
    assert [
        item["email"]
        for item in client.get("/api/users", params={"q": "EXAMPLE.COM"}).json()[
            "items"
        ]
    ] == [
        "Anna@Example.com",
        "bruno@example.com",
    ]
    found = client.get("/api/users", params={"q": "bruno_"}).json()
    assert found["total"] == 1 and found["admins"] == 1
    assert client.get("/api/users", params={"q": "%"}).json()["total"] == 1  # escaped
    assert client.get("/api/users", params={"q": "x" * 129}).status_code == 422
    oauth = oauth_client(
        {"sub": "a", "email": "anna@example.com", "email_verified": True}
    )
    items = oauth.get("/api/users").json()["items"]
    mine = {item["id"]: item["is_self"] for item in items}
    assert mine[anna] is True and sum(mine.values()) == 1
    # an admin by group whose e-mail is not verified: not "self" for the DB user
    unverified = oauth_client(
        {
            "sub": "a",
            "email": "anna@example.com",
            "email_verified": False,
            "groups": ["admins"],
        },
        admin_groups=frozenset({"admins"}),
    )
    items = unverified.get("/api/users").json()["items"]
    assert not any(item["is_self"] for item in items)


def test_sessions_include_ended_and_paging(client):
    expires = ago(hours=-1)
    active = db.create_gui_session("h1", auth="token", expires_at=expires)
    revoked = db.create_gui_session(
        "h2", auth="oauth", expires_at=expires, email="x@example.com"
    )
    db.revoke_gui_sessions(session_ids=[revoked], actor="gui:token")
    expired = db.create_gui_session("h3", auth="token", expires_at=expires)
    with db.write() as conn:
        conn.execute(
            "UPDATE gui_sessions SET expires_at = ? WHERE id = ?",
            (ago(minutes=1), expired),
        )
    listing = client.get("/api/sessions").json()
    assert [item["id"] for item in listing["items"]] == [active]
    assert listing["total"] == 1
    item = listing["items"][0]
    assert (
        item["ended"] is False
        and item["revoked_at"] is None
        and item["revoked_by"] is None
    )
    assert item["current"] is False and listing["current_session_id"] is None
    every = client.get("/api/sessions", params={"include_ended": "1"}).json()
    assert every["total"] == 3
    by_id = {item["id"]: item for item in every["items"]}
    assert (
        by_id[revoked]["ended"] is True and by_id[revoked]["revoked_by"] == "gui:token"
    )
    assert by_id[expired]["ended"] is True and by_id[expired]["revoked_at"] is None
    page = client.get(
        "/api/sessions", params={"include_ended": "true", "limit": 1, "offset": 1}
    ).json()
    assert [item["id"] for item in page["items"]] == [revoked] and page["total"] == 3
    for params in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        assert client.get("/api/sessions", params=params).status_code == 422


def test_worker_reported_state(client):
    assert client.get("/api/worker").json()["reported_state"] is None
    db.set_worker_status(
        {"pid": 1, "state": "stopping", "max_attempts": 3, "poll_seconds": 1.5}
    )
    worker = client.get("/api/worker").json()
    assert worker["reported_state"] == "stopping"
    assert worker["state"] == "online"  # the old meaning is unchanged
    assert worker["max_attempts"] == 3 and worker["poll_seconds"] == 1.5
    db.set_worker_status({"pid": 1, "state": "stopped"})
    stopped = client.get("/api/worker").json()
    assert stopped["state"] == "stopped" and stopped["reported_state"] == "stopped"
    assert stopped["max_attempts"] is None


def test_config_has_the_asset_version(client):
    cfg = client.get("/api/config").json()
    assert cfg["gui"]["asset_version"] == client.app.state.gui.asset_version
    assert {"db_poll_seconds", "requeue_max_age_seconds", "ws_clients"} <= set(
        cfg["gui"]
    )


def test_websocket_hello_has_the_asset_version():
    app = make_app()
    with TestClient(app) as client:
        client.post("/login", json={"token": TOKEN}, headers=SAME)
        with client.websocket_connect("/ws/updates", headers=SAME) as ws:
            hello = json.loads(ws.receive_text())
    assert hello["kind"] == "hello"
    assert hello["asset_version"] == app.state.gui.asset_version
    assert {"last_event_id", "server_time", "version"} <= set(hello)
