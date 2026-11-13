"""Integration tests for dedup against a real Redis.

Redis URL comes from TEST_REDIS_URL, then REDIS_URL, then redis://localhost:6379/15.
The tests skip if it is unreachable. Every test uses a unique file ID and deletes only
its own keys, so pointing REDIS_URL at a shared instance is safe (nothing is flushed).

  docker run -d --rm -p 6379:6379 redis:7-alpine
  pytest tests/test_dedup_integration.py
"""
import multiprocessing as mp
import os
import uuid

import pytest
import redis

N = 20


def _redis_url() -> str:
    return os.getenv("TEST_REDIS_URL") or os.getenv("REDIS_URL") or "redis://localhost:6379/15"


def _worker(url, file_id, barrier, out):
    """Runs in a separate (spawned) process with its own dedup module and Redis connection."""
    os.environ["REDIS_URL"] = url
    import dedup
    barrier.wait()   # all processes fire together
    out.put((os.getpid(), dedup.claim(file_id)))


@pytest.fixture
def url():
    u = _redis_url()
    try:
        redis.Redis.from_url(u, socket_connect_timeout=1).ping()
    except redis.RedisError:
        pytest.skip(f"no Redis reachable at {u}")
    return u


@pytest.fixture
def file_id(url):
    fid = "ITEST-" + uuid.uuid4().hex
    yield fid
    redis.Redis.from_url(url).delete("slack:file:" + fid)


def _race(url, file_id, n=N):
    ctx = mp.get_context("spawn")   # fresh interpreters: no shared memory, like separate replicas
    barrier, out = ctx.Barrier(n), ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(url, file_id, barrier, out)) for _ in range(n)]
    [p.start() for p in procs]
    results = [out.get(timeout=60) for _ in range(n)]
    [p.join(timeout=30) for p in procs]
    assert all(p.exitcode == 0 for p in procs)
    return results


def test_20_process_race_exactly_one_winner(url, file_id):
    results = _race(url, file_id)
    assert len({pid for pid, _ in results}) == N          # really 20 distinct processes
    assert [won for _, won in results].count(True) == 1
    # The key lives in Redis (not in any process's memory) with the processing TTL.
    r = redis.Redis.from_url(url, decode_responses=True)
    assert r.get("slack:file:" + file_id) == "processing"
    assert 0 < r.ttl("slack:file:" + file_id) <= 900


def test_done_file_loses_race_in_every_process(url, file_id):
    os.environ["REDIS_URL"] = url
    import dedup
    dedup._client = None
    assert dedup.claim(file_id)
    dedup.mark_done(file_id)
    assert [won for _, won in _race(url, file_id)].count(True) == 0


def test_release_then_race_has_one_new_winner(url, file_id):
    os.environ["REDIS_URL"] = url
    import dedup
    dedup._client = None
    assert dedup.claim(file_id)
    dedup.release(file_id)
    assert [won for _, won in _race(url, file_id)].count(True) == 1
