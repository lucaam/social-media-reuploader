"""The canonical site of a request (``requests.site``).

``providers.site_of`` groups the yt-dlp extractor keys of one site, the
worker stores it with every request, migration 6 adds the column and
``db.backfill_sites`` fills it for the rows of older versions; the console
groups, filters and exports by it.
"""

from __future__ import annotations

import csv
import io
import logging
import sqlite3
import threading
import time

import pytest
from fastapi.testclient import TestClient

from src import config, db, gui, gui_queries, providers
from src.gui_auth import AuthSettings
from src.providers import ProviderMatch
from tests.test_db import LEGACY_REQUESTS, create_legacy_db

TOKEN = "admin-token-0123456789abcdef"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("REQUESTS_DB", str(tmp_path / "requests.db"))
    monkeypatch.setattr(config, "ALLOWED_PROVIDERS", (), raising=False)
    monkeypatch.setattr(config, "BLOCKED_PROVIDERS", (), raising=False)
    monkeypatch.setattr(config, "ALLOW_COLLECTION_LINKS", False, raising=False)
    providers._reset_for_tests()
    return tmp_path / "requests.db"


def make_app():
    return gui.create_app(AuthSettings(secret_key="k" * 40, admin_token=TOKEN))


@pytest.fixture
def client():
    return TestClient(make_app(), headers=BEARER)


def create(url, provider=None, *, chat_id=10, status="queued", **fields):
    """A request as the worker records it (site from the provider and URL)."""
    site = providers.site_of(provider, url) if provider else None
    return db.create_request(
        chat_id, url, status=status, provider=provider, site=site, **fields
    )


def deliver(request_id, media_type=None):
    assert db.claim_request(request_id)
    assert db.mark_done(request_id, media_type=media_type)
    return request_id


# ---------------------------------------------------------------------------
# providers.site_of / site_display_name
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("key", "url", "site"),
    [
        # one site, several extractor keys
        ("TikTok", None, "tiktok"),
        ("TikTokVM", None, "tiktok"),
        (None, "https://vm.tiktok.com/ZMabc123/", "tiktok"),
        (None, "https://www.tiktok.com/@user/video/7234567890123456789", "tiktok"),
        ("Youtube", None, "youtube"),
        ("YoutubeClip", None, "youtube"),
        ("YoutubeTab", None, "youtube"),
        (None, "https://youtu.be/dQw4w9WgXcQ", "youtube"),
        (None, "https://www.youtube.com/shorts/dQw4w9WgXcQ", "youtube"),
        ("Facebook", None, "facebook"),
        ("FacebookReel", None, "facebook"),
        (None, "https://fb.watch/abc123XYZ/", "facebook"),
        (None, "https://www.facebook.com/share/r/1AbCdEfGh/", "facebook"),
        ("Instagram", None, "instagram"),
        ("InstagramStory", None, "instagram"),
        (None, "https://www.instagram.com/share/reel/BAabc123/", "instagram"),
        (None, "https://www.instagram.com/reel/C9abcDEF123/", "instagram"),
        ("Twitter", None, "twitter"),
        (None, "https://x.com/user/status/1234567890", "twitter"),
        (None, "https://twitter.com/user/status/1234567890", "twitter"),
        (None, "https://fxtwitter.com/user/status/1234567890", "twitter"),
        ("Reddit", None, "reddit"),
        (None, "https://redd.it/abc123", "reddit"),
        (None, "https://www.reddit.com/r/videos/comments/abc123/title/", "reddit"),
        # the key wins over the URL; an unknown key falls back to the URL
        ("TikTokVM", "https://example.com/whatever", "tiktok"),
        ("NoSuchExtractor", "https://vm.tiktok.com/ZMabc123/", "tiktok"),
        ("Generic", "https://example.com/video.mp4", "example.com"),
        # the keys of older rows (any case) and site names
        ("tiktok", None, "tiktok"),
        ("youtube", None, "youtube"),
        ("x", None, "twitter"),
        # wrappers are unwrapped offline
        (
            None,
            "https://www.google.com/url?q=https://www.tiktok.com/@a/video/1",
            "tiktok",
        ),
        # unsupported sites: the registrable domain
        (None, "https://example.com/page", "example.com"),
        (None, "https://www.example.com/page", "example.com"),
        (None, "https://news.bbc.co.uk/video", "bbc"),
        (None, "https://shop.example.co.uk/item", "example.co.uk"),
        (None, "https://bit.ly/abc", "bit.ly"),
        # junk
        (None, "junk", None),
        (None, "", None),
        (None, None, None),
        (None, "javascript:alert(1)", None),
        (None, "https://127.0.0.1/video", None),
        ("", "not a url at all", None),
    ],
)
def test_site_of(key, url, site):
    assert providers.site_of(key, url) == site


