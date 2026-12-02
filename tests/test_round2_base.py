"""Shared pieces of round two: request versions, the backend, fallback settings.

Migration 7 adds ``requests.created_version`` / ``processed_version`` /
``backend``; the worker's claim stamps the version of every attempt, the
pipeline records the backend (``db.set_backend``), the console filters by
both and the status events carry the version. The fallback package starts
from the skeleton of ``src.fallback`` and the settings of ``src.config``.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

import src
from src import config, db, fallback, metrics
from tests.test_db import LEGACY_REQUESTS, create_legacy_db

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "src" / "config.py"
NEW_COLUMNS = {"created_version", "processed_version", "backend"}
NEW_INDEXES = ("idx_requests_processed_version", "idx_requests_backend")


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    monkeypatch.setattr(src, "__version__", "0.13.0")
    return tmp_path / "requests.db"


def status_events(request_id, status=None):
    """The ``request_status`` events of a request, oldest first."""
    events = [
        event
        for event in db.list_events_after(0, limit=5000)
        if event["type"] == db.EventType.REQUEST_STATUS
        and event.get("request_id") == request_id
    ]
    if status is not None:
        events = [event for event in events if event["status"] == status]
    return events


# ---------------------------------------------------------------------------
# Migration 7
# ---------------------------------------------------------------------------
def database_at(path, version):
    """A database with the schema of ``version`` (e.g. 5 = main, 6 = sites)."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    for target, migration in db._MIGRATIONS:
        if target <= version:
            migration(conn)
    conn.execute(f"PRAGMA user_version = {int(version)}")
    conn.executemany(
        "INSERT INTO requests (id, chat_id, url, status, created_at, attempts,"
        " error_code) VALUES (?, 700, ?, ?, '2026-11-20T10:00:00.000000+00:00', 1, ?)",
        [
            (1, "https://www.instagram.com/p/OLD1/", "failed", "no_media"),
            (2, "https://www.tiktok.com/@a/video/1", "done", None),
            (3, "https://www.tiktok.com/@a/video/2", "queued", None),
        ],
    )
    conn.commit()
    conn.close()


def assert_migrated(path, ids):
    with db.connect() as conn:
        assert db._user_version(conn) == db.SCHEMA_VERSION == 7
        assert NEW_COLUMNS <= db._table_columns(conn, "requests")
        for name in NEW_INDEXES:
            assert db._index_exists(conn, name)
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM requests"
            " WHERE processed_version = ?",
            ("0.13.0",),
        ).fetchall()
    assert any("idx_requests_processed_version" in str(tuple(row)) for row in plan)
    raw = sqlite3.connect(str(path))
    try:
        rows = raw.execute(
            "SELECT id, created_version, processed_version, backend FROM requests"
        ).fetchall()
    finally:
        raw.close()
    legacy = {row[0]: row[1:] for row in rows if row[0] in ids}
    assert set(legacy) == set(ids)
    # no backfill of the past: every legacy row keeps NULL
    assert set(legacy.values()) == {(None, None, None)}


@pytest.mark.parametrize("version", [5, 6], ids=["main-schema-5", "sites-schema-6"])
def test_migration_7_on_a_current_database(isolated, version):
    database_at(isolated, version)
    db.init_db()
    assert_migrated(isolated, {1, 2, 3})
    # the legacy queued row is claimed and stamped by this version
    row = db.claim_next_request()
    assert (row["id"], row["processed_version"], row["created_version"]) == (
        3,
        "0.13.0",
        None,
    )


def test_migration_7_on_a_v081_database(isolated):
    create_legacy_db(isolated)
    db.init_db()
    assert_migrated(isolated, {row[0] for row in LEGACY_REQUESTS})


def test_migration_7_is_idempotent(isolated):
    database_at(isolated, 6)
    db.init_db()
    with db.connect() as conn:
        db._migration_7_request_versions(conn)  # columns/indexes already there
        assert NEW_COLUMNS <= db._table_columns(conn, "requests")


def test_new_database_has_the_columns(isolated):
    db.init_db()
    with db.connect() as conn:
        assert NEW_COLUMNS <= db._table_columns(conn, "requests")


