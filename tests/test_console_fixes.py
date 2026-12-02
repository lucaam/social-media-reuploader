"""Admin console, round two: failures vs refusals, local days, requeue checks,
legacy (v0.8.x) data, the bot's own settings, versions and backends,
logging and startup errors.

Each test names the finding it covers (CONSOLE-n, QUEUE-3, OPS-n, INTAKE-7)
or the contract (versions, fallback backends).
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from fastapi.testclient import TestClient

import src
from src import config, db, gui, gui_queries
from src.gui_auth import AuthSettings
from tests.test_db import create_legacy_db

TOKEN = "admin-token-0123456789abcdef"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SAME = {"Origin": "http://testserver"}
ROOT = Path(__file__).resolve().parent.parent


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


def make_done(chat_id, url, **kw):
    request_id = db.create_request(chat_id, url, normalized_url=url, **kw)
    assert db.claim_request(request_id)
    assert db.mark_done(request_id, media_type="video")
    return request_id


def make_failed(chat_id, url, code="unavailable", *, version=None, **kw):
    request_id = db.create_request(chat_id, url, normalized_url=url, **kw)
    assert db.claim_request(request_id, version=version)
    assert db.mark_failed(request_id, error_code=code, error_message="boom")
    return request_id


def refuse(chat_id, url, status="rate_limited", code="rate_limited", **kw):
    return db.create_request(
        chat_id, url, normalized_url=url, status=status, error_code=code, **kw
    )


def esiti_sum(totals) -> int:
    """The parts of "Esiti" (overview-charts.js OUTCOMES)."""
    return sum(
        totals[key]
        for key in (
            "done",
            "failed",
            "outdated_failed",
            "rate_limited",
            "duplicate",
            "cancelled",
            "aborted",
            "active",
            "legacy",
            "other",
        )
    )


# ---------------------------------------------------------------------------
# CONSOLE-2: the error breakdowns count failures, not refusals
# ---------------------------------------------------------------------------
def test_error_codes_count_failures_only_and_add_up_to_failed(client):
    for n, code in enumerate(("unsupported", "too_large", "timeout", "unsupported")):
        make_failed(1, f"https://example.com/f{n}", code)
    for n in range(4):
        refuse(2, f"https://example.com/p{n}", code="pending_cap")
    for n in range(3):
        refuse(2, f"https://example.com/d{n}", status="duplicate", code="duplicate")
    refuse(2, "https://example.com/r")
    aborted = db.create_request(3, "https://example.com/a", status="aborted")
    set_columns(aborted, error_code="interrupted")

    dash = client.get("/api/dashboard").json()
    totals = dash["totals"]
    assert totals["failed"] == 4
    codes = {item["error_code"]: item["count"] for item in dash["error_codes"]}
    assert codes == {"unsupported": 2, "too_large": 1, "timeout": 1}
    assert (
        sum(item["count"] for item in dash["error_codes"])
        + dash["error_codes_rest"]["count"]
        == totals["failed"]
    )
    assert not {"duplicate", "rate_limited", "pending_cap", "interrupted"} & set(codes)
    assert {item["reason"]: item["count"] for item in dash["refusal_reasons"]} == {
        "pending_cap": 4,
        "duplicate": 3,
        "rate_limited": 1,
    }


def test_error_codes_fold_the_codes_after_the_top_ones(client):
    codes = ("a1", "a2", "a3", "a4", "a5")
    for n, code in enumerate(codes):
        for m in range(n + 1):
            make_failed(1, f"https://example.com/{code}/{m}", code)
    dash = client.get("/api/dashboard", params={"top": 2}).json()
    assert [item["error_code"] for item in dash["error_codes"]] == ["a5", "a4"]
    assert dash["error_codes_rest"] == {"count": 3 + 2 + 1, "outdated": 0}
    total = sum(item["count"] for item in dash["error_codes"])
    assert total + dash["error_codes_rest"]["count"] == dash["totals"]["failed"]


def test_chat_detail_lists_failures_and_refusal_reasons_apart(client):
    make_failed(-5, "https://example.com/x", "no_media", chat_type="group")
    refuse(-5, "https://example.com/y", status="duplicate", code="duplicate")
    refuse(-5, "https://example.com/z", code="pending_cap")
    detail = client.get("/api/chats/-5").json()
    assert detail["error_codes"] == [{"error_code": "no_media", "count": 1}]
    assert {item["reason"] for item in detail["refusal_reasons"]} == {
        "duplicate",
        "pending_cap",
    }


# ---------------------------------------------------------------------------
# CONSOLE-3: daily buckets are the browser's days
# ---------------------------------------------------------------------------
def test_daily_buckets_follow_the_time_zone_of_the_browser():
    late = make_done(1, "https://example.com/late")
    # 00:30 of 2 December in Rome
    set_columns(late, created_at="2026-12-01T23:30:00.000000+00:00")
    now = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)

    def counts(zone):
        dash = gui_queries.dashboard(hours=168, now=now, zone=zone)
        return {
            point["t"]: point["total"]
            for point in dash["timeseries"]["points"]
            if point["total"]
        }

    assert counts(None) == {"2026-12-01T00:00:00.000000+00:00": 1}  # UTC days
    rome = ZoneInfo("Europe/Rome")
    assert counts(rome) == {"2026-12-01T23:00:00.000000+00:00": 1}  # 2 Dec
    dash = gui_queries.dashboard(hours=168, now=now, zone=rome)
    points = dash["timeseries"]["points"]
    assert dash["window"]["time_zone"] == "Europe/Rome"
    assert len(points) == 8  # 25 Nov .. 2 Dec, local days
    assert all(point["t"].endswith("T23:00:00.000000+00:00") for point in points)
    # hourly buckets stay UTC hours
    day = gui_queries.dashboard(hours=24, now=now, zone=rome)
    assert day["timeseries"]["points"][0]["t"] == "2026-12-01T12:00:00.000000+00:00"


def test_daily_buckets_are_23_or_25_hours_when_the_clocks_change():
    rome = ZoneInfo("Europe/Rome")
    autumn = gui_queries.day_boundaries(
        datetime(2026, 10, 24, 12, tzinfo=UTC),
        datetime(2026, 10, 26, 12, tzinfo=UTC),
        rome,
    )
    gaps = [(b - a).total_seconds() / 3600 for a, b in itertools.pairwise(autumn)]
    assert gaps == [24, 25, 24]  # 25 October 2026: clocks back
    spring = gui_queries.day_boundaries(
        datetime(2026, 3, 28, 12, tzinfo=UTC),
        datetime(2026, 3, 30, 12, tzinfo=UTC),
        rome,
    )
    gaps = [(b - a).total_seconds() / 3600 for a, b in itertools.pairwise(spring)]
    assert gaps == [24, 23, 24]  # 29 March 2026: clocks forward
    # a request at 23:30 local on the long day counts on that day
    request_id = make_done(1, "https://example.com/dst")
    set_columns(request_id, created_at="2026-10-25T22:30:00.000000+00:00")
    dash = gui_queries.dashboard(
        hours=168, now=datetime(2026, 10, 27, 12, tzinfo=UTC), zone=rome
    )
    by_day = {
        point["t"]: point["total"]
        for point in dash["timeseries"]["points"]
        if point["total"]
    }
    assert by_day == {"2026-10-24T22:00:00.000000+00:00": 1}  # 25 Oct, local


@pytest.mark.parametrize(
    ("tz", "expected"),
    [
        ("Europe/Rome", "Europe/Rome"),
        ("America/Argentina/Buenos_Aires", "America/Argentina/Buenos_Aires"),
        ("Nowhere/Atlantis", "UTC"),
        ("../../etc/passwd", "UTC"),
        ("/etc/localtime", "UTC"),
        ("", "UTC"),
    ],
)
def test_the_dashboard_takes_the_time_zone_as_a_parameter(client, tz, expected):
    response = client.get("/api/dashboard", params={"hours": 168, "tz": tz})
    assert response.status_code == 200, response.text
    assert response.json()["window"]["time_zone"] == expected


def test_a_too_long_time_zone_is_422(client):
    response = client.get("/api/dashboard", params={"tz": "A" * 65})
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# CONSOLE-4: requeueable only when the requeue would not be skipped
# ---------------------------------------------------------------------------
def test_a_duplicate_of_a_delivered_link_is_not_requeueable(client):
    url = "https://www.instagram.com/p/dup/"
    original = make_done(-7, url, chat_type="group")
    duplicate = db.create_request(
        -7,
        url,
        normalized_url=url,
        status="duplicate",
        error_code="duplicate",
        error_message=f"same link as request {original}",
        chat_type="group",
    )
    detail = client.get(f"/api/requests/{duplicate}").json()
    assert detail["requeueable"] is False
    assert detail["requeue_blocked"] == "delivered"
    assert detail["duplicate_of"] == original
    # the list says the same, and the requeue really skips it
    listed = client.get("/api/requests", params={"status": "duplicate"}).json()
    assert [item["requeueable"] for item in listed["items"]] == [False]
    refused = client.get("/api/rate_limits").json()["recent_refused"]
    assert [item["requeueable"] for item in refused] == [False]
    result = client.post(
        "/api/requests/requeue", json={"ids": [duplicate]}, headers=SAME
    ).json()
    assert result["requeued"] == [] and result["skipped"] == [duplicate]


def test_a_duplicate_of_a_failed_link_stays_requeueable(client):
    url = "https://www.instagram.com/p/again/"
    first = make_failed(-7, url, "timeout")
    duplicate = db.create_request(
        -7,
        url,
        normalized_url=url,
        status="duplicate",
        error_code="duplicate",
        error_message=f"same link as request {first}",
    )
    detail = client.get(f"/api/requests/{duplicate}").json()
    assert detail["requeueable"] is True and detail["requeue_blocked"] is None
    assert detail["duplicate_of"] == first


def test_a_failure_whose_link_is_queued_again_is_blocked_as_active(client):
    url = "https://example.com/v"
    failed = make_failed(9, url, "timeout")
    db.create_request(9, url, normalized_url=url)  # the user sent it again
    detail = client.get(f"/api/requests/{failed}").json()
    assert detail["requeueable"] is False and detail["requeue_blocked"] == "active"
    queue = client.get("/api/queue").json()
    retry = {item["id"]: item for item in queue["retryable"]}
    assert retry[failed]["requeueable"] is False


def test_duplicate_of_is_read_from_the_message_only_for_duplicates():
    row = {"status": "duplicate", "error_message": "same link as request 42"}
    assert gui_queries.duplicate_of(row) == 42
    assert gui_queries.duplicate_of({**row, "status": "failed"}) is None
    assert gui_queries.duplicate_of({**row, "error_message": "other"}) is None
    assert gui_queries.duplicate_of({**row, "error_message": None}) is None


# ---------------------------------------------------------------------------
# CONSOLE-5 / CONSOLE-6 / CONSOLE-7: a database written by v0.8.1
# ---------------------------------------------------------------------------
def legacy_database(path: Path) -> None:
    """v0.8.1 rows: events naming the request as "id", history rows written
    a few microseconds before their event, failures without a code and the
    legacy statuses."""
    create_legacy_db(path)
    conn = sqlite3.connect(str(path))
    conn.executemany(
        "INSERT INTO requests (id, chat_id, url, status, created_at)"
        " VALUES (?, ?, ?, ?, ?)",
        [
            (7, 100, "https://youtu.be/f1", "failed", "2026-11-26T10:00:00"),
            (8, 100, "https://youtu.be/f2", "failed", "2026-11-26T11:00:00"),
        ],
    )
    events = [
        ({"type": "request_status", "id": 1, "status": "done"}, "2026-11-20T10:00:31.6"),
        ({"type": "request_event", "id": 1, "request_id": 1, "event_type": "compress",
          "duration_seconds": None}, "2026-11-20T10:00:20.000213"),
        ({"type": "unlimited", "chat_id": 100}, "2026-11-21T08:00:00"),
        ({"type": "unlimited_all"}, "2026-11-21T09:00:00"),
        ({"type": "db_cleared"}, "2026-11-21T09:30:00"),
    ]  # fmt: skip
    conn.executemany(
        "INSERT INTO updates (raw, created_at) VALUES (?, ?)",
        [(json.dumps(payload), at) for payload, at in events],
    )
    conn.execute(
        "INSERT INTO request_events (request_id, event_type, details, created_at)"
        " VALUES (1, 'created', 'from chat 100', '2026-11-20T10:00:00.000042')"
    )
    conn.commit()
    conn.close()


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    path = tmp_path / "legacy.db"
    legacy_database(path)
    monkeypatch.setenv("REQUESTS_DB", str(path))
    db.init_db()
    return path


def test_legacy_request_events_name_their_request(legacy, client):
    events = client.get("/api/events", params={"limit": 50}).json()["items"]
    created = next(item for item in events if item["type"] == "request_created")
    assert created["request_id"] == 1
    status = next(item for item in events if item["type"] == "request_status")
    assert status["request_id"] == 1 and status["status"] == "done"
    # a v0.8.1 request_event: "id" was the history row, request_id is right
    event = next(item for item in events if item["type"] == "request_event")
    assert event["request_id"] == 1
    # the non-request events keep no request id
    unlimited = next(item for item in events if item["type"] == "unlimited")
    assert unlimited.get("request_id") is None
    # the request filter finds the legacy rows too
    only = client.get("/api/events", params={"request_id": 1}).json()
    assert {item["type"] for item in only["items"]} == {
        "request_created",
        "request_status",
        "request_event",
    }
    assert only["total"] == 3
    assert client.get("/api/events", params={"request_id": 2}).json()["total"] == 0


def test_the_timeline_of_a_legacy_request_has_its_legacy_rows(legacy, client):
    timeline = client.get("/api/requests/1/timeline").json()
    items = timeline["items"]
    log = [item for item in items if item["source"] == "log"]
    assert {item["kind"] for item in log} == {
        "request_created",
        "request_status",
        "request_event",
    }
    history = {item["kind"]: item for item in items if item["source"] == "history"}
    assert set(history) == {"created", "compress"}
    # the two rows of one step are microseconds apart (two clocks): the
    # console pairs them within a second (request-detail.js mergeTimeline)
    event = next(item for item in log if item["kind"] == "request_event")
    assert event["details"] == "compress"
    gap = abs(
        datetime.fromisoformat(event["at"])
        - datetime.fromisoformat(history["compress"]["at"])
    )
    assert timedelta(0) < gap < timedelta(seconds=1)


def test_legacy_statuses_and_failures_without_a_code(legacy, client):
    now = datetime(2026, 11, 30, 12, tzinfo=UTC)
    dash = gui_queries.dashboard(hours=720, now=now)
    totals = dash["totals"]
    assert totals["total"] == 8
    assert totals["legacy"] == 2  # pending + unlimited
    assert esiti_sum(totals) == totals["total"]
    # the legacy failures have no code and no version: older versions
    assert totals["failed"] == 0 and totals["outdated_failed"] == 2
    assert dash["error_codes"] == [
        {
            "error_code": "none",
            "count": 0,
            "outdated": 2,
            "last_at": "2026-11-26T11:00:00.000000+00:00",
        }
    ]
    # the chart link: error_code=none&status=failed
    listed = client.get(
        "/api/requests", params={"error_code": "none", "status": "failed"}
    ).json()
    assert {item["id"] for item in listed["items"]} == {7, 8}
    facets = client.get("/api/requests/facets").json()
    statuses = {item["value"] for item in facets["statuses"]}
    assert {"pending", "unlimited"} <= statuses
    listed = client.get("/api/requests", params={"status": "pending,unlimited"}).json()
    assert listed["total"] == 2


# ---------------------------------------------------------------------------
# CONSOLE-8: "Sblocca tutte" counts the chats that were blocked
# ---------------------------------------------------------------------------
def test_unlimit_all_reports_the_chats_that_were_blocked(client):
    for chat_id in (5, 6, 7):
        make_done(chat_id, f"https://example.com/{chat_id}")
    db.set_chat_blocked_until(5, ago(minutes=-30))
    assert client.get("/api/chats").json()["blocked_total"] == 1
    result = client.post(
        "/api/rate_limits/unlimit_all", json={"requeue": False}, headers=SAME
    ).json()
    assert result["unblocked"] == 1 and result["chats"] == 3
    assert client.get("/api/chats").json()["blocked_total"] == 0
    again = client.post("/api/rate_limits/unlimit_all", json={}, headers=SAME).json()
    assert again["unblocked"] == 0


# ---------------------------------------------------------------------------
# CONSOLE-9: the "deferred" pseudo-status is accepted
# ---------------------------------------------------------------------------
def test_the_deferred_pseudo_status_is_accepted(client):
    db.create_request(1, "https://example.com/now")
    later = db.create_request(1, "https://example.com/later", not_before=ago(hours=-1))
    response = client.get(
        "/api/requests",
        params={"status": "deferred", "sort": "not_before", "order": "asc"},
    )
    assert response.status_code == 200, response.text
    # db.py (queue package) matches status = 'queued' AND not_before > now;
    # whatever it returns is a deferred row
    for item in response.json()["items"]:
        assert item["id"] == later and item["deferred"] is True


# ---------------------------------------------------------------------------
# CONSOLE-12: the comparison with a previous window the data does not cover
# ---------------------------------------------------------------------------
def test_the_comparison_says_how_much_of_the_previous_window_has_data():
    now = datetime(2026, 12, 2, 12, tzinfo=UTC)
    first = make_done(1, "https://example.com/first")
    set_columns(first, created_at=iso(now - timedelta(days=40)))
    dash = gui_queries.dashboard(hours=720, now=now)
    assert dash["first_request_at"] == iso(now - timedelta(days=40))
    assert dash["comparison"] == "partial"  # the previous 30 days hold 10
    assert dash["window"]["previous_start"] == iso(now - timedelta(days=60))
    assert gui_queries.dashboard(hours=24, now=now)["comparison"] == "full"
    set_columns(first, created_at=iso(now - timedelta(hours=2)))
    assert gui_queries.dashboard(hours=24, now=now)["comparison"] == "none"


# ---------------------------------------------------------------------------
# QUEUE-3: an interrupted request that used every attempt
# ---------------------------------------------------------------------------
def test_an_interrupted_request_at_max_attempts_is_a_crash_suspect(client):
    db.set_worker_status({"state": "running", "max_attempts": 3})
    request_id = make_failed(1, "https://example.com/oom", "interrupted")
    set_columns(request_id, attempts=3)
    detail = client.get(f"/api/requests/{request_id}").json()
    assert detail["max_attempts"] == 3 and detail["crash_suspect"] is True
    set_columns(request_id, attempts=1)
    assert client.get(f"/api/requests/{request_id}").json()["crash_suspect"] is False
    other = make_failed(1, "https://example.com/t", "timeout")
    set_columns(other, attempts=3)
    assert client.get(f"/api/requests/{other}").json()["crash_suspect"] is False


def test_without_a_heartbeat_max_attempts_comes_from_the_config(client, monkeypatch):
    monkeypatch.setattr(config, "WORKER_MAX_ATTEMPTS", 2, raising=False)
    request_id = make_failed(1, "https://example.com/oom", "interrupted")
    set_columns(request_id, attempts=2)
    detail = client.get(f"/api/requests/{request_id}").json()
    assert detail["max_attempts"] == 2 and detail["crash_suspect"] is True


# ---------------------------------------------------------------------------
# OPS-2 + INTAKE-7: the bot's own settings, warnings and privacy mode
# ---------------------------------------------------------------------------
BOT_SETTINGS = {"mode": "webhook", "cookies_configured": True, "proxy_configured": True}


@pytest.fixture
def gui_env(monkeypatch):
    """The GUI's own environment: no cookies, polling, a false file warning."""
    monkeypatch.setattr(
        config, "summary", lambda: {"mode": "polling", "cookies_configured": False}
    )
    monkeypatch.setattr(
        config,
        "validate",
        lambda: ["YTDLP_COOKIES_PATH='/etc/cookies.txt' does not exist"],
    )


