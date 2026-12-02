"""Prometheus metrics of the bot process.

The worker records every link it receives (:func:`record_submit`) and every
processing attempt it finishes (:func:`record_job`) through the helpers below,
so each branch increments exactly one outcome. :func:`render` returns the
``/metrics`` response body and content type for the entrypoints.

Metric names keep the historical ``telegram_downloader_`` prefix; counters
that existed before (processed links, failed downloads, files sent, files
too large) keep their names and gained labels.

The link and attempt counters carry a bounded ``site`` label
(:func:`site_label`): the family of the most common sites (youtube,
instagram, tiktok, facebook, twitter, reddit), ``other`` for every other
site and ``unknown`` when the site is not known (e.g. a link refused before
any site was recognised), so the number of series stays small whatever
links users send.
"""

from __future__ import annotations

from collections.abc import Mapping

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

_PREFIX = "telegram_downloader"

# Submit results (src.worker.SubmitStatus values).
ACCEPTED_RESULTS = ("queued", "deferred")
REFUSED_RESULTS = (
    "duplicate",
    "rate_limited",
    "pending_cap",
    "unsupported",
    "ignored",
    "closed",
    # Links the handlers refuse before submitting them (providers.Rejection).
    "invalid",
    "broken",
    "collection",
    "blocked",
    "unresolved",
    "removed",
)
# Outcomes of one processing attempt (src.pipeline.Outcome values).
JOB_OUTCOMES = ("done", "failed", "retry", "skipped", "interrupted", "crashed")
DOWNLOAD_METHODS = ("local", "server_fetch")
# Files sent, by kind (pipeline: Telegram media types and documents).
MEDIA_TYPES = ("video", "audio", "photo", "document")
# ``site`` label values: these site families (providers.site_of) as they
# are, every other site as OTHER_SITE, a missing one as UNKNOWN_SITE.
SITES = ("youtube", "instagram", "tiktok", "facebook", "twitter", "reddit")
OTHER_SITE = "other"
UNKNOWN_SITE = "unknown"
SITE_LABELS = (*SITES, OTHER_SITE, UNKNOWN_SITE)
QUEUE_STATES = ("queued", "deferred", "running")
# Cookie-less fallback (src.fallback): platform -> its backends, and the
# outcomes of one fallback attempt.
FALLBACK_BACKENDS = {
    "tiktok": ("tiktok_player",),
    "instagram": ("instagram_page", "instagram_embed"),
}
FALLBACK_OUTCOMES = ("ok", "unavailable", "failed", "budget", "disabled")
# Error phases: "download" (extract/download/convert) or "send" (Telegram).
DOWNLOAD_PHASE = "download"
SEND_PHASE = "send"

links_received_total = Counter(
    f"{_PREFIX}_links_received_total",
    "Links submitted to the worker or refused by the link checks, by site",
    ["site"],
)
links_accepted_total = Counter(
    f"{_PREFIX}_links_accepted_total",
    "Links accepted for processing (queued now or deferred), by site",
    ["outcome", "site"],
)
links_refused_total = Counter(
    f"{_PREFIX}_links_refused_total",
    "Links refused or ignored, by reason and site",
    ["reason", "site"],
)
processed_links_total = Counter(
    f"{_PREFIX}_processed_links_total",
    "Processing attempts finished, by outcome and site",
    ["outcome", "site"],
)
downloads_ok_total = Counter(
    f"{_PREFIX}_downloads_ok_total",
    "Links whose media was obtained and delivered, by method",
    ["method"],
)
downloads_failed_total = Counter(
    f"{_PREFIX}_downloads_failed_total",
    "Attempts that failed before delivery (extract/download/convert), by error "
    "code and site",
    ["code", "site"],
)
uploads_failed_total = Counter(
    f"{_PREFIX}_uploads_failed_total",
    "Attempts that failed on Telegram's side (URL fetch, upload, or a flood "
    "wait before them), by error code and site",
    ["code", "site"],
)
files_sent_total = Counter(
    f"{_PREFIX}_files_sent_total",
    "Files successfully sent to Telegram, by media type",
    ["media_type"],
)
bytes_sent_total = Counter(
    f"{_PREFIX}_bytes_sent_total",
    "Bytes of media delivered to Telegram (uploads and URL fetches)",
)
files_too_large_total = Counter(
    f"{_PREFIX}_files_too_large_total",
    "Links refused because the media cannot fit Telegram's size limit",
)
processing_duration_seconds = Histogram(
    f"{_PREFIX}_processing_duration_seconds",
    "Duration of one processing attempt, by outcome",
    ["outcome"],
    buckets=(1, 2.5, 5, 10, 20, 30, 60, 120, 300, 600, 1200, 1800, 3600),
)
fallback_attempts_total = Counter(
    f"{_PREFIX}_fallback_attempts_total",
    "Cookie-less fallback extractions (src.fallback), by platform, backend and "
    "outcome (ok, unavailable, failed, budget, disabled)",
    ["platform", "backend", "outcome"],
)
# Name used by src.fallback (fallback contract).
FALLBACK_ATTEMPTS = fallback_attempts_total
queue_depth = Gauge(
    f"{_PREFIX}_queue_depth",
    "Requests waiting (queued: due now, deferred: later) or running",
    ["state"],
)

