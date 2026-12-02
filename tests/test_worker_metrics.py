"""Tests for src/metrics.py (counters move together, /metrics rendering)."""

import pytest
from prometheus_client import REGISTRY

from src import metrics

P = "telegram_downloader"


def value(name, **labels):
    """Sum of the ``name`` samples whose labels include ``labels`` (counters
    with a ``site`` label are summed over every site unless one is named)."""
    full = f"{P}_{name}"
    return sum(
        sample.value
        for family in REGISTRY.collect()
        for sample in family.samples
        if sample.name == full
        and all(sample.labels.get(key) == wanted for key, wanted in labels.items())
    )


def test_record_submit_counts_received_and_one_result():
    before = (
        value("links_received_total"),
        value("links_accepted_total", outcome="deferred"),
        value("links_refused_total", reason="pending_cap"),
    )
    metrics.record_submit("deferred")
    metrics.record_submit("pending_cap")
    assert value("links_received_total") == before[0] + 2
    assert value("links_accepted_total", outcome="deferred") == before[1] + 1
    assert value("links_refused_total", reason="pending_cap") == before[2] + 1


def test_record_job_done_counts_delivery():
    before = (
        value("processed_links_total", outcome="done"),
        value("downloads_ok_total", method="server_fetch"),
        value("files_sent_total", media_type="video"),
        value("bytes_sent_total"),
        value("processing_duration_seconds_count", outcome="done"),
    )
    metrics.record_job(
        "done", 1.5, method="server_fetch", sent={"video": 2}, bytes_sent=1000
    )
    assert value("processed_links_total", outcome="done") == before[0] + 1
    assert value("downloads_ok_total", method="server_fetch") == before[1] + 1
    assert value("files_sent_total", media_type="video") == before[2] + 2
    assert value("bytes_sent_total") == before[3] + 1000
    assert value("processing_duration_seconds_count", outcome="done") == before[4] + 1


def test_record_job_failures_by_phase_and_code():
    before = (
        value("downloads_failed_total", code="too_large"),
        value("files_too_large_total"),
        value("uploads_failed_total", code="send_failed"),
        value("downloads_failed_total", code="timeout"),
    )
    metrics.record_job("failed", 2.0, error_code="too_large", error_phase="download")
    metrics.record_job("failed", 2.0, error_code="send_failed", error_phase="send")
    metrics.record_job("retry", 2.0, error_code="timeout", error_phase="download")
    metrics.record_job("skipped", 0.1)
    assert value("downloads_failed_total", code="too_large") == before[0] + 1
    assert value("files_too_large_total") == before[1] + 1
    assert value("uploads_failed_total", code="send_failed") == before[2] + 1
    assert value("downloads_failed_total", code="timeout") == before[3] + 1


def test_record_job_without_a_phase_is_neither_a_download_nor_an_upload():
    before = (
        value("downloads_failed_total", code="invalid_request"),
        value("uploads_failed_total", code="invalid_request"),
        value("processed_links_total", outcome="failed"),
    )
    metrics.record_job("failed", 0.0, error_code="invalid_request")
    assert value("downloads_failed_total", code="invalid_request") == before[0]
    assert value("uploads_failed_total", code="invalid_request") == before[1]
    assert value("processed_links_total", outcome="failed") == before[2] + 1


def test_queue_depth_and_render():
    metrics.set_queue_depth(queued=4, deferred=2, running=1)
    assert value("queue_depth", state="queued") == 4
    assert value("queue_depth", state="deferred") == 2
    assert value("queue_depth", state="running") == 1
    body, content_type = metrics.render()
    assert content_type.startswith("text/plain")
    text = body.decode()
    assert f"{P}_links_received_total" in text
    assert f'{P}_links_refused_total{{reason="duplicate",site="unknown"}}' in text
    assert f"{P}_processing_duration_seconds_bucket" in text


# ---------------------------------------------------------------------------
# site label (OPS-4 / QUEUE-8)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("site", "label"),
    [
        ("instagram", "instagram"),
        ("tiktok", "tiktok"),
        ("youtube", "youtube"),
        ("facebook", "facebook"),
        ("twitter", "twitter"),
        ("reddit", "reddit"),
        (" TikTok ", "tiktok"),
        ("vimeo", "other"),
        ("example.com", "other"),
        ("", "unknown"),
        ("   ", "unknown"),
        (None, "unknown"),
        (42, "unknown"),
    ],
)
def test_site_label_is_bounded(site, label):
    assert metrics.site_label(site) == label
    assert metrics.site_label(site) in metrics.SITE_LABELS


def test_submits_and_attempts_are_counted_per_site():
    def snapshot():
        return {
            site: (
                value("links_received_total", site=site),
                value("links_accepted_total", outcome="queued", site=site),
                value("links_refused_total", reason="duplicate", site=site),
                value("processed_links_total", outcome="failed", site=site),
                value("downloads_failed_total", code="auth_required", site=site),
                value("uploads_failed_total", code="send_failed", site=site),
            )
            for site in ("instagram", "tiktok", "other", "unknown")
        }

    before = snapshot()
    metrics.record_submit("queued", site="instagram")
    metrics.record_submit("duplicate", site="tiktok")
    metrics.record_submit("unsupported")  # a refusal of the link checks
    metrics.record_job(
        "failed",
        1.0,
        error_code="auth_required",
        error_phase="download",
        site="instagram",
    )
    metrics.record_job(
        "failed", 1.0, error_code="send_failed", error_phase="send", site="vimeo"
    )
    after = snapshot()
    assert after["instagram"] == tuple(
        b + d for b, d in zip(before["instagram"], (1, 1, 0, 1, 1, 0), strict=True)
    )
    assert after["tiktok"] == tuple(
        b + d for b, d in zip(before["tiktok"], (1, 0, 1, 0, 0, 0), strict=True)
    )
    assert after["other"] == tuple(
        b + d for b, d in zip(before["other"], (0, 0, 0, 1, 0, 1), strict=True)
    )
    assert after["unknown"][0] == before["unknown"][0] + 1  # the refusal


def test_every_series_is_exported_from_the_start():
    """Known label values exist (as 0) before anything happened, so rate()
    and absent-series alerts work from the first scrape."""
    body, _ = metrics.render()
    text = body.decode()
    for site in metrics.SITE_LABELS:
        assert f'{P}_links_received_total{{site="{site}"}}' in text
        assert f'{P}_links_accepted_total{{outcome="queued",site="{site}"}}' in text
        assert f'{P}_processed_links_total{{outcome="done",site="{site}"}}' in text
    # the reasons the link checks refuse links with (providers.Rejection)
    for reason in (
        "invalid",
        "unsupported",
        "broken",
        "collection",
        "blocked",
        "unresolved",
        "removed",
    ):
        assert f'{P}_links_refused_total{{reason="{reason}",site="unknown"}}' in text
    # every kind of file the pipeline sends, photos included
    for media_type in ("video", "audio", "photo", "document"):
        assert f'{P}_files_sent_total{{media_type="{media_type}"}}' in text


def test_record_submit_keeps_its_positional_form():
    """The handlers call record_submit(reason) without a site."""
    before = value("links_refused_total", reason="removed", site="unknown")
    metrics.record_submit("removed")
    assert value("links_refused_total", reason="removed", site="unknown") == (
        before + 1
    )