def heartbeat(**bot):
    payload = {"state": "running", "heartbeat_seconds": 5, "version": "0.13.0"}
    if bot is not None:
        payload["bot"] = bot
    db.set_worker_status(payload)


def test_the_settings_and_warnings_come_from_the_bot(client, gui_env):
    heartbeat(
        username="smr_bot",
        can_read_all_group_messages=True,
        settings=BOT_SETTINGS,
        warnings=["RATE_LIMITS is empty: no rate limit"],
    )
    cfg = client.get("/api/config").json()
    assert cfg["settings"] == BOT_SETTINGS
    assert cfg["settings_source"] == "bot"
    assert cfg["bot"] == {"username": "smr_bot", "can_read_all_group_messages": True}
    assert cfg["warnings"] == ["RATE_LIMITS is empty: no rate limit"]
    assert not any("does not exist" in text for text in cfg["warnings"])
    assert cfg["warning_items"] == [
        {
            "text": "RATE_LIMITS is empty: no rate limit",
            "source": "bot",
            "kind": "config",
        }
    ]
    assert client.get("/api/worker").json()["bot"]["username"] == "smr_bot"


def test_without_the_bot_object_the_gui_values_are_labelled(client, gui_env):
    db.set_worker_status({"state": "running", "heartbeat_seconds": 5})  # older bot
    cfg = client.get("/api/config").json()
    assert cfg["settings"] == {"mode": "polling", "cookies_configured": False}
    assert cfg["settings_source"] == "gui" and cfg["bot"] is None
    assert [item["source"] for item in cfg["warning_items"]] == ["gui"]
    assert cfg["warnings"] == ["YTDLP_COOKIES_PATH='/etc/cookies.txt' does not exist"]


