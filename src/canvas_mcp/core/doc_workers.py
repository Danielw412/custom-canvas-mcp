"""Run untrusted-document work in isolated, killable worker processes.

File content is chosen by whoever uploaded it, and parsing it means native
code (PDFium, image codecs, ONNX Runtime). A thread cannot be stopped once it
is stuck in native code, and a crash there would take the whole server down,
so by default every parse, render and OCR job runs in a small pool of separate
processes (``DOCUMENT_WORKERS``, default 2):

- each job has a wall-clock limit (``DOCUMENT_JOB_TIMEOUT_SEC``); a job that
  overruns, or a worker that dies, has the pool killed and rebuilt, and the
  caller gets an error instead of a hung request;
- on POSIX, workers run at lower CPU priority and with an address-space limit
  (``DOCUMENT_WORKER_MEMORY_MB``, default 4096; 0 turns it off). This caps
  *virtual* memory, which ONNX Runtime reserves generously (OCR of two pages
  peaks near 800 MB resident but fails under a 2 GB address-space cap); bound
  resident memory with the service manager instead (systemd ``MemoryMax``);
- workers start with ``spawn`` (no inherited sockets, locks or caller
  context) and drop secret-looking environment variables before they do any
  work, so a compromised parser has no Canvas token, access key or server
  secret to read;
- at most ``DOCUMENT_WORKERS * 8`` jobs may be queued or running; past that
  callers are told the server is busy.

``DOCUMENT_ISOLATION=thread`` runs jobs in worker threads instead (for
debugging, or where process creation is unavailable). PDFium calls are
serialized in both modes because PDFium is not thread-safe.
"""

from __future__ import annotations

import asyncio
import atexit
import multiprocessing
import os
import signal
import threading
import time
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, TypeVar

from .config import get_config
from .logging import log_warning

T = TypeVar("T")

_SECRET_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "KEY", "CREDENTIAL")
_SAFE_PREFIXES = ("OCR_", "DOCUMENT_", "RENDER_", "SEARCH_")

_pool: ProcessPoolExecutor | None = None
_pool_size = 0
_pool_lock = threading.Lock()
_inflight = 0
_inflight_lock = threading.Lock()


class WorkerError(RuntimeError):
    """A document job could not finish (timeout, crash, or server busy)."""


def _worker_init() -> None:
    """Runs first in every worker process."""
    for name in list(os.environ):
        upper = name.upper()
        if upper.startswith(_SAFE_PREFIXES):
            continue
        if any(marker in upper for marker in _SECRET_MARKERS):
            os.environ.pop(name, None)
    try:
        os.nice(5)
    except (AttributeError, OSError):
        pass
    try:
        limit_mb = int(os.environ.get("DOCUMENT_WORKER_MEMORY_MB", "4096") or 0)
    except ValueError:
        limit_mb = 4096
    if limit_mb > 0:
        try:
            import resource

            limit = limit_mb * 1024 * 1024
            resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        except (ImportError, ValueError, OSError):
            pass


def _isolation() -> str:
    mode = os.environ.get("DOCUMENT_ISOLATION", "process").strip().lower()
    return "thread" if mode == "thread" else "process"


def _get_pool() -> ProcessPoolExecutor:
    global _pool, _pool_size
    wanted = get_config().document_workers
    with _pool_lock:
        if _pool is not None and _pool_size != wanted:
            _discard(_pool)
            _pool = None
        if _pool is None:
            _pool = ProcessPoolExecutor(
                max_workers=wanted,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_worker_init,
                max_tasks_per_child=200,
            )
            _pool_size = wanted
        return _pool


def _descendants(pid: int) -> list[int]:
    """Child processes of ``pid`` (Linux /proc; empty elsewhere)."""
    found: list[int] = []
    pending = [pid]
    while pending:
        current = pending.pop()
        try:
            tasks = os.listdir(f"/proc/{current}/task")
        except OSError:
            continue
        for task in tasks:
            try:
                with open(f"/proc/{current}/task/{task}/children", encoding="ascii") as handle:
                    children = [int(child) for child in handle.read().split()]
            except (OSError, ValueError):
                continue
            found.extend(children)
            pending.extend(children)
    return found


def _discard(pool: ProcessPoolExecutor) -> None:
    """Stop a pool and kill its workers and their children. Idempotent."""
    processes = list((getattr(pool, "_processes", None) or {}).values())
    pids = []
    for process in processes:
        pid = getattr(process, "pid", None)
        if pid:
            pids.extend(_descendants(pid))
    try:
        pool.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass
    for process in processes:
        try:
            process.kill()
        except Exception:
            pass
    for pid in pids:  # e.g. a tesseract run the killed worker had started
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