def test_site_of_is_cached_and_pure():
    assert providers.site_of(url="https://vm.tiktok.com/ZMabc123/") == "tiktok"
    before = providers._site_for.cache_info().hits
    assert providers.site_of(url="https://vm.tiktok.com/ZMabc123/") == "tiktok"
    assert providers._site_for.cache_info().hits > before


@pytest.mark.parametrize(
    ("site", "name"),
    [
        ("tiktok", "TikTok"),
        ("youtube", "YouTube"),
        ("twitter", "X (Twitter)"),
        ("instagram", "Instagram"),
        ("example.com", "example.com"),
        ("", ""),
        (None, ""),
    ],
)
def test_site_display_name(site, name):
    assert providers.site_display_name(site) == name


def test_site_display_name_of_a_family_without_a_curated_name():
    family = next(
        entry.family
        for entry in providers._registry().extractors
        if entry.family not in providers._FAMILY_NAMES and not entry.unsupported
    )
    assert providers.site_display_name(family)  # a name, never ""


def test_check_link_fills_the_site_as_the_last_field():
    match = providers.match_provider("https://vm.tiktok.com/ZMabc123/")
    assert (match.key, match.site) == ("TikTokVM", "tiktok")
    # positional construction (four fields) still works
    legacy = ProviderMatch("Youtube", "YouTube", "https://youtu.be/x", "https://x")
    assert legacy.site is None


# ---------------------------------------------------------------------------
# Migration 6 and the backfill
# ---------------------------------------------------------------------------
EXTRA_LEGACY_ROWS = [
    # id, url
    (101, "https://vm.tiktok.com/ZMabc123/"),
    (102, "https://www.instagram.com/share/reel/BAabc123/"),
    (103, "https://fb.watch/abc123XYZ/"),
    (104, "https://redd.it/abc123"),
    (105, "https://example.com/page"),
    (106, "not a link"),
]


def legacy_database(path):
    """A v0.8.1 database (no provider, no site) with rows of every kind."""
    create_legacy_db(path)
    conn = sqlite3.connect(str(path))
    conn.executemany(
        "INSERT INTO requests (id, chat_id, url, status, created_at)"
        " VALUES (?, 500, ?, 'done', '2026-11-26T10:00:00')",
        EXTRA_LEGACY_ROWS,
    )
    conn.commit()
    conn.close()


def sites(path):
    conn = sqlite3.connect(str(path))
    try:
        return dict(conn.execute("SELECT id, site FROM requests ORDER BY id"))
    finally:
        conn.close()