def test_the_gui_own_warnings_are_always_listed(gui_env):
    # a short admin token: a warning about the console itself
    settings = AuthSettings.from_env({"SECRET_KEY": "k" * 40, "ADMIN_TOKEN": "short"})
    assert settings.warnings
    client = TestClient(
        gui.create_app(settings), headers={"Authorization": "Bearer short"}
    )
    heartbeat(settings=BOT_SETTINGS, warnings=["from the bot"])
    items = client.get("/api/config").json()["warning_items"]
    assert [item["text"] for item in items] == [*settings.warnings, "from the bot"]
    assert [(item["source"], item["kind"]) for item in items] == [
        *[("gui", "gui")] * len(settings.warnings),
        ("bot", "config"),
    ]


def test_a_busy_database_gets_another_hint(monkeypatch):
    monkeypatch.setenv("REQUESTS_DB", "/data/locked/requests.db")
    busy = gui._database_startup_error(sqlite3.OperationalError("database is locked"))
    assert gui.DB_LOCKED_HINT in str(busy)
    # "locked" in the path is not a lock
    other = gui._database_startup_error(
        sqlite3.OperationalError(
            "cannot open database '/data/locked/requests.db': unable to open database"
        )
    )
    assert gui.DB_PERMISSION_HINT in str(other)
    assert "REQUESTS_DB=/data/locked/requests.db" in str(other)