def _reset_pool(pool: ProcessPoolExecutor) -> None:
    global _pool
    with _pool_lock:
        if _pool is pool:
            _pool = None
    _discard(pool)


def shutdown_workers() -> None:
    """Stop the worker processes (process exit, tests)."""
    global _pool
    with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        _discard(pool)


atexit.register(shutdown_workers)


_thread_executor: ThreadPoolExecutor | None = None
_thread_executor_size = 0


def _get_thread_executor() -> ThreadPoolExecutor:
    global _thread_executor, _thread_executor_size
    wanted = get_config().document_workers
    with _pool_lock:
        if _thread_executor is None or _thread_executor_size != wanted:
            _thread_executor = ThreadPoolExecutor(max_workers=wanted, thread_name_prefix="canvas-doc")
            _thread_executor_size = wanted
        return _thread_executor


def _admit() -> Callable[..., None]:
    """Take a job slot; returns the (idempotent) release for the job's future."""
    global _inflight
    limit = get_config().document_workers * 8
    with _inflight_lock:
        if _inflight >= limit:
            raise WorkerError("The server is busy processing other documents; try again shortly.")
        _inflight += 1
    released = threading.Event()

    def release(_future: Any = None) -> None:
        global _inflight
        with _inflight_lock:
            if not released.is_set():
                released.set()
                _inflight -= 1

    return release


def _observed(future: Any) -> asyncio.Future[Any]:
    """Wrap a concurrent future so a late failure after a timeout is not logged as unretrieved."""
    wrapped = asyncio.wrap_future(future)
    wrapped.add_done_callback(lambda f: f.cancelled() or f.exception())
    return wrapped


async def run_job(fn: Callable[..., T], *args: Any, timeout: float | None = None) -> T:
    """Run ``fn(*args)`` in a worker; ``fn`` must be a module-level function.

    Raises WorkerError on timeout, worker death or overload. Exceptions raised
    by ``fn`` itself propagate unchanged. The job's slot is held until the job
    really ends, and its deadline holds even if the caller is cancelled first.
    """
    config = get_config()
    deadline = float(timeout if timeout is not None else config.document_job_timeout_sec)
    release = _admit()
    submitted = False
    try:
        if _isolation() == "thread":
            thread_future = _get_thread_executor().submit(fn, *args)
            submitted = True
            thread_future.add_done_callback(release)
            try:
                return await asyncio.wait_for(asyncio.shield(_observed(thread_future)), deadline)
            except TimeoutError as exc:
                # A thread cannot be stopped; its slot stays taken until it ends.
                raise WorkerError(f"Processing took longer than {deadline:g} seconds.") from exc

        pool = _get_pool()
        try:
            job = pool.submit(fn, *args)
        except (BrokenProcessPool, RuntimeError):
            _reset_pool(pool)
            pool = _get_pool()
            job = pool.submit(fn, *args)
        submitted = True
        job.add_done_callback(release)
        started = time.monotonic()
        try:
            return await asyncio.wait_for(asyncio.shield(_observed(job)), deadline)
        except TimeoutError as exc:
            log_warning("Document job exceeded its time limit; restarting workers", limit_sec=deadline)
            _reset_pool(pool)
            raise WorkerError(
                f"Processing took longer than {deadline:g} seconds and was stopped. "
                "Try fewer pages, ocr='off', or a lower dpi."
            ) from exc
        except BrokenProcessPool as exc:
            log_warning("Document worker died; restarting workers")
            _reset_pool(pool)
            raise WorkerError(
                "The document worker stopped unexpectedly (the file may be damaged "
                "or too large to process)."
            ) from exc
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if job.cancelled() and not (task is not None and task.cancelling()):
                # Not the caller: the pool was retired (another job crashed or
                # overran) while this one was still queued.
                raise WorkerError(
                    "The document workers were restarted while this file was queued; try again."
                ) from None
            # The caller went away, but the job may still run in a worker:
            # keep its deadline so it cannot hold a worker indefinitely.
            remaining = max(0.0, deadline - (time.monotonic() - started))

            def expire() -> None:
                if not job.done():
                    log_warning("Abandoned document job overran its time limit; restarting workers")
                    _reset_pool(pool)

            asyncio.get_running_loop().call_later(remaining, expire)
            raise
    finally:
        # Once submitted, the job's own completion frees the slot.
        if not submitted:
            release()
