"""Isolated document workers: secrets scrubbed, overruns killed, crashes recovered."""

from __future__ import annotations

import asyncio
import os
import time

import pytest

from canvas_mcp.core import doc_workers
from canvas_mcp.core import documents as d
from canvas_mcp.core.config import reset_config


@pytest.fixture
def process_mode(monkeypatch):
    monkeypatch.setenv("DOCUMENT_ISOLATION", "process")
    monkeypatch.setenv("DOCUMENT_WORKERS", "1")
    reset_config()
    yield
    doc_workers.shutdown_workers()


def _crash() -> None:
    os._exit(3)


async def test_workers_do_not_inherit_secrets(process_mode, monkeypatch):
    monkeypatch.setenv("CANVAS_API_TOKEN", "server-token")
    monkeypatch.setenv("MCP_ACCESS_KEYS", "access-key")
    monkeypatch.setenv("SOME_SERVICE_PASSWORD", "pw")
    monkeypatch.setenv("OCR_LANGUAGE", "eng")
    doc_workers.shutdown_workers()  # new workers see the patched environment
    seen = [await doc_workers.run_job(os.getenv, name) for name in
            ("CANVAS_API_TOKEN", "MCP_ACCESS_KEYS", "SOME_SERVICE_PASSWORD", "OCR_LANGUAGE")]
    assert seen == [None, None, None, "eng"]


async def test_real_extraction_in_a_worker(process_mode):
    extraction = await d.run_document_job(d.extract_job, b"plain words", "text", None, "off", None)
    assert extraction.segments[0].text == "plain words"


async def test_errors_raised_by_the_job_propagate(process_mode):
    with pytest.raises(d.DocumentError, match="no pages to select"):
        await d.run_document_job(d.extract_job, b"plain words", "text", "9", "off", None)


async def test_overrun_is_killed_and_the_pool_recovers(process_mode):
    with pytest.raises(doc_workers.WorkerError, match="longer than 1 seconds"):
        await doc_workers.run_job(time.sleep, 30, timeout=1)
    assert await doc_workers.run_job(os.getenv, "HOME") is not None


async def test_worker_crash_is_reported_and_the_pool_recovers(process_mode):
    with pytest.raises(doc_workers.WorkerError, match="stopped unexpectedly"):
        await doc_workers.run_job(_crash)
    assert await doc_workers.run_job(os.getenv, "HOME") is not None


async def test_busy_limit(monkeypatch):
    monkeypatch.setenv("DOCUMENT_ISOLATION", "thread")
    monkeypatch.setenv("DOCUMENT_WORKERS", "1")
    reset_config()
    monkeypatch.setattr(doc_workers, "_inflight", 8)
    with pytest.raises(doc_workers.WorkerError, match="busy"):
        await doc_workers.run_job(os.getenv, "HOME")
    monkeypatch.setattr(doc_workers, "_inflight", 0)
    assert await doc_workers.run_job(os.getenv, "HOME") is not None


async def test_cancelled_caller_keeps_the_slot_and_the_deadline(process_mode):
    """A caller that goes away must not free the slot or lift the job's time limit."""
    task = asyncio.ensure_future(doc_workers.run_job(time.sleep, 30, timeout=1.5))
    await asyncio.sleep(0.8)  # dispatched and running
    assert doc_workers._inflight == 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert doc_workers._inflight == 1  # the job is still running in its worker
    for _ in range(60):  # the deadline kills it, which frees the slot
        if doc_workers._inflight == 0:
            break
        await asyncio.sleep(0.1)
    assert doc_workers._inflight == 0
    assert await doc_workers.run_job(os.getenv, "HOME") is not None


async def test_one_crash_fails_every_job_on_that_pool_and_recovers(process_mode, monkeypatch):
    monkeypatch.setenv("DOCUMENT_WORKERS", "2")
    reset_config()
    doc_workers.shutdown_workers()
    # Two workers busy, a third job queued: the crash must fail all of them
    # with WorkerError, including the queued job the retired pool cancels
    # (never a bare CancelledError that would cancel the whole request).
    results = await asyncio.gather(
        doc_workers.run_job(_crash), doc_workers.run_job(time.sleep, 5),
        doc_workers.run_job(time.sleep, 5), return_exceptions=True,
    )
    assert all(isinstance(r, doc_workers.WorkerError) for r in results), results
    assert doc_workers._inflight == 0
    assert await doc_workers.run_job(os.getenv, "HOME") is not None


def test_discarding_a_pool_twice_is_harmless(process_mode):
    pool = doc_workers._get_pool()
    doc_workers._discard(pool)
    doc_workers._discard(pool)