def test_privacy_mode_is_a_warning(client, gui_env):
    heartbeat(
        username="smr_bot",
        can_read_all_group_messages=False,
        settings=BOT_SETTINGS,
        warnings=[],
    )
    cfg = client.get("/api/config").json()
    privacy = [item for item in cfg["warning_items"] if item["kind"] == "privacy"]
    assert privacy == [
        {
            "text": "Modalità privacy attiva: nei gruppi il bot vede i link solo dove"
            " è amministratore (disattivala con /setprivacy in @BotFather).",
            "source": "bot",
            "kind": "privacy",
        }
    ]
    assert privacy[0]["text"] in cfg["warnings"]


@pytest.mark.parametrize(
    "bot",
    [
        "not an object",
        {"settings": "nope", "warnings": "nope"},
        {"can_read_all_group_messages": "yes", "username": 5},
    ],
)
def test_a_malformed_bot_object_is_ignored(client, gui_env, bot):
    db.set_worker_status({"state": "running", "bot": bot})
    cfg = client.get("/api/config").json()
    assert cfg["settings_source"] == "gui"
    summary = gui_queries.worker_summary(db.get_worker_status())["bot"]
    if isinstance(bot, dict):
        assert summary == {"username": None, "can_read_all_group_messages": None}
    else:
        assert summary is None


