"""Serial pipeline execution and replayable per-job progress events."""

from __future__ import annotations

import json
import secrets
from collections import deque
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from queue import Empty, Queue
from threading import Event, RLock, Thread
from typing import Any, Literal

from subja.pipeline import PipelineCancelledError, ProgressEvent

from .security import redact_data, redact_text

JobKind = Literal["run", "burn"]
JobSnapshot = dict[str, Any]
JobEvent = tuple[Literal["progress", "done"], JobSnapshot]
ProgressCallback = Callable[[ProgressEvent], None]
JobRunner = Callable[[ProgressCallback, Event], dict[str, Any]]
_TERMINAL = {"completed", "failed", "cancelled"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _Job:
    snapshot: JobSnapshot
    cancel_event: Event = field(default_factory=Event)
    history: deque[JobEvent] = field(default_factory=lambda: deque(maxlen=128))
    subscribers: set[Queue[JobEvent | None]] = field(default_factory=set)


class JobManager:
    def __init__(self):
        self._lock = RLock()
        self._jobs: dict[str, _Job] = {}
        self._queue: Queue[tuple[_Job, JobRunner, Callable[[str], str]] | None] = Queue()
        self._shutdown = Event()
        self._worker = Thread(target=self._work, name="subja-web-jobs", daemon=True)
        self._worker.start()

    def _publish(self, job: _Job, kind: Literal["progress", "done"]) -> None:
        event = kind, deepcopy(job.snapshot)
        job.history.append(event)
        for subscriber in job.subscribers:
            subscriber.put_nowait(event)

    def _progress(self, job: _Job, clean_text: Callable[[str], str], event: ProgressEvent) -> None:
        with self._lock:
            if job.snapshot["status"] != "running":
                return
            job.snapshot.update(
                stage=redact_text(clean_text(event.stage)), current=event.current, total=event.total,
                cache_hit=event.cache_hit, message=redact_text(clean_text(event.message)),
            )
            self._publish(job, "progress")

    def submit(
        self, kind: JobKind, target: str, runner: JobRunner, *, clean_text: Callable[[str], str] = redact_text,
    ) -> JobSnapshot:
        with self._lock:
            if self._shutdown.is_set():
                raise RuntimeError("Job manager is shutting down.")
            job_id = secrets.token_hex(8)
            job = _Job({
                "job_id": job_id, "kind": kind, "status": "queued", "target": redact_text(target),
                "created_at": _now(), "started_at": None, "finished_at": None, "stage": None,
                "current": 0, "total": 0, "cache_hit": False, "message": "",
                "result": None, "error": None,
            })
            self._jobs[job_id] = job
            self._publish(job, "progress")
            self._queue.put_nowait((job, runner, clean_text))
            return deepcopy(job.snapshot)

    def _work(self) -> None:
        while (item := self._queue.get()) is not None:
            job, runner, clean_text = item
            with self._lock:
                if job.snapshot["status"] != "queued":
                    continue
                job.snapshot.update(status="running", started_at=_now())
                self._publish(job, "progress")

            try:
                result = redact_data(runner(partial(self._progress, job, clean_text), job.cancel_event))
            except PipelineCancelledError:
                updates = {"status": "cancelled", "message": "Job cancelled."}
            except Exception as exc:
                updates = {"status": "failed", "error": redact_text(clean_text(str(exc)))}
            else:
                updates = {"status": "completed", "result": result}
            with self._lock:
                job.snapshot.update(updates, finished_at=_now())
                self._publish(job, "done")

    def _cancel(self, job: _Job) -> None:
        if job.snapshot["status"] == "queued":
            job.snapshot.update(status="cancelled", message="Job cancelled.", finished_at=_now())
            self._publish(job, "done")
        elif job.snapshot["status"] == "running":
            job.cancel_event.set()

    def cancel(self, job_id: str) -> JobSnapshot | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return None
            self._cancel(job)
            return deepcopy(job.snapshot)

    def list_jobs(self) -> list[JobSnapshot]:
        with self._lock:
            return [deepcopy(job.snapshot) for job in reversed(self._jobs.values())]

    def get_job(self, job_id: str) -> JobSnapshot | None:
        with self._lock:
            job = self._jobs.get(job_id)
            return deepcopy(job.snapshot) if job is not None else None

    def iter_events(self, job_id: str) -> Iterator[str]:
        with self._lock:
            job = self._jobs[job_id]
            history = list(job.history)
            subscriber = None
            if job.snapshot["status"] not in _TERMINAL and not self._shutdown.is_set():
                subscriber = Queue()
                job.subscribers.add(subscriber)

        def frame(event: JobEvent) -> str:
            kind, snapshot = event
            return f"event: {kind}\ndata: {json.dumps(redact_data(snapshot), ensure_ascii=False)}\n\n"

        try:
            for event in history:
                yield frame(event)
            if subscriber is None:
                return
            while True:
                try:
                    event = subscriber.get(timeout=0.2)
                except Empty:
                    if self._shutdown.is_set():
                        return
                    # Let StreamingResponse notice disconnects even when the pipeline is idle.
                    yield ""
                    continue
                if event is None:
                    return
                yield frame(event)
                if event[0] == "done":
                    return
        finally:
            if subscriber is not None:
                with self._lock:
                    job.subscribers.discard(subscriber)

    def shutdown(self, wait: bool = True, timeout: float = 5.0) -> None:
        with self._lock:
            if not self._shutdown.is_set():
                self._shutdown.set()
                for job in self._jobs.values():
                    self._cancel(job)
                    for subscriber in job.subscribers:
                        subscriber.put_nowait(None)
                while True:
                    try:
                        self._queue.get_nowait()
                    except Empty:
                        break
                self._queue.put_nowait(None)
        if wait:
            self._worker.join(timeout)