# ---------------------------------------------------------------------------
# created_version / processed_version
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("status", ["queued", "rate_limited", "duplicate"])
def test_create_request_records_the_running_version(status):
    request_id = db.create_request(1, "https://x.test/a", status=status)
    row = db.get_request(request_id)
    assert row["created_version"] == "0.13.0"
    assert row["processed_version"] is None
    assert row["backend"] is None


def test_create_request_keeps_an_explicit_version(monkeypatch):
    request_id = db.create_request(1, "https://x.test/a", created_version="0.12.0")
    assert db.get_request(request_id)["created_version"] == "0.12.0"
    # read at call time: a patched src.__version__ is honoured
    monkeypatch.setattr(src, "__version__", "0.0.0-dev")
    other = db.create_request(1, "https://x.test/b")
    assert db.get_request(other)["created_version"] == "0.0.0-dev"
    assert db.code_version() == "0.0.0-dev"


def test_every_claim_overwrites_processed_version(monkeypatch):
    request_id = db.create_request(1, "https://x.test/a")
    row = db.claim_next_request()
    assert (row["id"], row["processed_version"]) == (request_id, "0.13.0")
    assert db.set_backend(request_id, "yt-dlp")
    assert db.defer_request(request_id, db.now_iso(), reason="retry")
    # the retry is claimed by a newer worker
    monkeypatch.setattr(src, "__version__", "0.14.0")
    retry = db.claim_next_request()
    assert retry["id"] == request_id
    assert retry["attempts"] == 2
    assert retry["processed_version"] == "0.14.0"
    assert retry["created_version"] == "0.13.0"  # never changes
    assert retry["backend"] is None  # the new attempt records its own


def test_claim_request_and_an_explicit_version():
    request_id = db.create_request(1, "https://x.test/a")
    row = db.claim_request(request_id, version="0.15.0")
    assert row["processed_version"] == "0.15.0"
    [event] = status_events(request_id, "processing")
    assert event["version"] == "0.15.0"


def test_a_requeued_failure_is_stamped_again_by_the_next_claim(monkeypatch):
    request_id = db.create_request(1, "https://x.test/a")
    db.claim_next_request()
    assert db.mark_failed(request_id, error_code="no_media")
    monkeypatch.setattr(src, "__version__", "0.14.0")
    assert db.requeue_requests([request_id]) == [request_id]
    # until it is processed again the row still says who failed it
    assert db.get_request(request_id)["processed_version"] == "0.13.0"
    assert db.claim_next_request()["processed_version"] == "0.14.0"


# ---------------------------------------------------------------------------
# set_backend
# ---------------------------------------------------------------------------
def test_set_backend_records_clears_and_reports_missing_rows():
    request_id = db.create_request(1, "https://x.test/a")
    assert db.set_backend(request_id, "tiktok_player")
    assert db.get_request(request_id)["backend"] == "tiktok_player"
    assert db.set_backend(request_id, "  yt-dlp  ")
    assert db.get_request(request_id)["backend"] == "yt-dlp"
    assert db.set_backend(request_id, "x" * 200)
    assert db.get_request(request_id)["backend"] == "x" * db.MAX_BACKEND_LENGTH
    assert db.set_backend(request_id, "")
    assert db.get_request(request_id)["backend"] is None
    assert db.set_backend(request_id, "instagram_page")
    assert db.set_backend(request_id, None)
    assert db.get_request(request_id)["backend"] is None
    assert db.set_backend(987654, "yt-dlp") is False
    with pytest.raises(TypeError):
        db.set_backend(request_id, 3)


def test_set_backend_appends_an_update_event():
    request_id = db.create_request(1, "https://x.test/a")
    db.set_backend(request_id, "instagram_embed")
    [event] = [
        event
        for event in db.list_events_after(0)
        if event["type"] == db.EventType.REQUEST_UPDATED
    ]
    assert (event["request_id"], event["backend"]) == (request_id, "instagram_embed")


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------
def make_rows(monkeypatch):
    """ids: a = 0.13.0/yt-dlp, b = 0.14.0/tiktok_player, c = legacy NULLs,
    d = "" (blank) values, e = never processed."""
    ids = {}
    for name, version, backend in (
        ("a", "0.13.0", "yt-dlp"),
        ("b", "0.14.0", "tiktok_player"),
    ):
        monkeypatch.setattr(src, "__version__", version)
        ids[name] = db.create_request(1, f"https://x.test/{name}")
        assert db.claim_request(ids[name])["processed_version"] == version
        db.set_backend(ids[name], backend)
        db.mark_done(ids[name])
    ids["c"] = db.create_request(1, "https://x.test/c")
    ids["d"] = db.create_request(1, "https://x.test/d")
    ids["e"] = db.create_request(1, "https://x.test/e")
    with db.write() as conn:
        conn.execute(
            "UPDATE requests SET processed_version = NULL, backend = NULL,"
            " created_version = NULL WHERE id = ?",
            (ids["c"],),
        )
        conn.execute(
            "UPDATE requests SET processed_version = '', backend = '' WHERE id = ?",
            (ids["d"],),
        )
    return ids