def test_bot_settings_are_kept_json_simple():
    status = {
        "bot": {
            "settings": {"a": float("nan"), "b": "x" * 900, "c": [1, [2, [3, [4]]]]},
            "warnings": ["ok", "", 5, "y" * 900],
        }
    }
    settings, warnings = gui_queries.bot_config(status)
    assert settings["a"] is None and len(settings["b"]) == gui_queries.MAX_BOT_TEXT
    assert settings["c"][0] == 1 and isinstance(settings["c"][1][1][1], str)
    assert warnings[0] == "ok" and len(warnings) == 2


# ---------------------------------------------------------------------------
# Versions contract
# ---------------------------------------------------------------------------
def test_request_views_carry_the_versions_and_the_outdated_flag(client, monkeypatch):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    old = make_failed(1, "https://example.com/old", "no_media", version="0.11.0")
    current = make_failed(1, "https://example.com/new", "no_media")
    refused = refuse(1, "https://example.com/limit")
    done = make_done(1, "https://example.com/ok")
    legacy = db.create_request(1, "https://example.com/legacy", status="failed")
    set_columns(legacy, created_version=None, processed_version=None)
    views = {item["id"]: item for item in client.get("/api/requests").json()["items"]}
    assert views[old]["processed_version"] == "0.11.0"
    assert views[old]["created_version"] == "0.14.0"
    assert views[old]["current_version"] == "0.14.0"
    assert views[old]["outdated"] is True
    assert views[current]["outdated"] is False
    assert views[refused]["outdated"] is False  # refused by this version
    assert views[done]["outdated"] is False
    assert views[legacy]["outdated"] is True  # no version recorded
    # the filter matches the flag
    outdated = client.get("/api/requests", params={"outdated": "true"}).json()
    assert {item["id"] for item in outdated["items"]} == {old, legacy}
    assert outdated["total"] == 2
    fresh = client.get("/api/requests", params={"outdated": "false"}).json()
    assert {item["id"] for item in fresh["items"]} == {current, refused, done}
    failed = client.get(
        "/api/requests", params={"outdated": "true", "status": "failed", "limit": 1}
    ).json()
    assert failed["total"] == 2 and failed["has_more"] is True
    # the processed_version filter keeps the case and knows "none"
    by_version = client.get("/api/requests", params={"processed_version": "0.11.0"})
    assert [item["id"] for item in by_version.json()["items"]] == [old]
    unrecorded = client.get("/api/requests", params={"processed_version": "none"})
    assert {item["id"] for item in unrecorded.json()["items"]} == {refused, legacy}
    bad = client.get("/api/requests", params={"processed_version": "0.1;drop"})
    assert bad.status_code == 400