def test_migration_6_and_backfill_on_a_v081_database(isolated):
    legacy_database(isolated)
    db.init_db()
    with db.connect() as conn:
        assert db._user_version(conn) == db.SCHEMA_VERSION >= 6
        assert "site" in db._table_columns(conn, "requests")
        assert db._index_exists(conn, "idx_requests_site_created")
        plan = conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM requests"
            " WHERE site = ? AND created_at >= ?",
            ("tiktok", "2026-01-01"),
        ).fetchall()
    assert any("idx_requests_site_created" in str(tuple(row)) for row in plan)
    assert set(sites(isolated).values()) == {None}  # the migration only adds it

    total = len(LEGACY_REQUESTS) + len(EXTRA_LEGACY_ROWS)
    assert db.backfill_sites(providers.site_of, batch=4) == total
    assert sites(isolated) == {
        1: "youtube",
        2: "youtube",
        3: "twitter",
        4: "twitter",
        5: "vimeo",
        6: "vimeo",
        101: "tiktok",
        102: "instagram",
        103: "facebook",
        104: "reddit",
        105: "example.com",
        106: "",  # not classifiable: never read again
    }
    assert db.backfill_sites(providers.site_of) == 0  # idempotent
    # the "" rows count as not recognised
    assert db.count_requests(site="none") == 1
    assert db.count_requests(site=[None, "tiktok"]) == 2
    assert db.count_requests(site=["", "youtube"]) == 3


