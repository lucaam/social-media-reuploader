"""Regression tests of the queue package (round two).

QUEUE-1 / INTAKE-9: a visible reaction for deferred and refused links in
every chat type. QUEUE-2: a restart (or a crashed job) that gives up is a
failure (🍌 + a reply). QUEUE-3: requests running at a crash are retried
with a backoff, one at a time. QUEUE-4: cancelled/aborted requests settle
their feedback. QUEUE-5: unavoidable failures give their rate-limit slot
back. OPS-4 / QUEUE-8: a bounded ``site`` label on the metrics. OPS-2: the
bot publishes its own settings and warnings. CONSOLE-9: the ``deferred``
pseudo-status of the request filters.

Same fakes as tests/test_worker.py: a real SQLite file, fake yt-dlp, ffmpeg
and Bot API. No network.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
import time

import pytest

import src
from src import config, db, downloader, messages, metrics, pipeline, worker
from src.providers import ProviderMatch
from src.worker import SubmitStatus
from tests.test_worker import (
    REPO_ROOT,
    TOKEN,
    URL,
    URL2,
    URL3,
    URL4,
    claim,
    force,
    make_env,
    match,
    metric,
    new_request,
    run,
    started_pool,
    status,
    wait_until,
)

GROUP = -100123
TIKTOK = "https://www.tiktok.com/@someone/video/7000000000000000001"


@pytest.fixture
def env(tmp_path, monkeypatch):
    return make_env(tmp_path, monkeypatch)


def reactions_on(env, chat_id, message_id):
    return [
        call[2][1]
        for call in env.tg.of("set_message_reaction")
        if call[1] == chat_id and call[2][0] == message_id
    ]


def tiktok_match(url=TIKTOK):
    return ProviderMatch(
        key="TikTok", name="TikTok", url=url, normalized_url=url, site="tiktok"
    )


def hang_on(monkeypatch, *urls):
    """pipeline.process hangs on ``urls`` and writes nothing when cancelled:
    stopping the pool then leaves the row 'processing', like a process that
    was killed (kill -9, OOM) in the middle of the job. Returns the ids of
    the requests that started hanging, in order."""
    real = pipeline.process
    hanging = []

    async def process(token, row, state):
        if row["url"] in urls:
            hanging.append(int(row["id"]))
            await asyncio.Event().wait()  # until cancelled; no db write
        return await real(token, row, state)

    monkeypatch.setattr(pipeline, "process", process)
    return hanging


async def crash(pool):
    """The process dies: the hanging jobs are cancelled without any write."""
    await pool.stop(timeout=0)


def cancel_from_another_process(request_id):
    """What POST /api/requests/cancel does, from the GUI process."""
    script = (
        f"from src import db; print(db.cancel_requests([{request_id}], actor='admin'))"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return done.stdout.strip()


# ---------------------------------------------------------------------------
# QUEUE-1 / INTAKE-9: every link gets a sign, in every chat type
# ---------------------------------------------------------------------------
def test_group_refusals_get_one_reaction_each_and_no_text(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ((2, 3600),))
    group = {"chat_type": "supergroup"}

    async def scenario():
        pool = await started_pool()
        try:
            first = await pool.submit(
                GROUP, URL, provider=match(), original_message_id=112, **group
            )
            second = await pool.submit(
                GROUP, URL2, provider=match(URL2), original_message_id=113, **group
            )
            await wait_until(
                lambda: status(first.request_id) == status(second.request_id) == "done"
            )
            limited = await pool.submit(
                GROUP, URL3, provider=match(URL3), original_message_id=114, **group
            )
            again = await pool.submit(
                GROUP, URL, provider=match(), original_message_id=115, **group
            )
            await wait_until(
                lambda: reactions_on(env, GROUP, 114) and reactions_on(env, GROUP, 115)
            )
            await asyncio.sleep(0.2)  # nothing else follows
            return limited, again
        finally:
            await pool.stop()

    limited, again = run(scenario())
    assert limited.status == SubmitStatus.RATE_LIMITED
    assert again.status == SubmitStatus.DUPLICATE
    assert reactions_on(env, GROUP, 112) == ["👀", "🏆"]
    assert reactions_on(env, GROUP, 113) == ["👀", "🏆"]
    assert reactions_on(env, GROUP, 114) == [worker.REACTION_LIMITED]
    assert reactions_on(env, GROUP, 115) == [worker.REACTION_DUPLICATE]
    assert env.tg.of("send_message") == []  # groups get no text
    assert len(env.tg.uploads()) == 2


def test_throttled_private_refusal_still_gets_the_reaction(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ((1, 3600),))

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        results = []
        for message_id, url in enumerate((URL, URL2, URL3), start=1):
            results.append(
                await pool.submit(
                    42, url, provider=match(url), original_message_id=message_id
                )
            )
            await asyncio.sleep(0.05)  # let the notice go out
        await pool.stop()
        return results

    results = run(scenario())
    assert [r.status for r in results] == ["queued", "rate_limited", "rate_limited"]
    assert len(env.tg.texts()) == 1  # the second notice is throttled
    assert reactions_on(env, 42, 1) == []  # accepted: the claim sets 👀
    assert reactions_on(env, 42, 2) == [worker.REACTION_LIMITED]
    assert reactions_on(env, 42, 3) == [worker.REACTION_LIMITED]


def test_pending_cap_refusal_in_a_group_gets_the_sleepy_reaction(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ())
    monkeypatch.setattr(config, "MAX_PENDING_PER_CHAT", 1)

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        kwargs = {"chat_type": "group"}
        await pool.submit(-5, URL, provider=match(), original_message_id=1, **kwargs)
        refused = await pool.submit(
            -5, URL2, provider=match(URL2), original_message_id=2, **kwargs
        )
        await pool.stop()
        return refused

    assert run(scenario()).status == SubmitStatus.PENDING_CAP
    assert [(c[1], c[2]) for c in env.tg.calls] == [(-5, (2, worker.REACTION_LIMITED))]


@pytest.mark.parametrize("chat_type", ["private", "supergroup"])
def test_deferred_link_shows_the_eyes_at_once(env, monkeypatch, chat_type):
    monkeypatch.setattr(config, "RATE_LIMITS", ((1, 10),))
    chat_id = 42 if chat_type == "private" else GROUP

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        await pool.submit(
            chat_id, URL, provider=match(), chat_type=chat_type, original_message_id=1
        )
        deferred = await pool.submit(
            chat_id,
            URL2,
            provider=match(URL2),
            chat_type=chat_type,
            original_message_id=2,
        )
        await pool.stop()
        return deferred

    deferred = run(scenario())
    assert deferred.status == SubmitStatus.DEFERRED
    # not up to RATE_LIMIT_MAX_DEFER_SECONDS of silence until the claim
    assert reactions_on(env, chat_id, 2) == [pipeline.REACTION_WORKING]
    expected = [messages.deferred(deferred.delay_seconds)]
    assert env.tg.texts() == (expected if chat_type == "private" else [])


@pytest.mark.parametrize("chat_type", ["private", "supergroup"])
def test_link_queued_behind_busy_slots_shows_the_eyes_at_once(
    env, monkeypatch, chat_type
):
    monkeypatch.setattr(config, "RATE_LIMITS", ())
    chat_id = 42 if chat_type == "private" else GROUP

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        # every slot runs a job: the claim of a new link may be minutes away
        pool._jobs = {900 + n: object() for n in range(pool.workers)}
        kwargs = {"chat_type": chat_type}
        # one message with two links: the bot's single reaction is set once
        first = await pool.submit(
            chat_id, URL, provider=match(), original_message_id=1, **kwargs
        )
        second = await pool.submit(
            chat_id, URL2, provider=match(URL2), original_message_id=1, **kwargs
        )
        await asyncio.sleep(0.05)  # the reactions are spawned
        pool._jobs = {}
        await pool.stop()
        return first, second

    first, second = run(scenario())
    assert (first.status, second.status) == ("queued", "queued")
    assert reactions_on(env, chat_id, 1) == [pipeline.REACTION_WORKING]
    assert env.tg.texts() == []


def test_refused_link_next_to_an_accepted_one_leaves_the_reaction_alone(
    env, monkeypatch
):
    monkeypatch.setattr(config, "RATE_LIMITS", ())

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        await pool.submit(-7, URL, provider=match(), original_message_id=1)
        # message 2 has two links: a new one and a copy of message 1's
        accepted = await pool.submit(
            -7, URL2, provider=match(URL2), original_message_id=2
        )
        duplicate = await pool.submit(-7, URL, provider=match(), original_message_id=2)
        await pool.stop()
        return accepted, duplicate

    accepted, duplicate = run(scenario())
    assert accepted.status == SubmitStatus.QUEUED
    assert duplicate.status == SubmitStatus.DUPLICATE
    # the bot has one reaction per message: the accepted link's 👀/🏆 wins
    assert env.tg.of("set_message_reaction") == []


def test_two_deferred_links_of_one_message_react_once(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ((1, 10),))

    async def scenario():
        pool = worker.WorkerPool(TOKEN)
        await pool.submit(-7, URL, provider=match(), original_message_id=1)
        results = [
            await pool.submit(-7, url, provider=match(url), original_message_id=2)
            for url in (URL2, URL3)
        ]
        await pool.stop()
        return results

    results = run(scenario())
    assert [r.status for r in results] == ["deferred", "deferred"]
    assert reactions_on(env, -7, 2) == [pipeline.REACTION_WORKING]


def test_who_owns_the_reaction_of_a_message():
    now = "2026-12-01T10:00:00.000000+00:00"
    later = "2026-12-01T10:01:00.000000+00:00"
    earlier = "2026-12-01T09:59:00.000000+00:00"

    def row(request_id, status, not_before=None):
        return {"id": request_id, "status": status, "not_before": not_before}

    taken = worker._reaction_taken
    assert not taken(5, [], now)
    for showing in ("processing", "sending", "done"):
        assert taken(5, [row(9, showing)], now)
    assert taken(5, [row(9, "queued")], now)  # due: its claim sets 👀
    assert taken(5, [row(9, "queued", earlier)], now)
    assert taken(5, [row(3, "queued", later)], now)  # deferred before this one
    assert not taken(5, [row(9, "queued", later)], now)  # deferred after it
    for other in ("rate_limited", "duplicate", "failed", "cancelled", "aborted"):
        assert not taken(5, [row(3, other)], now)


def test_final_reaction_of_a_message_settled_outside_the_pipeline():
    def rows(*statuses):
        return [{"id": i, "status": s} for i, s in enumerate(statuses, start=1)]

    final = worker._final_reaction
    banana, trophy = pipeline.REACTION_FAILED, pipeline.REACTION_DONE
    assert final([], banana) == (True, banana)
    assert final([], None) == (True, None)
    for active in ("queued", "processing", "sending"):
        assert final(rows("done", active), banana) == (False, None)  # it decides
    assert final(rows("failed", "done"), banana) == (True, trophy)
    assert final(rows("done"), None) == (True, trophy)
    assert final(rows("failed"), None) == (True, banana)
    assert final(rows("failed"), banana) == (True, banana)
    refusals = rows("rate_limited", "duplicate", "cancelled", "aborted")
    assert final(refusals, None) == (True, None)
    assert final(refusals, banana) == (True, banana)


# ---------------------------------------------------------------------------
# QUEUE-2: a restart (or a crashed job) that gives up is a failure
# ---------------------------------------------------------------------------
def test_three_interrupted_attempts_end_with_the_banana_and_a_reply(env, monkeypatch):
    monkeypatch.setattr(config, "WORKER_RETRY_BACKOFF_SECONDS", 0.05)
    hanging = hang_on(monkeypatch, URL)

    async def scenario():
        pool = await started_pool()
        first = await pool.submit(77, URL, provider=match(), original_message_id=5)
        await wait_until(lambda: len(hanging) == 1)
        await crash(pool)
        for attempt in (2, 3):  # killed again during each retry
            pool = await started_pool()
            await wait_until(lambda n=attempt: len(hanging) == n, timeout=10)
            await crash(pool)
        pool = await started_pool()  # the start that gives up
        try:
            await wait_until(lambda: len(env.tg.texts()) == 1)
        finally:
            await pool.stop()
        return first

    first = run(scenario())
    row = db.get_request(first.request_id)
    assert (row["status"], row["attempts"], row["error_code"]) == (
        "failed",
        3,
        "interrupted",
    )
    assert reactions_on(env, 77, 5)[-1] == pipeline.REACTION_FAILED
    assert None not in reactions_on(env, 77, 5)  # no longer just un-reacted
    [(_, chat_id, args, kwargs)] = env.tg.of("send_message")
    assert (chat_id, args[0]) == (77, messages.failure("interrupted"))
    assert kwargs["reply_to_message_id"] == 5


def test_interrupted_failure_in_a_group_reacts_without_text(env):
    request_id = new_request(chat_id=GROUP, chat_type="supergroup", message_id=4)
    claim(request_id)
    force(request_id, attempts=3)

    async def scenario():
        pool = await started_pool()
        try:
            await wait_until(lambda: env.tg.of("set_message_reaction"))
            await asyncio.sleep(0.1)
        finally:
            await pool.stop()

    run(scenario())
    assert reactions_on(env, GROUP, 4) == [pipeline.REACTION_FAILED]
    assert env.tg.of("send_message") == []


def test_refused_banana_removes_the_eyes_and_explains(env):
    env.tg.reactions_ok = False
    request_id = new_request(chat_id=GROUP, chat_type="supergroup", message_id=4)
    claim(request_id)
    force(request_id, attempts=3)

    async def scenario():
        pool = await started_pool()
        try:
            await wait_until(lambda: env.tg.texts())
        finally:
            await pool.stop()

    run(scenario())
    assert reactions_on(env, GROUP, 4) == [pipeline.REACTION_FAILED, None]
    assert env.tg.texts() == [messages.failure("interrupted")]


def test_interrupted_request_next_to_a_delivered_one_keeps_the_trophy(env):
    delivered = new_request(url=URL, message_id=4)
    claim(delivered)
    db.mark_done(delivered)
    request_id = new_request(url=URL2, message_id=4)
    claim(request_id)
    force(request_id, attempts=3)

    async def scenario():
        pool = await started_pool()
        try:
            await wait_until(lambda: env.tg.texts())
        finally:
            await pool.stop()

    run(scenario())
    # one link of the message was delivered: 🏆, not 🍌 (the claim of the
    # other one had replaced it with 👀)
    assert reactions_on(env, 42, 4) == [pipeline.REACTION_DONE]
    assert env.tg.texts() == [messages.failure("interrupted")]


def test_crashed_job_out_of_attempts_gets_the_banana(env, monkeypatch, caplog):
    monkeypatch.setattr(worker, "SETTLE_RETRY_SECONDS", 0.05)

    async def broken(token, row, state):
        raise RuntimeError("a bug")

    monkeypatch.setattr(pipeline, "process", broken)
    request_id = new_request(message_id=6)
    force(request_id, attempts=2)  # this claim is the last attempt

    async def scenario():
        pool = await started_pool()
        try:
            await wait_until(lambda: env.tg.texts())
        finally:
            await pool.stop()

    with caplog.at_level(logging.ERROR, logger="src.worker"):
        run(scenario())
    row = db.get_request(request_id)
    assert (row["status"], row["error_code"]) == ("failed", "interrupted")
    assert reactions_on(env, 42, 6) == [pipeline.REACTION_FAILED]
    assert env.tg.texts() == [messages.failure("interrupted")]
    # the crash log line says which version crashed
    [line] = [r.getMessage() for r in caplog.records if "job crashed" in r.getMessage()]
    assert line == f"Request {request_id}: job crashed (version {src.__version__})"


# ---------------------------------------------------------------------------
# QUEUE-3: a crash loop only burns the attempts of the request that causes it
# ---------------------------------------------------------------------------
def test_crash_loop_only_fails_the_request_that_crashes_the_bot(env, monkeypatch):
    monkeypatch.setattr(config, "WORKER_RETRY_BACKOFF_SECONDS", 0.1)
    # A (private chat 77) crashes the process every time it runs; B (group
    # -100555) is innocent. Both were running when the first crash came.
    poison = new_request(chat_id=77, url=URL, message_id=1)
    innocent = new_request(
        chat_id=-100555, url=URL2, chat_type="supergroup", message_id=2
    )
    claim(poison)
    claim(innocent)
    hanging = hang_on(monkeypatch, URL)

    async def scenario():
        # 2nd process: both are suspects and run one at a time, the oldest first
        pool = await started_pool(workers=2)
        await wait_until(lambda: hanging == [poison])
        await asyncio.sleep(0.3)  # B is due, but must wait
        assert db.get_request(innocent)["status"] == "queued"
        assert db.get_request(innocent)["attempts"] == 1
        await crash(pool)
        # 3rd process: only A was running, so only A is a suspect
        pool = await started_pool(workers=2)
        await wait_until(lambda: hanging == [poison, poison], timeout=10)
        await crash(pool)
        # 4th process: A used its attempts; B is (or was already) delivered
        pool = await started_pool(workers=2)
        try:
            await wait_until(lambda: status(innocent) == "done", timeout=10)
            await wait_until(lambda: env.tg.texts())
        finally:
            await pool.stop()

    run(scenario())
    row = db.get_request(poison)
    assert (row["status"], row["attempts"], row["error_code"]) == (
        "failed",
        3,
        "interrupted",
    )
    row = db.get_request(innocent)
    assert (row["status"], row["attempts"]) == ("done", 2)
    assert [call[1] for call in env.tg.uploads()] == [-100555]
    assert reactions_on(env, 77, 1)[-1] == pipeline.REACTION_FAILED
    assert env.tg.texts() == [messages.failure("interrupted")]


def test_a_suspect_runs_alone_and_stops_being_one(env, monkeypatch):
    monkeypatch.setattr(config, "WORKER_RETRY_BACKOFF_SECONDS", 0)  # due at once
    suspect = new_request(chat_id=42, url=URL, message_id=1)
    claim(suspect)  # running when the last process died
    normal = new_request(chat_id=43, url=URL2, message_id=1)

    async def scenario():
        env.site.gate = asyncio.Event()
        pool = await started_pool(workers=2)
        try:
            await wait_until(lambda: len(env.site.downloads) == 1)
            running = [job.state.request_id for job in pool._jobs.values()]
            suspects = pool.status_payload()["suspects"]
            await asyncio.sleep(0.3)  # a slot is free and the other row is due
            alone = [job.state.request_id for job in pool._jobs.values()]
            normal_status = status(normal)
            env.site.gate.set()
            await wait_until(lambda: status(normal) == "done")
            return running, suspects, alone, normal_status, pool
        finally:
            await pool.stop()

    running, suspects, alone, normal_status, pool = run(scenario())
    assert running == alone == [suspect]
    assert suspects == [suspect]
    assert normal_status == "queued"  # nothing else while the suspect runs
    assert status(suspect) == "done"
    assert pool._suspects == set()  # its job finished: a normal request again


# ---------------------------------------------------------------------------
# QUEUE-4: requests that leave the queue without being processed
# ---------------------------------------------------------------------------
def test_gui_cancellation_of_a_retry_deferred_row_clears_the_eyes(env):
    env.site.fetch_errors.append(
        downloader.DownloadError("HTTP Error 503: Service Unavailable", retryable=True)
    )

    async def scenario():
        pool = await started_pool()
        try:
            result = await pool.submit(77, URL, provider=match(), original_message_id=3)
            await wait_until(
                lambda: db.get_request(result.request_id)["not_before"] is not None
                and status(result.request_id) == "queued"
            )
            assert reactions_on(env, 77, 3) == [pipeline.REACTION_WORKING]
            cancelled = await asyncio.to_thread(
                cancel_from_another_process, result.request_id
            )
            assert cancelled == f"[{result.request_id}]"
            started = time.monotonic()
            await wait_until(lambda: env.tg.texts())
            waited = time.monotonic() - started
            await wait_until(lambda: None in reactions_on(env, 77, 3))
            return result, waited
        finally:
            await pool.stop()

    result, waited = run(scenario())
    assert status(result.request_id) == "cancelled"
    assert reactions_on(env, 77, 3) == [pipeline.REACTION_WORKING, None]
    [(_, chat_id, args, kwargs)] = env.tg.of("send_message")
    assert (chat_id, args[0]) == (77, messages.failure("cancelled"))
    assert kwargs["reply_to_message_id"] == 3
    assert waited < 5  # one WORKER_POLL_SECONDS (0.05 s here) plus the calls


def test_cancellation_in_a_group_only_removes_the_reaction(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ((1, 60),))
    monkeypatch.setattr(config, "RATE_LIMIT_MAX_DEFER_SECONDS", 120)

    async def scenario():
        env.site.gate = asyncio.Event()
        pool = await started_pool()
        try:
            kwargs = {"chat_type": "supergroup"}
            await pool.submit(GROUP, URL, provider=match(), original_message_id=1)
            deferred = await pool.submit(
                GROUP, URL2, provider=match(URL2), original_message_id=2, **kwargs
            )
            await wait_until(lambda: reactions_on(env, GROUP, 2))
            assert db.cancel_requests([deferred.request_id], actor="admin")
            await wait_until(lambda: len(reactions_on(env, GROUP, 2)) == 2)
            env.site.gate.set()
            return deferred
        finally:
            await pool.stop()

    deferred = run(scenario())
    assert deferred.status == SubmitStatus.DEFERRED
    assert reactions_on(env, GROUP, 2) == [pipeline.REACTION_WORKING, None]
    assert env.tg.of("send_message") == []


def test_cancellation_next_to_a_delivered_link_shows_the_trophy(env):
    delivered = new_request(url=URL, message_id=8)
    claim(delivered)
    db.mark_done(delivered)
    waiting = new_request(url=URL2, message_id=8)
    force(waiting, not_before=db.iso_from_ts(time.time() + 600), attempts=1)

    async def scenario():
        pool = await started_pool()
        try:
            db.cancel_requests([waiting], actor="admin")
            await wait_until(lambda: env.tg.texts())
        finally:
            await pool.stop()

    run(scenario())
    assert reactions_on(env, 42, 8) == [pipeline.REACTION_DONE]
    assert env.tg.texts() == [messages.failure("cancelled")]


def test_cancellation_next_to_a_running_link_keeps_its_eyes(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ())

    async def scenario():
        env.site.gate = asyncio.Event()
        pool = await started_pool(workers=1)
        try:
            running = await pool.submit(
                42, URL, provider=match(), original_message_id=9
            )
            queued = await pool.submit(
                42, URL2, provider=match(URL2), original_message_id=9
            )
            await wait_until(lambda: len(env.site.downloads) == 1)
            db.cancel_requests([queued.request_id], actor="admin")
            await wait_until(lambda: env.tg.texts())
            reactions = reactions_on(env, 42, 9)
            env.site.gate.set()
            await wait_until(lambda: status(running.request_id) == "done")
            return reactions
        finally:
            await pool.stop()

    reactions = run(scenario())
    assert reactions == [pipeline.REACTION_WORKING]  # untouched while it works
    assert env.tg.texts() == [messages.failure("cancelled")]


def test_cancellations_before_the_start_are_not_replayed(env):
    old = new_request(message_id=3)
    db.cancel_requests([old], actor="admin")

    async def scenario():
        pool = await started_pool()
        try:
            await asyncio.sleep(0.3)
        finally:
            await pool.stop()

    run(scenario())
    assert env.tg.calls == []


def test_unprocessed_endings_follow_a_cursor(env):
    first = new_request(url=URL, message_id=1)
    second = new_request(url=URL2, message_id=2)
    claimed = new_request(url=URL3, message_id=3)
    claim(claimed)
    start = db.latest_event_id()
    assert db.unprocessed_endings_after(start) == (start, [])
    db.cancel_requests([first, second], actor="admin")
    db.recover_interrupted(rehydrate=False, max_attempts=3)  # processing -> aborted
    cursor, rows = db.unprocessed_endings_after(start)
    assert cursor == db.latest_event_id()
    assert [row["id"] for row in rows] == [first, second]  # only queued -> ...
    assert {row["status"] for row in rows} == {"cancelled"}
    assert db.unprocessed_endings_after(cursor) == (cursor, [])
    # rows are read as they are now: a requeue after the cancel shows
    db.requeue_requests([first])
    assert db.unprocessed_endings_after(start)[1][0]["status"] == "queued"
    # a page stops at its last event
    cursor, rows = db.unprocessed_endings_after(start, limit=1)
    assert [row["id"] for row in rows] == [first]
    assert db.unprocessed_endings_after(cursor, limit=1)[1][0]["id"] == second
    # a log that restarted below the cursor resets it
    assert db.unprocessed_endings_after(10**9) == (db.latest_event_id(), [])


# ---------------------------------------------------------------------------
# QUEUE-5: failures the user cannot avoid give the quota back
# ---------------------------------------------------------------------------
def test_login_walls_do_not_use_up_the_rate_limit(env, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMITS", ((2, 3600),))
    for _ in range(2):
        env.site.fetch_errors.append(downloader.AuthRequired("login required"))

    async def scenario():
        pool = await started_pool()
        try:
            results = []
            for message_id, url in enumerate((URL, URL2), start=1):
                result = await pool.submit(
                    42, url, provider=match(url), original_message_id=message_id
                )
                await wait_until(lambda r=result: status(r.request_id) == "failed")
                results.append(result)
            third = await pool.submit(
                42, URL3, provider=match(URL3), original_message_id=3
            )
            await wait_until(lambda: status(third.request_id) == "done")
            return results, third
        finally:
            await pool.stop()

    results, third = run(scenario())
    assert {db.get_request(r.request_id)["error_code"] for r in results} == {
        "auth_required"
    }
    assert third.status == SubmitStatus.QUEUED  # was: rate_limited for 1 hour


def test_only_avoidable_failures_count_for_the_quota(env):
    since = db.iso_from_ts(time.time() - 3600)
    counted = {}
    codes = (*db.QUOTA_EXEMPT_ERROR_CODES, None, "unsupported", "too_long", "too_large")
    codes += ("live", "no_media", "unavailable", "blocked", "geo_blocked")
    for index, code in enumerate(codes):
        chat_id = 1000 + index
        request_id = new_request(chat_id=chat_id)
        claim(request_id)
        db.mark_failed(request_id, error_code=code, error_message="x")
        counted[code] = len(db.accepted_times(chat_id, since))
    for code in db.QUOTA_EXEMPT_ERROR_CODES:
        assert counted[code] == 0, code
    for code in codes[len(db.QUOTA_EXEMPT_ERROR_CODES) :]:
        assert counted[code] == 1, code
    # the exemption is only for failures: a done row with a stale code counts
    done = new_request(chat_id=2000)
    claim(done)
    db.mark_done(done)
    force(done, error_code="auth_required")
    assert len(db.accepted_times(2000, since)) == 1


def _failed(chat_id, code, *, slot_ago):
    request_id = new_request(chat_id=chat_id)
    claim(request_id)
    db.mark_failed(request_id, error_code=code, error_message="x")
    force(request_id, slot_at=db.iso_from_ts(time.time() - slot_ago))
    return request_id


def test_failures_a_user_can_provoke_are_exempt_only_a_few_times(env):
    # SEC-1: a private post (auth_required) resent over and over must not give
    # unlimited free extractions: the 4th auth_required of the hour counts.
    from src.ratelimit import Outcome, RateLimiter

    limiter = RateLimiter(limits=[(2, 3600)], max_pending=3)
    decisions = []
    for index in range(50):
        _failed(42, "auth_required", slot_ago=600 - index)
        decisions.append(limiter.check(42).outcome)
    cap = db.QUOTA_CAPPED_EXEMPTIONS
    assert decisions[: cap + 1] == [Outcome.ACCEPT] * (cap + 1)
    assert Outcome.ACCEPT not in decisions[cap + 1 :]
    since = db.iso_from_ts(time.time() - 3600)
    assert len(db.accepted_times(42, since)) == 50 - cap
    # the same holds for timeouts, and both codes share the cap
    for index in range(cap):
        _failed(43, "timeout" if index % 2 else "auth_required", slot_ago=900)
    assert db.accepted_times(43, since) == []
    _failed(43, "timeout", slot_ago=800)
    assert len(db.accepted_times(43, since)) == 1
    # the bot's own failures stay exempt however many there are
    for _ in range(10):
        _failed(44, "send_failed", slot_ago=700)
        _failed(44, "interrupted", slot_ago=700)
    assert db.accepted_times(44, since) == []


def test_capped_exemptions_come_back_after_their_window(env):
    window = db.QUOTA_CAPPED_EXEMPTION_WINDOW
    cap = db.QUOTA_CAPPED_EXEMPTIONS
    for _ in range(cap + 1):
        _failed(42, "auth_required", slot_ago=window + 600)  # an hour earlier
    for _ in range(cap):
        _failed(42, "auth_required", slot_ago=300)
    # the old ones are out of their window: the recent ones are free again
    assert db.accepted_times(42, db.iso_from_ts(time.time() - 3600)) == []
    # a wider scan sees the 4th old one counted, and the exemptions granted
    # before the window are known (the hour before it is read too)
    wide = db.accepted_times(42, db.iso_from_ts(time.time() - window - 900))
    assert len(wide) == 1
    narrow = db.accepted_times(42, db.iso_from_ts(time.time() - window - 590))
    assert narrow == []


def test_quota_query_still_reads_only_the_window(env, monkeypatch):
    request_id = new_request(chat_id=7)
    claim(request_id)
    db.mark_failed(request_id, error_code="auth_required")
    statements = []
    configure = db._configure

    def traced(conn):
        configure(conn)
        conn.set_trace_callback(statements.append)  # SQL with values inlined

    monkeypatch.setattr(db, "_configure", traced)
    db.accepted_times(7, db.iso_from_ts(time.time() - 3600))
    monkeypatch.setattr(db, "_configure", configure)
    [sql] = [s for s in statements if s.lstrip().upper().startswith("SELECT")]
    with db.connect() as conn:
        plan = [row[3] for row in conn.execute(f"EXPLAIN QUERY PLAN {sql}")]
    assert any(
        "USING INDEX idx_requests_chat_status_slot (chat_id=? AND status=? AND slot_at>?)"
        in line
        for line in plan
    ), plan
    assert not any(line.startswith("SCAN requests") for line in plan), plan


# ---------------------------------------------------------------------------
# OPS-4 / QUEUE-8: metrics per site
# ---------------------------------------------------------------------------
def test_metrics_are_split_by_site(env):
    def counts():
        return {
            site: (
                metric("links_received_total", site=site),
                metric("links_accepted_total", outcome="queued", site=site),
                metric("processed_links_total", outcome="done", site=site),
            )
            for site in ("instagram", "tiktok")
        }

    before = counts()

    async def scenario():
        pool = await started_pool()
        try:
            reel = await pool.submit(42, URL, provider=match(), original_message_id=1)
            video = await pool.submit(
                43, TIKTOK, provider=tiktok_match(), original_message_id=1
            )
            await wait_until(
                lambda: status(reel.request_id) == status(video.request_id) == "done"
            )
            await wait_until(lambda: pool.running == 0)
        finally:
            await pool.stop()

    run(scenario())
    after = counts()
    for site in ("instagram", "tiktok"):
        assert after[site] == tuple(b + 1 for b in before[site]), site
    body, _ = metrics.render()
    text = body.decode()
    for site in ("instagram", "tiktok"):
        assert (
            f'telegram_downloader_processed_links_total{{outcome="done",site="{site}"}}'
            in text
        )


def test_failure_metrics_carry_the_site(env):
    env.site.fetch_errors.append(downloader.AuthRequired("login required"))
    before = metric("downloads_failed_total", code="auth_required", site="tiktok")

    async def scenario():
        pool = await started_pool()
        try:
            result = await pool.submit(
                43, TIKTOK, provider=tiktok_match(), original_message_id=1
            )
            await wait_until(lambda: status(result.request_id) == "failed")
            await wait_until(lambda: pool.running == 0)
        finally:
            await pool.stop()

    run(scenario())
    after = metric("downloads_failed_total", code="auth_required", site="tiktok")
    assert after == before + 1


# ---------------------------------------------------------------------------
# OPS-2: the heartbeat carries the bot's own settings and warnings
# ---------------------------------------------------------------------------
def test_heartbeat_publishes_the_bot_settings_and_warnings(env, monkeypatch):
    missing = str(env.tmp / "only-in-the-bot" / "cookies.txt")
    monkeypatch.setattr(config, "YTDLP_COOKIES_PATH", missing, raising=False)
    real_summary = config.summary
    calls = []

    def summary():
        calls.append(1)
        return real_summary()

    monkeypatch.setattr(config, "summary", summary)

    async def scenario():
        pool = worker.WorkerPool(TOKEN, mode="webhook")
        pool.bot_info = {
            "id": 1,
            "is_bot": True,
            "username": "t_bot",
            "can_read_all_group_messages": False,
        }
        await pool.start()
        try:
            await wait_until(lambda: db.get_worker_status() is not None)
            await asyncio.sleep(0.3)  # several heartbeats
            return db.get_worker_status()
        finally:
            await pool.stop()

    payload = run(scenario())
    bot = payload["bot"]
    assert set(bot) == {
        "username",
        "can_read_all_group_messages",
        "settings",
        "warnings",
    }
    assert bot["username"] == "t_bot"
    assert bot["can_read_all_group_messages"] is False
    assert bot["settings"] == json.loads(json.dumps(real_summary()))
    assert bot["settings"]["cookies_configured"] is True
    assert f"YTDLP_COOKIES_PATH={missing!r} does not exist" in bot["warnings"]
    assert all(isinstance(item, str) for item in bot["warnings"])
    assert len(calls) == 1  # computed once at start, not at every heartbeat


def test_bot_status_without_get_me_is_unknown(env, monkeypatch):
    monkeypatch.setattr(config, "YTDLP_PROXY", "socks5://proxy:1080", raising=False)
    pool = worker.WorkerPool(TOKEN)
    bot = pool.status_payload()["bot"]
    assert bot["username"] is None
    assert bot["can_read_all_group_messages"] is None
    assert any("YTDLP_PROXY" in item for item in bot["warnings"])
    pool.bot_info = {"username": "", "can_read_all_group_messages": "yes"}
    bot = pool.bot_status()
    assert (bot["username"], bot["can_read_all_group_messages"]) == (None, None)
    pool.bot_info = {"username": "t_bot", "can_read_all_group_messages": True}
    assert pool.bot_status()["can_read_all_group_messages"] is True


# ---------------------------------------------------------------------------
# CONSOLE-9: the "deferred" pseudo-status
# ---------------------------------------------------------------------------
def test_deferred_pseudo_status_lists_only_deferred_rows(env):
    deferred = new_request(url=URL, not_before=db.iso_from_ts(time.time() + 600))
    due = new_request(url=URL2)
    overdue = new_request(url=URL3, not_before=db.iso_from_ts(time.time() - 600))
    failed = new_request(url=URL4, status="failed", error_code="failed")
    assert [r["id"] for r in db.list_requests(status=["deferred"])] == [deferred]
    assert db.count_requests(status=["deferred"]) == 1
    assert db.count_requests(status="deferred") == 1
    # "queued" keeps meaning every queued row; items are OR-ed
    assert db.count_requests(status=["queued"]) == 3
    assert {r["id"] for r in db.list_requests(status=["deferred", "failed"])} == {
        deferred,
        failed,
    }
    assert db.count_requests(status=["deferred"], chat_id=43) == 0
    assert {due, overdue}.isdisjoint(
        r["id"] for r in db.list_requests(status="deferred")
    )
    assert db.count_requests(status=[]) == 0