def test_refusals_of_older_versions_are_never_outdated(client, monkeypatch):
    # F1: rate limits and duplicates do not depend on what a version supports
    monkeypatch.setattr(src, "__version__", "0.14.0")
    limited = refuse(1, "https://example.com/limit")
    duplicate = refuse(1, "https://example.com/dup", "duplicate", "duplicate")
    set_columns(limited, created_version="0.11.0")
    set_columns(duplicate, created_version=None, processed_version=None)
    for request_id in (limited, duplicate):
        view = client.get(f"/api/requests/{request_id}").json()
        assert view["outdated"] is False, view["status"]
    outdated = client.get("/api/requests", params={"outdated": "true"}).json()
    assert outdated["items"] == [] and outdated["total"] == 0
    fresh = client.get("/api/requests", params={"outdated": "false"}).json()
    assert {item["id"] for item in fresh["items"]} == {limited, duplicate}
    assert gui_queries.is_outdated({"status": "duplicate"}) is False
    assert gui_queries.is_outdated({"status": "failed"}) is True


def test_facets_have_the_versions_the_backends_and_the_outdated_count(
    client, monkeypatch
):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    make_failed(1, "https://example.com/a", "no_media", version="0.11.0")
    done = make_done(1, "https://example.com/b")
    db.set_backend(done, "tiktok_player")
    facets = client.get("/api/requests/facets").json()
    assert {item["version"]: item["count"] for item in facets["versions"]} == {
        "0.11.0": 1,
        "0.14.0": 1,
    }
    assert {item["backend"]: item["count"] for item in facets["backends"]} == {
        "tiktok_player": 1,
        None: 1,
    }
    assert facets["current_version"] == "0.14.0" and facets["outdated"] == 1


def test_the_dashboard_counts_current_failures_and_older_ones_apart(monkeypatch):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    now = datetime.now(UTC)
    make_failed(1, "https://example.com/a", "no_media", version="0.11.0")
    make_failed(1, "https://example.com/b", "no_media", version="0.11.0")
    make_failed(1, "https://example.com/c", "no_media")
    make_failed(1, "https://example.com/d", "too_large")
    dash = gui_queries.dashboard(hours=24, now=now + timedelta(seconds=1))
    assert dash["version"] == "0.14.0"
    assert dash["totals"]["failed"] == 2 and dash["totals"]["outdated_failed"] == 2
    by_code = {item["error_code"]: item for item in dash["error_codes"]}
    assert (by_code["no_media"]["count"], by_code["no_media"]["outdated"]) == (1, 2)
    assert (by_code["too_large"]["count"], by_code["too_large"]["outdated"]) == (1, 0)
    assert sum(item["count"] for item in dash["error_codes"]) == 2
    assert sum(item["outdated"] for item in dash["error_codes"]) == 2
    assert dash["success_rate"] == 0.0
    assert esiti_sum(dash["totals"]) == dash["totals"]["total"]