def test_backfill_uses_the_stored_provider(isolated):
    db.init_db()
    keyed = db.create_request(1, "https://example.com/x", provider="TikTokVM")
    plain = db.create_request(1, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    kept = db.create_request(1, "https://example.com/y", provider="Reddit", site="x")
    seen = []

    def classify(provider, url):
        seen.append((provider, url))
        return providers.site_of(provider, url)

    assert db.backfill_sites(classify) == 2
    assert seen == [
        ("TikTokVM", "https://example.com/x"),
        (None, "https://www.youtube.com/watch?v=dQw4w9WgXcQ"),
    ]
    assert [db.get_request(i)["site"] for i in (keyed, plain, kept)] == [
        "tiktok",
        "youtube",
        "x",
    ]


def test_backfill_stops_between_batches_and_resumes(isolated):
    db.init_db()
    for n in range(7):
        db.create_request(1, f"https://vimeo.com/{n}")
    calls = []

    def stop():
        calls.append(1)
        return len(calls) > 2  # two batches, then stop

    assert db.backfill_sites(providers.site_of, batch=2, should_stop=stop) == 4
    assert db.count_requests(site="vimeo") == 4
    assert db.backfill_sites(providers.site_of, batch=2) == 3
    assert db.count_requests(site="vimeo") == 7


def test_backfill_propagates_classifier_errors_and_keeps_the_rows(isolated):
    db.init_db()
    request_id = db.create_request(1, "https://vimeo.com/1")

    def broken(provider, url):
        raise RuntimeError("no yt-dlp")

    with pytest.raises(RuntimeError):
        db.backfill_sites(broken)
    assert db.get_request(request_id)["site"] is None  # retried at the next start


def test_backfill_is_safe_from_two_processes_at_once(isolated):
    db.init_db()
    for n in range(60):
        db.create_request(n % 3, f"https://vimeo.com/{n}")
    results, errors = [], []

    def classify(provider, url):
        time.sleep(0.001)
        return providers.site_of(provider, url)

    def run():
        try:
            results.append(db.backfill_sites(classify, batch=7))
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert errors == []
    assert sum(results) == 60  # every row updated exactly once
    assert db.count_requests(site="vimeo") == 60


def test_the_console_backfills_at_startup(isolated, caplog):
    legacy_database(isolated)
    db.init_db()
    with (
        caplog.at_level(logging.INFO, logger="src.gui"),
        TestClient(make_app(), headers=BEARER) as client,
    ):
        assert client.get("/health").status_code == 200
        deadline = time.monotonic() + 10
        while db.count_requests(site=["tiktok"]) == 0:
            assert time.monotonic() < deadline, "the backfill did not run"
            time.sleep(0.02)
    total = len(LEGACY_REQUESTS) + len(EXTRA_LEGACY_ROWS)
    assert f"Backfilled the site of {total} requests" in caplog.text
    assert sites(isolated)[101] == "tiktok"


def test_the_console_backfill_logs_its_failures(monkeypatch, caplog):
    def broken(classify, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "backfill_sites", broken)
    with caplog.at_level(logging.WARNING, logger="src.gui"):
        assert gui.backfill_sites() == 0
    assert "Cannot backfill the site of the requests" in caplog.text


# ---------------------------------------------------------------------------
# The console
# ---------------------------------------------------------------------------
@pytest.fixture
def seeded():
    """TikTok under two keys, YouTube under three, an unknown and a legacy row."""
    db.init_db()
    rows = {
        "tiktok": deliver(
            create("https://www.tiktok.com/@a/video/1", "TikTok"), "video"
        ),
        "tiktok_vm": deliver(
            create("https://vm.tiktok.com/ZMabc/", "TikTokVM"), "video"
        ),
        "tiktok_refused": create(
            "https://vm.tiktok.com/ZMdef/",
            "TikTokVM",
            status="rate_limited",
            error_code="rate_limited",
        ),
        "youtube": deliver(create("https://youtu.be/dQw4w9WgXcQ", "Youtube"), "video"),
        "youtube_clip": deliver(
            create("https://www.youtube.com/clip/Ugkxabc", "YoutubeClip"), "audio"
        ),
        "youtube_failed": create("https://youtu.be/aaaaaaaaaaa", "Youtube"),
        "unknown": db.create_request(11, "javascript:alert(1)", site=""),
        "legacy": deliver(db.create_request(11, "https://vimeo.com/1")),
    }
    assert db.claim_request(rows["youtube_failed"])
    assert db.mark_failed(rows["youtube_failed"], error_code="unavailable")
    return rows


def test_request_views_carry_site_and_site_name(client, seeded):
    item = client.get(f"/api/requests/{seeded['tiktok_vm']}").json()
    assert (item["provider"], item["provider_name"]) == ("TikTokVM", "TikTok")
    assert (item["site"], item["site_name"]) == ("tiktok", "TikTok")
    page = client.get("/api/requests", params={"limit": 50}).json()["items"]
    by_id = {item["id"]: item for item in page}
    assert by_id[seeded["unknown"]]["site"] == ""
    assert by_id[seeded["unknown"]]["site_name"] is None
    assert by_id[seeded["legacy"]]["site"] is None


def test_filter_by_site_covers_every_extractor_key(client, seeded):
    def ids(**params):
        response = client.get("/api/requests", params=params)
        assert response.status_code == 200, response.text
        return {item["id"] for item in response.json()["items"]}

    tiktok = {seeded["tiktok"], seeded["tiktok_vm"], seeded["tiktok_refused"]}
    assert ids(site="tiktok") == tiktok
    assert ids(site="TikTok") == tiktok  # lowercased like the other filters
    assert ids(site="tiktok,youtube") == tiktok | {
        seeded["youtube"],
        seeded["youtube_clip"],
        seeded["youtube_failed"],
    }
    # "none": not recognised ("") and not classified yet (NULL)
    assert ids(site="none") == {seeded["unknown"], seeded["legacy"]}
    assert ids(site="tiktok", status="done") == {seeded["tiktok"], seeded["tiktok_vm"]}
    # the extractor-key filter is kept, and matches the stored keys in any case
    assert ids(provider="tiktokvm") == {seeded["tiktok_vm"], seeded["tiktok_refused"]}
    assert ids(provider="TikTok") == {seeded["tiktok"]}
    assert client.get("/api/requests", params={"site": "bad site!"}).status_code == 400
    too_many = ",".join(f"s{n}" for n in range(40))
    assert client.get("/api/requests", params={"site": too_many}).status_code == 400


def test_facets_list_one_entry_per_site(client, seeded):
    facets = client.get("/api/requests/facets").json()
    by_site = {item["site"]: item for item in facets["sites"]}
    assert by_site["tiktok"] == {"site": "tiktok", "name": "TikTok", "count": 3}
    assert by_site["youtube"] == {"site": "youtube", "name": "YouTube", "count": 3}
    assert by_site[None] == {"site": None, "name": None, "count": 2}
    assert list(by_site) == ["tiktok", "youtube", None]
    assert {item["value"] for item in facets["providers"]} >= {"TikTok", "TikTokVM"}


def test_dashboard_groups_by_site(client, seeded):
    dash = client.get("/api/dashboard", params={"hours": 24}).json()
    by_site = {item["site"]: item for item in dash["sites"]}
    assert by_site["tiktok"] == {
        "site": "tiktok",
        "name": "TikTok",
        "total": 3,
        "done": 2,
        "failed": 0,
        "refused": 1,
    }
    assert by_site["youtube"] == {
        "site": "youtube",
        "name": "YouTube",
        "total": 3,
        "done": 2,
        "failed": 1,
        "refused": 0,
    }
    assert by_site[None]["total"] == 2  # "" and NULL together, last
    assert dash["sites"][-1]["site"] is None
    assert sum(item["total"] for item in dash["sites"]) == dash["totals"]["total"]
    assert len(client.get("/api/dashboard", params={"top": 1}).json()["sites"]) == 1
    assert dash["providers"]  # kept for compatibility
    # media types: delivered requests only, the legacy one is "historical"
    media = {item["media_type"]: item for item in dash["media_types"]}
    assert media == {
        "video": {"media_type": "video", "total": 3, "done": 3, "failed": 0},
        "audio": {"media_type": "audio", "total": 1, "done": 1, "failed": 0},
        "historical": {"media_type": "historical", "total": 1, "done": 1, "failed": 0},
    }
    assert sum(item["total"] for item in media.values()) == dash["totals"]["done"]


def test_chat_detail_groups_by_site(client, seeded):
    detail = client.get("/api/chats/10").json()
    assert detail["sites"] == [
        {"site": "tiktok", "name": "TikTok", "count": 3},
        {"site": "youtube", "name": "YouTube", "count": 3},
    ]
    assert {item["provider"] for item in detail["providers"]} == {
        "TikTok",
        "TikTokVM",
        "Youtube",
        "YoutubeClip",
    }
    assert detail["media_types"] == [
        {"media_type": "video", "count": 3},
        {"media_type": "audio", "count": 1},
    ]
    other = client.get("/api/chats/11").json()
    assert other["sites"] == [{"site": None, "name": None, "count": 2}]
    assert other["media_types"] == [{"media_type": "historical", "count": 1}]


def test_export_has_the_site_column(client, seeded):
    assert gui_queries.EXPORT_COLUMNS.index("site") == (
        gui_queries.EXPORT_COLUMNS.index("provider") + 1
    )
    response = client.get(
        "/api/requests/export", params={"format": "csv", "site": "tiktok"}
    )
    assert response.status_code == 200, response.text
    rows = list(csv.DictReader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert {row["site"] for row in rows} == {"tiktok"}
    assert {row["provider"] for row in rows} == {"TikTok", "TikTokVM"}
    document = client.get(
        "/api/requests/export", params={"format": "json", "site": "none"}
    ).json()
    assert document["filters"]["site"] == ["none"]
    assert {item["site"] for item in document["items"]} == {"", None}


def test_requeue_by_filter_honours_the_site(client, seeded):
    other = create("https://www.youtube.com/watch?v=bbbbbbbbbbb", "Youtube")
    assert db.claim_request(other)
    assert db.mark_failed(other, error_code="unavailable")
    response = client.post(
        "/api/requests/requeue", json={"status": "failed", "site": "tiktok"}
    )
    assert response.json()["requeued"] == []
    response = client.post(
        "/api/requests/requeue", json={"status": "failed", "site": "youtube"}
    )
    assert sorted(response.json()["requeued"]) == sorted(
        [seeded["youtube_failed"], other]
    )
