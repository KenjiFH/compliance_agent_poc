"""Endpoint-level race: 20 simultaneous POSTs to /slack/events for the same upload.

Requests go through the real FastAPI app (in-process ASGI, asyncio.gather). The dedup claim
runs in the threadpool, so claims genuinely overlap. The Slack pipeline is stubbed; we count
how many times it would have been started. Runs against the in-memory fallback and, if
reachable, a real Redis (TEST_REDIS_URL / REDIS_URL / localhost:6379/15).
"""
import asyncio
import os
import uuid

import httpx
import pytest
import redis

import dedup
import main

N = 20


def _redis_url():
    return os.getenv("TEST_REDIS_URL") or os.getenv("REDIS_URL") or "redis://localhost:6379/15"


@pytest.fixture(params=["memory", "redis"])
def backend(request, monkeypatch):
    monkeypatch.setattr(dedup, "_client", None)
    dedup._local.clear()
    if request.param == "memory":
        monkeypatch.delenv("REDIS_URL", raising=False)
        yield "memory"
    else:
        url = _redis_url()
        try:
            redis.Redis.from_url(url, socket_connect_timeout=1).ping()
        except redis.RedisError:
            pytest.skip(f"no Redis reachable at {url}")
        monkeypatch.setenv("REDIS_URL", url)
        yield "redis"
    dedup._local.clear()


@pytest.fixture
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(main, "process_slack_file_background", lambda *a: calls.append(a))

    class FakeResp:
        def json(self):
            return {"file": {"url_private_download": "https://files.slack.test/x.pdf"}}

    monkeypatch.setattr(main.requests, "get", lambda *a, **k: FakeResp())
    return calls


def message_event(fid):
    return {"event": {"type": "message", "channel": "C1", "ts": "1.0",
                      "files": [{"id": fid, "url_private_download": "https://files.slack.test/x.pdf"}]}}


def file_shared_event(fid):
    return {"event": {"type": "file_shared", "file_id": fid, "channel_id": "C1", "event_ts": "1.0"}}


async def _fire(payloads):
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        rs = await asyncio.gather(*[c.post("/slack/events", json=p) for p in payloads])
    return [r.json() for r in rs], [r.status_code for r in rs]


def _check(bodies, codes, started):
    assert codes == [200] * N
    assert [b["status"] for b in bodies].count("processing") == 1
    assert [b["status"] for b in bodies].count("ignored") == N - 1
    assert len(started) == 1   # the pipeline is kicked off exactly once


def test_20_parallel_message_events(backend, started):
    fid = "EP-" + uuid.uuid4().hex
    try:
        _check(*asyncio.run(_fire([message_event(fid)] * N)), started)
    finally:
        _cleanup(fid)


def test_20_parallel_mixed_message_and_file_shared(backend, started):
    """Slack sends `message` and `file_shared` for the same upload; only one may win."""
    fid = "EP-" + uuid.uuid4().hex
    payloads = [message_event(fid) if i % 2 else file_shared_event(fid) for i in range(N)]
    try:
        _check(*asyncio.run(_fire(payloads)), started)
    finally:
        _cleanup(fid)


def test_20_parallel_distinct_files_all_processed(backend, started):
    fids = ["EP-" + uuid.uuid4().hex for _ in range(N)]
    try:
        bodies, codes = asyncio.run(_fire([message_event(f) for f in fids]))
        assert [b["status"] for b in bodies] == ["processing"] * N
        assert len(started) == N
    finally:
        [_cleanup(f) for f in fids]


def _cleanup(fid):
    if os.getenv("REDIS_URL"):
        redis.Redis.from_url(os.environ["REDIS_URL"]).delete(dedup.PREFIX + fid)