def test_requeue_by_filter_takes_the_outdated_filter(client, monkeypatch):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    old = make_failed(1, "https://example.com/a", "no_media", version="0.11.0")
    make_failed(1, "https://example.com/b", "no_media")
    result = client.post(
        "/api/requests/requeue",
        json={"status": "failed", "outdated": True},
        headers=SAME,
    ).json()
    assert result["requeued"] == [old]


def test_the_export_has_the_versions_and_the_backend(client, monkeypatch):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    request_id = make_failed(1, "https://example.com/a", "no_media", version="0.11.0")
    db.set_backend(request_id, "instagram_embed")
    rows = client.get("/api/requests/export", params={"format": "json"}).json()
    item = rows["items"][0]
    assert item["created_version"] == "0.14.0"
    assert item["processed_version"] == "0.11.0"
    assert item["backend"] == "instagram_embed"
    exported = client.get(
        "/api/requests/export", params={"format": "json", "outdated": "false"}
    ).json()
    assert exported["count"] == 0
    header = client.get("/api/requests/export").text.splitlines()[0]
    assert header.endswith("created_version,processed_version,backend")


def test_the_timeline_shows_the_versions_of_the_events(client, monkeypatch):
    monkeypatch.setattr(src, "__version__", "0.14.0")
    request_id = make_failed(1, "https://example.com/a", "no_media", version="0.13.0")
    db.set_backend(request_id, "yt-dlp")
    items = client.get(f"/api/requests/{request_id}/timeline").json()["items"]
    processing = next(
        item
        for item in items
        if item["kind"] == "request_status" and item["status"] == "processing"
    )
    assert processing["version"] == "0.13.0"
    created = next(item for item in items if item["kind"] == "request_created")
    assert created["version"] == "0.14.0"


# ---------------------------------------------------------------------------
# Fallback contract: the backend of each request
# ---------------------------------------------------------------------------
def test_backends_on_the_dashboard_and_the_filter(client):
    served = {
        "tiktok_player": ("done", "done", "failed"),
        "yt-dlp": ("done",),
        "instagram_page": ("failed",),
    }
    ids = {}
    for backend, outcomes in served.items():
        for n, outcome in enumerate(outcomes):
            url = f"https://example.com/{backend}/{n}"
            if outcome == "done":
                request_id = make_done(1, url)
            else:
                request_id = make_failed(1, url, "unavailable")
            db.set_backend(request_id, backend)
            ids.setdefault(backend, []).append(request_id)
    make_done(1, "https://example.com/older")  # no backend recorded
    refuse(1, "https://example.com/refused")  # never processed: not counted
    dash = client.get("/api/dashboard").json()
    by_backend = {item["backend"]: item for item in dash["backends"]}
    assert by_backend["tiktok_player"] == {
        "backend": "tiktok_player",
        "total": 3,
        "done": 2,
        "failed": 1,
    }
    assert by_backend["instagram_page"]["failed"] == 1
    assert by_backend[None]["total"] == 1
    assert sum(item["total"] for item in dash["backends"]) == 6
    listed = client.get("/api/requests", params={"backend": "tiktok_player"}).json()
    assert sorted(item["id"] for item in listed["items"]) == ids["tiktok_player"]
    assert all(item["backend"] == "tiktok_player" for item in listed["items"])
    assert (
        client.get("/api/requests", params={"backend": "bad name"}).status_code == 400
    )


# ---------------------------------------------------------------------------
# OPS-6: LOG_LEVEL applies to uvicorn's loggers too
# ---------------------------------------------------------------------------
@pytest.fixture
def uvicorn_levels():
    loggers = [logging.getLogger(name) for name in gui.UVICORN_LOGGERS]
    levels = [item.level for item in loggers]
    yield loggers
    for item, level in zip(loggers, levels, strict=True):
        item.setLevel(level)


def test_log_level_above_info_reaches_the_uvicorn_loggers(monkeypatch, uvicorn_levels):
    for item in uvicorn_levels:
        item.setLevel(logging.INFO)  # what uvicorn's own config does
    monkeypatch.setattr(config, "LOG_LEVEL", "WARNING")
    gui._configure_logging()
    assert all(item.level == logging.WARNING for item in uvicorn_levels)
    assert not logging.getLogger("uvicorn.access").isEnabledFor(logging.INFO)


def test_log_level_info_or_debug_leaves_uvicorn_alone(monkeypatch, uvicorn_levels):
    for item in uvicorn_levels:
        item.setLevel(logging.INFO)
    monkeypatch.setattr(config, "LOG_LEVEL", "DEBUG")
    gui._configure_logging()
    assert all(item.level == logging.INFO for item in uvicorn_levels)


def _free_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("127.0.0.1", 0))
    sock.listen(16)
    return sock