# Create the known label values so they are exported (as 0) from the start.
for _site in SITE_LABELS:
    links_received_total.labels(site=_site)
    for _value in ACCEPTED_RESULTS:
        links_accepted_total.labels(outcome=_value, site=_site)
    for _value in REFUSED_RESULTS:
        links_refused_total.labels(reason=_value, site=_site)
    for _value in JOB_OUTCOMES:
        processed_links_total.labels(outcome=_value, site=_site)
for _value in JOB_OUTCOMES:
    processing_duration_seconds.labels(outcome=_value)
for _value in DOWNLOAD_METHODS:
    downloads_ok_total.labels(method=_value)
for _value in MEDIA_TYPES:
    files_sent_total.labels(media_type=_value)
for _value in QUEUE_STATES:
    queue_depth.labels(state=_value)
for _platform, _backends in FALLBACK_BACKENDS.items():
    for _backend in _backends:
        for _value in FALLBACK_OUTCOMES:
            fallback_attempts_total.labels(
                platform=_platform, backend=_backend, outcome=_value
            )


def site_label(site: str | None) -> str:
    """The ``site`` label of a request site (``providers.site_of``).

    One of :data:`SITES` as it is, :data:`OTHER_SITE` for any other site
    (a domain such as ``example.com`` or a less common family) and
    :data:`UNKNOWN_SITE` for None or a blank value.
    """
    if not isinstance(site, str) or not site.strip():
        return UNKNOWN_SITE
    value = site.strip().lower()
    return value if value in SITES else OTHER_SITE


def record_submit(result: str, site: str | None = None) -> None:
    """One link and its result: a ``WorkerPool.submit`` status, or the
    reason the link checks refused it before submitting it.

    ``site`` is the request site (see :func:`site_label`); refusals without
    a known site count as ``unknown``.
    """
    label = site_label(site)
    links_received_total.labels(site=label).inc()
    if result in ACCEPTED_RESULTS:
        links_accepted_total.labels(outcome=result, site=label).inc()
    else:
        links_refused_total.labels(reason=result, site=label).inc()


def record_job(
    outcome: str,
    duration_seconds: float,
    *,
    error_code: str | None = None,
    error_phase: str | None = None,
    method: str | None = None,
    sent: Mapping[str, int] | None = None,
    bytes_sent: int = 0,
    site: str | None = None,
) -> None:
    """One processing attempt finished.

    ``done`` counts the delivery (method, files by media type, bytes);
    ``failed``/``retry`` count the error code as a download
    (``error_phase == "download"``) or an upload (``"send"``) failure.
    Attempts without a phase (rows that cannot be processed at all) are
    only counted as processed. ``site`` labels the processed and failure
    counters (see :func:`site_label`).
    """
    label = site_label(site)
    processed_links_total.labels(outcome=outcome, site=label).inc()
    processing_duration_seconds.labels(outcome=outcome).observe(
        max(0.0, duration_seconds)
    )
    if outcome == "done":
        downloads_ok_total.labels(method=method or "local").inc()
        for media_type, count in (sent or {}).items():
            if count > 0:
                files_sent_total.labels(media_type=media_type).inc(count)
        if bytes_sent > 0:
            bytes_sent_total.inc(bytes_sent)
        return
    if outcome not in ("failed", "retry") or not error_code:
        return
    if error_phase == SEND_PHASE:
        uploads_failed_total.labels(code=error_code, site=label).inc()
    elif error_phase == DOWNLOAD_PHASE:
        downloads_failed_total.labels(code=error_code, site=label).inc()
    if error_code == "too_large" and outcome == "failed":
        files_too_large_total.inc()


def set_queue_depth(*, queued: int, deferred: int, running: int) -> None:
    queue_depth.labels(state="queued").set(queued)
    queue_depth.labels(state="deferred").set(deferred)
    queue_depth.labels(state="running").set(running)


def render(registry: CollectorRegistry = REGISTRY) -> tuple[bytes, str]:
    """``(body, content_type)`` of the Prometheus text exposition."""
    return generate_latest(registry), CONTENT_TYPE_LATEST