def listed(**filters):
    return {row["id"] for row in db.list_requests(**filters)}


def test_processed_version_and_backend_filters(monkeypatch):
    ids = make_rows(monkeypatch)
    unknown = {ids["c"], ids["d"], ids["e"]}
    assert listed(processed_version="0.13.0") == {ids["a"]}
    assert listed(processed_version=["0.13.0", "0.14.0"]) == {ids["a"], ids["b"]}
    assert listed(processed_version=["none"]) == unknown
    assert listed(processed_version=[""]) == unknown
    assert listed(processed_version=[None, "0.14.0"]) == unknown | {ids["b"]}
    assert listed(processed_version=[]) == set()
    assert listed(backend="tiktok_player") == {ids["b"]}
    assert listed(backend=["none"]) == unknown
    assert listed(backend=["yt-dlp", "none"]) == unknown | {ids["a"]}
    assert listed(processed_version="0.13.0", backend="tiktok_player") == set()
    assert db.count_requests(backend=["yt-dlp", "tiktok_player"]) == 2
    assert db.count_requests(processed_version="none") == 3


def test_filters_are_parameters_not_sql(monkeypatch):
    make_rows(monkeypatch)
    assert listed(backend="x' OR 1=1 --") == set()
    assert listed(processed_version="0.13.0' OR '1'='1") == set()


# ---------------------------------------------------------------------------
# Events carry the version
# ---------------------------------------------------------------------------
def test_processing_and_end_events_carry_version_and_backend(monkeypatch):
    request_id = db.create_request(1, "https://x.test/a")
    [created] = [
        event
        for event in db.list_events_after(0)
        if event["type"] == db.EventType.REQUEST_CREATED
    ]
    assert created["version"] == "0.13.0"
    db.claim_next_request()
    [processing] = status_events(request_id, "processing")
    assert processing["version"] == "0.13.0"
    assert "backend" not in processing  # not known yet
    db.set_backend(request_id, "instagram_page")
    assert db.mark_sending(request_id)
    assert "version" not in status_events(request_id, "sending")[0]
    assert db.mark_done(request_id, media_type="video")
    [done] = status_events(request_id, "done")
    assert (done["version"], done["backend"]) == ("0.13.0", "instagram_page")


def test_failure_events_carry_version_and_backend(monkeypatch):
    request_id = db.create_request(1, "https://x.test/a")
    monkeypatch.setattr(src, "__version__", "0.14.0")
    db.claim_next_request()
    db.set_backend(request_id, "yt-dlp")
    assert db.mark_failed(request_id, error_code="no_media")
    [failed] = status_events(request_id, "failed")
    assert (failed["version"], failed["backend"]) == ("0.14.0", "yt-dlp")
    # requeue (back to queued) is not an attempt: no version on that event
    assert db.requeue_requests([request_id]) == [request_id]
    assert "version" not in status_events(request_id, "queued")[-1]


def test_failure_without_backend_has_no_backend_key():
    request_id = db.create_request(1, "https://x.test/a")
    db.claim_next_request()
    db.mark_failed(request_id, error_code="no_media")
    [failed] = status_events(request_id, "failed")
    assert failed["version"] == "0.13.0"
    assert "backend" not in failed


def test_interrupted_and_cancelled_ends_carry_the_version():
    first = db.create_request(1, "https://x.test/a")
    second = db.create_request(1, "https://x.test/b")
    db.claim_request(first)
    db.recover_interrupted(rehydrate=False, max_attempts=1)
    [failed] = status_events(first, "failed")
    assert failed["version"] == "0.13.0"
    [aborted] = status_events(second, "aborted")
    assert aborted["version"] == "0.13.0"
    third = db.create_request(1, "https://x.test/c")
    assert db.cancel_requests([third]) == [third]
    assert status_events(third, "cancelled")[0]["version"] == "0.13.0"


