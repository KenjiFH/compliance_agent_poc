"""Idempotency tests against a REAL Redis (SET NX EX), not the in-memory fallback.

Skipped unless TEST_REDIS_URL is set, e.g.:

    docker run --rm -d -p 6379:6379 redis:7
    TEST_REDIS_URL=redis://localhost:6379/15 pytest tests/test_dedup_redis.py -v

Every test uses its own random key prefix, so it never touches real `slack:file:*` keys
and cleans up after itself. Use a throwaway Redis, not the production cache.
"""
import multiprocessing
import os
import threading
import time
import uuid

import pytest

import dedup

URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not URL, reason="set TEST_REDIS_URL to run against a real Redis")


@pytest.fixture(autouse=True)
def real_redis(monkeypatch):
    prefix = f"test:{uuid.uuid4().hex}:"
    monkeypatch.setenv("REDIS_URL", URL)
    monkeypatch.setattr(dedup, "_client", None)   # force a fresh client built from REDIS_URL
    monkeypatch.setattr(dedup, "PREFIX", prefix)
    dedup._local.clear()
    r = dedup._redis()
    r.ping()                                      # fail loudly if Redis is unreachable
    yield r
    for k in r.scan_iter(prefix + "*"):
        r.delete(k)
    dedup._local.clear()


def _proof_redis_was_used():
    # If Redis had failed, claim() would silently fall back to the local dict and a race
    # test would still pass for the wrong reason. An empty local dict rules that out.
    assert dedup._local == {}


def test_20_threads_one_winner(real_redis):
    results = []
    barrier = threading.Barrier(20)

    def worker():
        barrier.wait()
        results.append(dedup.claim("RACE"))

    threads = [threading.Thread(target=worker) for _ in range(20)]
    [t.start() for t in threads]
    [t.join() for t in threads]

    assert results.count(True) == 1
    assert results.count(False) == 19
    _proof_redis_was_used()
    key = dedup.PREFIX + "RACE"
    assert real_redis.get(key) == "processing"
    assert 0 < real_redis.ttl(key) <= dedup.PROCESSING_TTL


def _claim_in_child(barrier, queue, prefix, url):
    os.environ["REDIS_URL"] = url
    dedup.PREFIX = prefix
    dedup._client = None                           # each process builds its own connection
    barrier.wait()
    queue.put(dedup.claim("RACE"))


def test_20_processes_one_winner(real_redis):
    """Closest local stand-in for 20 replicas: no shared memory, no shared lock, only Redis."""
    ctx = multiprocessing.get_context("fork")
    barrier, queue = ctx.Barrier(20), ctx.Queue()
    dedup._client = None                           # don't let children inherit a live socket
    procs = [ctx.Process(target=_claim_in_child, args=(barrier, queue, dedup.PREFIX, URL))
             for _ in range(20)]
    [p.start() for p in procs]
    results = [queue.get(timeout=30) for _ in procs]
    [p.join() for p in procs]

    assert results.count(True) == 1
    assert results.count(False) == 19


def test_failed_claim_does_not_extend_ttl(real_redis):
    key = dedup.PREFIX + "F1"
    assert dedup.claim("F1") is True
    real_redis.expire(key, 100)                    # shorten so any reset to 900 is visible
    assert dedup.claim("F1") is False
    assert real_redis.ttl(key) <= 100


def test_claim_expires_after_ex(monkeypatch, real_redis):
    monkeypatch.setattr(dedup, "PROCESSING_TTL", 1)
    assert dedup.claim("F1") is True
    assert dedup.claim("F1") is False
    time.sleep(1.5)                                # let the real EX elapse
    assert dedup.claim("F1") is True               # crashed worker's claim freed itself


def test_mark_done_overwrites_and_resets_ttl(real_redis):
    key = dedup.PREFIX + "F1"
    assert dedup.claim("F1") is True
    dedup.mark_done("F1")
    assert real_redis.get(key) == "done"
    assert dedup.DONE_TTL - 5 <= real_redis.ttl(key) <= dedup.DONE_TTL
    assert dedup.claim("F1") is False


def test_release_deletes_key(real_redis):
    assert dedup.claim("F1") is True
    dedup.release("F1")
    assert real_redis.exists(dedup.PREFIX + "F1") == 0
    assert dedup.claim("F1") is True