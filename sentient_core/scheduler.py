"""Background, priority-aware batching for non-interactive entity work."""

from __future__ import annotations

from concurrent.futures import Future
import threading
import time
from typing import Dict, List, Optional, Sequence, Tuple

from .models import BatchResponse, BioBatchJob
from .provider import Provider


class SupersededJobError(RuntimeError):
    """A pending older entity version was replaced by a newer version."""


class BatchScheduler:
    """Coalesces jobs on a daemon worker while reserving the next batch for interactive work."""

    def __init__(self, provider: Provider, *, max_entities: int = 10, start: bool = True) -> None:
        if not 1 <= max_entities <= 10:
            raise ValueError("max_entities must be between 1 and 10")
        self.provider = provider
        self.max_entities = max_entities
        self._condition = threading.Condition()
        self._pending: Dict[Tuple[str, int, str], Tuple[BioBatchJob, Future]] = {}
        self._inflight_jobs: Dict[Tuple[str, int, str], Future] = {}
        self._completed: Dict[Tuple[str, int, str], BatchResponse] = {}
        self._inflight = 0
        self._stopping = False
        self._wake_requested = False
        self._auto_start = start
        self._worker: Optional[threading.Thread] = None
        if start:
            self.start()

    def start(self) -> None:
        with self._condition:
            if self._worker is not None and self._worker.is_alive():
                return
            self._stopping = False
            self._worker = threading.Thread(
                target=self._run,
                name="sentient-core-batch-scheduler",
                daemon=True,
            )
            self._worker.start()

    def stop(self, *, wait: bool = True) -> None:
        with self._condition:
            self._stopping = True
            self._wake_requested = True
            self._condition.notify_all()
            worker = self._worker
        if wait and worker is not None:
            worker.join(timeout=5.0)
        with self._condition:
            self._worker = None

    def submit(self, job: BioBatchJob) -> Future:
        key = job.dedupe_key
        with self._condition:
            completed = self._completed.get(key)
            if completed is not None:
                future: Future = Future()
                future.set_result(completed)
                return future
            if self._auto_start and (self._worker is None or not self._worker.is_alive()):
                self.start()
            existing = self._pending.get(key)
            if existing is None:
                inflight = self._inflight_jobs.get(key)
                if inflight is not None:
                    return inflight
            if existing is not None:
                return existing[1]
            for old_key, (old_job, old_future) in list(self._pending.items()):
                if old_job.entity_id == job.entity_id and old_job.entity_version < job.entity_version:
                    del self._pending[old_key]
                    old_future.set_exception(SupersededJobError("entity version was superseded"))
            future: Future = Future()
            self._pending[key] = (job, future)
            self._wake_requested = True
            self._condition.notify_all()
            return future

    def _take_batch(self) -> Optional[Tuple[Tuple[BioBatchJob, Future], ...]]:
        with self._condition:
            while not self._stopping and not self._pending:
                self._condition.wait()
            if self._stopping and not self._pending:
                return None
            interactive = [item for item in self._pending.values() if item[0].priority == "interactive"]
            source = interactive if interactive else list(self._pending.values())
            batch: List[Tuple[BioBatchJob, Future]] = []
            entities = set()
            for item in source:
                entity_id = item[0].entity_id
                if entity_id not in entities and len(entities) >= self.max_entities:
                    continue
                entities.add(entity_id)
                batch.append(item)
            for job, future in batch:
                self._pending.pop(job.dedupe_key, None)
                self._inflight_jobs[job.dedupe_key] = future
            self._inflight += 1
            return tuple(batch)

    def _run(self) -> None:
        while True:
            batch = self._take_batch()
            if batch is None:
                return
            jobs = tuple(item[0] for item in batch)
            try:
                response = self.provider.process_batch(jobs)
            except Exception as exc:
                for _, future in batch:
                    future.set_exception(exc)
            else:
                with self._condition:
                    for job in jobs:
                        self._completed[job.dedupe_key] = response
                for _, future in batch:
                    future.set_result(response)
            finally:
                with self._condition:
                    for job, _ in batch:
                        self._inflight_jobs.pop(job.dedupe_key, None)
                    self._inflight -= 1
                    self._condition.notify_all()

    def flush(self, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        with self._condition:
            while self._pending or self._inflight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("batch scheduler did not drain before timeout")
                self._condition.wait(timeout=remaining)