def test_event_payloads_are_json():
    request_id = db.create_request(1, "https://x.test/a")
    db.claim_next_request()
    with db.connect() as conn:
        raws = [row[0] for row in conn.execute("SELECT raw FROM updates")]
    for raw in raws:
        body = json.loads(raw)
        if body.get("request_id") == request_id and body["type"] != "request_updated":
            assert body["version"] == "0.13.0"


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------
def test_fallback_attempts_metric():
    assert metrics.FALLBACK_ATTEMPTS is metrics.fallback_attempts_total
    body, _ = metrics.render()
    text = body.decode()
    assert "# TYPE telegram_downloader_fallback_attempts_total counter" in text
    for backend in fallback.BACKENDS:
        assert f'backend="{backend}"' in text
    before = metrics.FALLBACK_ATTEMPTS.labels(
        platform="tiktok", backend="tiktok_player", outcome="ok"
    )._value.get()
    metrics.FALLBACK_ATTEMPTS.labels(
        platform="tiktok", backend="tiktok_player", outcome="ok"
    ).inc()
    after = metrics.FALLBACK_ATTEMPTS.labels(
        platform="tiktok", backend="tiktok_player", outcome="ok"
    )._value.get()
    assert after == before + 1
    assert set(metrics.FALLBACK_OUTCOMES) == {
        "ok",
        "unavailable",
        "failed",
        "budget",
        "disabled",
    }
    assert {b for bs in metrics.FALLBACK_BACKENDS.values() for b in bs} == set(
        fallback.BACKENDS
    )


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------
def load_config(monkeypatch, **env):
    for name, value in env.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    spec = importlib.util.spec_from_file_location("_config_round2", CONFIG_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FALLBACK_SETTINGS = (
    "TIKTOK_FALLBACK",
    "INSTAGRAM_FALLBACK",
    "FALLBACK_WITH_COOKIES",
    "FALLBACK_TIMEOUT",
    "FALLBACK_RATE_LIMIT",
)


def test_fallback_settings_defaults(monkeypatch):
    cfg = load_config(monkeypatch, **dict.fromkeys(FALLBACK_SETTINGS))
    assert cfg.TIKTOK_FALLBACK is True
    assert cfg.INSTAGRAM_FALLBACK is True
    assert cfg.FALLBACK_WITH_COOKIES is False
    assert cfg.FALLBACK_TIMEOUT == 20.0
    assert cfg.FALLBACK_RATE_LIMIT == 30
    assert cfg.CONFIG_WARNINGS == []
    summary = cfg.summary()
    assert summary["tiktok_fallback"] is True
    assert summary["instagram_fallback"] is True
    assert summary["fallback_with_cookies"] is False
    assert summary["fallback_timeout"] == 20.0
    assert summary["fallback_rate_limit"] == 30


def test_fallback_settings_parsing(monkeypatch):
    cfg = load_config(
        monkeypatch,
        TIKTOK_FALLBACK="off",
        INSTAGRAM_FALLBACK="0",
        FALLBACK_WITH_COOKIES="yes",
        FALLBACK_TIMEOUT="45.5",
        FALLBACK_RATE_LIMIT="6e1",
    )
    assert (cfg.TIKTOK_FALLBACK, cfg.INSTAGRAM_FALLBACK) == (False, False)
    assert cfg.FALLBACK_WITH_COOKIES is True
    assert cfg.FALLBACK_TIMEOUT == 45.5
    assert cfg.FALLBACK_RATE_LIMIT == 60
    assert cfg.CONFIG_WARNINGS == []


def test_fallback_settings_validation(monkeypatch):
    cfg = load_config(
        monkeypatch,
        TIKTOK_FALLBACK="maybe",
        INSTAGRAM_FALLBACK="true",
        FALLBACK_WITH_COOKIES="",
        FALLBACK_TIMEOUT="1",
        FALLBACK_RATE_LIMIT="0",
    )
    assert cfg.TIKTOK_FALLBACK is True  # invalid -> default, with a warning
    assert cfg.FALLBACK_WITH_COOKIES is False
    assert cfg.FALLBACK_TIMEOUT == 5.0
    assert cfg.FALLBACK_RATE_LIMIT == 1
    warned = " ".join(cfg.CONFIG_WARNINGS)
    for name in ("TIKTOK_FALLBACK", "FALLBACK_TIMEOUT", "FALLBACK_RATE_LIMIT"):
        assert f"{name}=" in warned
    cfg = load_config(monkeypatch, FALLBACK_TIMEOUT="nan", FALLBACK_RATE_LIMIT="x")
    assert (cfg.FALLBACK_TIMEOUT, cfg.FALLBACK_RATE_LIMIT) == (20.0, 30)


def test_fallback_settings_are_documented():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    values = (ROOT / "charts/social-media-reuploader/values.yaml").read_text(
        encoding="utf-8"
    )
    for name in FALLBACK_SETTINGS:
        assert f"| `{name}` |" in readme
        assert f"  {name}: null" in values


# ---------------------------------------------------------------------------
# src.fallback skeleton
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("provider", "url", "expected"),
    [
        ("TikTok", "https://example.com/x", "tiktok"),
        ("TikTokVM", "", "tiktok"),
        ("tiktok", "", "tiktok"),
        ("Instagram", "", "instagram"),
        ("InstagramIOS", "", "instagram"),
        (None, "https://www.tiktok.com/@a/video/123", "tiktok"),
        (None, "https://vm.tiktok.com/ZMabc/", "tiktok"),
        (None, "https://vt.tiktok.com/ZSabc/", "tiktok"),
        (None, "https://www.tiktok.com/@a/photo/123", "tiktok"),
        (None, "HTTPS://WWW.TIKTOK.COM./t/abc", "tiktok"),
        (None, "https://www.instagram.com/p/ABC/", "instagram"),
        (None, "https://instagram.com/reel/ABC/", "instagram"),
        (None, "http://instagr.am/p/ABC/", "instagram"),
        ("", "https://www.instagram.com/tv/ABC/", "instagram"),
        ("Youtube", "https://youtu.be/abc", None),
        (None, "https://nottiktok.com/@a/video/1", None),
        (None, "https://tiktok.com.evil.test/video/1", None),
        (None, "https://evil.test/?u=https://www.tiktok.com/", None),
        (None, "ftp://www.tiktok.com/x", None),
        (None, "www.tiktok.com/@a/video/1", None),
        (None, "https://[::1/", None),
        (None, "", None),
        (None, None, None),
    ],
)
def test_platform_of(provider, url, expected):
    assert fallback.platform_of(provider, url) == expected