def _gui_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("OAUTH_", "ADMIN_", "LOG_", "PYTHONWARN"))
    }
    env.update(
        REQUESTS_DB=str(tmp_path / "gui.db"),
        ADMIN_TOKEN=TOKEN,
        SECRET_KEY="s" * 40,
        PYTHONPATH=str(ROOT),
        PYTHONWARNINGS="default",  # deprecation warnings are shown
    )
    env.update(extra)
    return env


def test_with_log_level_warning_uvicorn_writes_no_access_lines(tmp_path):
    sock = _free_socket()
    port = sock.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "src.gui:app", "--fd", str(sock.fileno())],
        cwd=ROOT,
        env=_gui_env(tmp_path, LOG_LEVEL="WARNING"),
        pass_fds=[sock.fileno()],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while True:
            try:
                response = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2)
                break
            except httpx.TransportError:
                if time.monotonic() > deadline or process.poll() is not None:
                    raise
                time.sleep(0.1)
        assert response.status_code == 200
        assert (
            httpx.get(f"http://127.0.0.1:{port}/config", timeout=5).status_code == 200
        )
        api = httpx.get(
            f"http://127.0.0.1:{port}/api/config", headers=BEARER, timeout=5
        )
        assert api.status_code == 200
    finally:
        process.terminate()
        output, _ = process.communicate(timeout=20)
        sock.close()
    assert '"GET /config' not in output and '"GET /api/config' not in output, output
    assert "deprecated" not in output.lower(), output


def test_authlib_s_httpx_deprecation_is_silenced(tmp_path):
    script = textwrap.dedent("""
        import warnings
        import src.gui
        from authlib.deprecate import AuthlibDeprecationWarning
        warnings.warn(AuthlibDeprecationWarning(
            "The httpx module is deprecated; please use httpx2 instead."))
        warnings.warn(AuthlibDeprecationWarning("another deprecation"))
        """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        cwd=ROOT,
        env=_gui_env(tmp_path),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "httpx module is deprecated" not in result.stderr
    assert "another deprecation" in result.stderr  # only that one is filtered


# ---------------------------------------------------------------------------
# OPS-7: a database that cannot be opened is one error line
# ---------------------------------------------------------------------------
needs_permissions = pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root can write in a read-only directory",
)


@needs_permissions
def test_an_unwritable_database_directory_fails_the_startup_with_a_hint(
    tmp_path, monkeypatch, caplog
):
    locked = tmp_path / "readonly"
    locked.mkdir()
    locked.chmod(0o555)
    try:
        monkeypatch.setenv("REQUESTS_DB", str(locked / "requests.db"))
        app = make_app()
        with (
            caplog.at_level(logging.ERROR, logger="src.gui"),
            pytest.raises(gui.GuiStartupError) as raised,
            TestClient(app),
        ):
            pass
    finally:
        locked.chmod(0o755)
    message = str(raised.value)
    assert str(locked / "requests.db") in message
    assert "uid 1000" in message and "SQLITE_JOURNAL_MODE=delete" in message
    assert raised.value.__cause__ is None and raised.value.__suppress_context__
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert [record.getMessage() for record in errors] == [message]
    assert errors[0].exc_info is None


@needs_permissions
def test_a_database_directory_that_cannot_be_created_fails_with_a_hint(
    tmp_path, monkeypatch, caplog
):
    locked = tmp_path / "readonly"
    locked.mkdir()
    locked.chmod(0o555)
    path = locked / "missing" / "requests.db"  # makedirs raises PermissionError
    try:
        monkeypatch.setenv("REQUESTS_DB", str(path))
        app = make_app()
        with (
            caplog.at_level(logging.ERROR, logger="src.gui"),
            pytest.raises(gui.GuiStartupError) as raised,
            TestClient(app),
        ):
            pass
    finally:
        locked.chmod(0o755)
    message = str(raised.value)
    assert str(path) in message and "uid 1000" in message
    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert [record.getMessage() for record in errors] == [message]


@needs_permissions
def test_uvicorn_prints_one_line_and_no_traceback(tmp_path):
    locked = tmp_path / "readonly"
    locked.mkdir()
    locked.chmod(0o555)
    sock = _free_socket()
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "src.gui:app",
                "--fd",
                str(sock.fileno()),
            ],
            check=False,
            cwd=ROOT,
            env=_gui_env(tmp_path, REQUESTS_DB=str(locked / "requests.db")),
            pass_fds=[sock.fileno()],
            capture_output=True,
            text=True,
            timeout=60,
        )
    finally:
        sock.close()
        locked.chmod(0o755)
    output = result.stdout + result.stderr
    assert result.returncode != 0
    assert "Traceback" not in output, output
    hints = [line for line in output.splitlines() if "uid 1000" in line]
    assert len(hints) == 1 and "ERROR" in hints[0], output


def test_the_missing_login_configuration_is_one_line_too(caplog):
    app = gui.create_app(AuthSettings(secret_key="k" * 40))
    with (
        caplog.at_level(logging.ERROR, logger="src.gui"),
        pytest.raises(gui.GuiStartupError, match="ADMIN_TOKEN"),
        TestClient(app),
    ):
        pass
    assert [record.exc_info for record in caplog.records] == [None]