def test_enabled_follows_the_settings(monkeypatch):
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", True)
    monkeypatch.setattr(config, "INSTAGRAM_FALLBACK", False)
    assert fallback.enabled("tiktok") is True
    assert fallback.enabled("instagram") is False
    monkeypatch.setattr(config, "TIKTOK_FALLBACK", False)
    monkeypatch.setattr(config, "INSTAGRAM_FALLBACK", True)
    assert fallback.enabled("tiktok") is False
    assert fallback.enabled("instagram") is True
    assert fallback.enabled("youtube") is False
    assert fallback.enabled("") is False


def test_skeleton_interface():
    assert fallback.BACKENDS == ("tiktok_player", "instagram_page", "instagram_embed")
    assert fallback.YTDLP_BACKEND == "yt-dlp"
    error = RuntimeError("login required")
    # the skeleton never changes the current behaviour (the fallback package
    # implements the policy); the signatures are the contract's
    assert fallback.should_try("tiktok", error, cookies_configured=False) in (
        True,
        False,
    )
    assert fallback.prefer_fallback("instagram", cookies_configured=False) is False
    assert fallback.note_ytdlp_failure("tiktok", error) is None
    result = asyncio.run(
        fallback.extract("https://x.test/", "youtube", "/nonexistent", timeout=5)
    )
    assert result is None


def test_importing_fallback_does_no_network_work():
    code = (
        "import socket\n"
        "def refuse(*a, **k):\n"
        "    raise AssertionError('network at import')\n"
        "socket.socket.connect = refuse\n"
        "socket.create_connection = refuse\n"
        "socket.getaddrinfo = refuse\n"
        "import src.fallback\n"
        "print(src.fallback.platform_of(None, 'https://vm.tiktok.com/x'))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "tiktok"
