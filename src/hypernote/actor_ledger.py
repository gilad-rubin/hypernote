"""Ephemeral ledger for job tracking, cell attribution and what each actor last read.

Hypernote treats runtimes as server-owned but notebook-scoped and ephemeral.
This ledger mirrors that model: it keeps recent job state and attribution in
memory, and callers can evict a notebook's state when its runtime is stopped.
What each actor last read is about the document, not the runtime, so it stays.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections import OrderedDict, defaultdict
from dataclasses import dataclass, field
from enum import Enum
from typing import Protocol


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


FINAL_JOB_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.FAILED, JobStatus.INTERRUPTED})


class ActorType(str, Enum):
    HUMAN = "human"
    AGENT = "agent"


class JobAction(str, Enum):
    EXECUTE = "execute"
    INTERRUPT = "interrupt"
    STDIN_REPLY = "stdin_reply"


@dataclass
class Job:
    job_id: str
    notebook_id: str
    actor_id: str
    actor_type: ActorType
    action: JobAction
    status: JobStatus
    created_at: float
    runtime_id: str | None = None
    target_cells: str | None = None
    request_uids: list[str] = field(default_factory=list)
    started_at: float | None = None
    completed_at: float | None = None


@dataclass
class CellAttribution:
    notebook_id: str
    cell_id: str
    updated_at: float
    last_editor_id: str | None = None
    last_editor_type: str | None = None
    last_executor_id: str | None = None
    last_executor_type: str | None = None


class Ledger(Protocol):
    async def initialize(self) -> None: ...

    async def close(self) -> None: ...

    async def create_job(
        self,
        notebook_id: str,
        actor_id: str,
        actor_type: ActorType,
        action: JobAction,
        target_cells: str | None = None,
        runtime_id: str | None = None,
        status: JobStatus = JobStatus.QUEUED,
    ) -> Job: ...

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        runtime_id: str | None = None,
    ) -> None: ...

    async def append_request_uid(self, job_id: str, request_uid: str) -> None: ...

    async def get_job(self, job_id: str) -> Job | None: ...

    async def list_jobs(
        self,
        notebook_id: str | None = None,
        status: JobStatus | None = None,
        limit: int = 100,
    ) -> list[Job]: ...

    async def list_active_jobs(self, notebook_id: str) -> list[Job]: ...

    async def update_cell_attribution(
        self,
        notebook_id: str,
        cell_id: str,
        editor_id: str | None = None,
        editor_type: ActorType | None = None,
        executor_id: str | None = None,
        executor_type: ActorType | None = None,
    ) -> None: ...

    async def get_cell_attribution(
        self,
        notebook_id: str,
        cell_id: str,
    ) -> CellAttribution | None: ...

    async def list_cell_attributions(self, notebook_id: str) -> list[CellAttribution]: ...

    async def record_cell_read(
        self,
        notebook_id: str,
        actor_id: str,
        cell_id: str,
        source_hash: str,
        *,
        complete: bool = True,
    ) -> None: ...

    async def get_cell_read(
        self,
        notebook_id: str,
        actor_id: str,
        cell_id: str,
    ) -> str | None: ...

    async def forget_cell(self, notebook_id: str, cell_id: str) -> None: ...

    async def evict_notebook(self, notebook_id: str) -> None: ...


@dataclass(frozen=True)
class MemoryLedgerPolicy:
    max_completed_jobs_per_notebook: int = 20
    max_cell_reads: int = 10_000


class MemoryLedger:
    """In-memory notebook-scoped ledger.

    Jobs remain queryable while a notebook runtime is alive and retain a small
    bounded recent history. Notebook eviction clears both jobs and attribution,
    and keeps cell reads. Those are bounded: past the cap, the least recently used
    one is dropped, and its actor must read the cell again before it writes.
    """

    def __init__(self, policy: MemoryLedgerPolicy | None = None):
        self._policy = policy or MemoryLedgerPolicy()
        self._lock = asyncio.Lock()
        self._jobs_by_id: dict[str, Job] = {}
        self._job_ids_by_notebook: dict[str, list[str]] = defaultdict(list)
        self._cell_attribution: dict[tuple[str, str], CellAttribution] = {}
        self._cell_reads: OrderedDict[tuple[str, str, str], str] = OrderedDict()

    async def initialize(self) -> None:
        return None

    async def close(self) -> None:
        async with self._lock:
            self._jobs_by_id.clear()
            self._job_ids_by_notebook.clear()
            self._cell_attribution.clear()
            self._cell_reads.clear()

    async def create_job(
        self,
        notebook_id: str,
        actor_id: str,
        actor_type: ActorType,
        action: JobAction,
        target_cells: str | None = None,
        runtime_id: str | None = None,
        status: JobStatus = JobStatus.QUEUED,
    ) -> Job:
        """Record a job. An action that is already done is recorded with its final status."""
        now = time.time()
        completed_at = now if status in FINAL_JOB_STATUSES else None
        async with self._lock:
            job = Job(
                job_id=uuid.uuid4().hex[:12],
                notebook_id=notebook_id,
                actor_id=actor_id,
                actor_type=actor_type,
                action=action,
                status=status,
                created_at=now,
                started_at=completed_at,
                completed_at=completed_at,
                runtime_id=runtime_id,
                target_cells=target_cells,
                request_uids=[],
            )
            self._jobs_by_id[job.job_id] = job
            self._job_ids_by_notebook[notebook_id].append(job.job_id)
            self._prune_completed_jobs_locked(notebook_id)
            return _copy_job(job)

    async def update_job_status(
        self,
        job_id: str,
        status: JobStatus,
        runtime_id: str | None = None,
    ) -> None:
        async with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                return

            now = time.time()
            job.status = status
            if status == JobStatus.RUNNING and job.started_at is None:
                job.started_at = now
            if status in FINAL_JOB_STATUSES:
                job.completed_at = now
            if runtime_id is not None:
                job.runtime_id = runtime_id

            self._prune_completed_jobs_locked(job.notebook_id)

    async def append_request_uid(self, job_id: str, request_uid: str) -> None:
        async with self._lock:
            job = self._jobs_by_id.get(job_id)
            if job is None:
                raise ValueError(f"Job {job_id} not found")
            job.request_uids.append(request_uid)

    async def get_job(self, job_id: str) -> Job | None:
        async with self._lock:
            job = self._jobs_by_id.get(job_id)
            return None if job is None else _copy_job(job)

    async def list_jobs(
        self,
        notebook_id: str | None = None,
        status: JobStatus | None = None,
        limit: int = 100,
    ) -> list[Job]:
        async with self._lock:
            jobs = self._iter_jobs_locked(notebook_id=notebook_id, status=status)
            return [_copy_job(job) for job in jobs[:limit]]

    async def list_active_jobs(self, notebook_id: str) -> list[Job]:
        async with self._lock:
            jobs = self._iter_jobs_locked(notebook_id=notebook_id)
            active = [
                job
                for job in jobs
                if job.status in {
                    JobStatus.QUEUED,
                    JobStatus.RUNNING,
                    JobStatus.AWAITING_INPUT,
                }
            ]
            return [_copy_job(job) for job in active]

    async def update_cell_attribution(
        self,
        notebook_id: str,
        cell_id: str,
        editor_id: str | None = None,
        editor_type: ActorType | None = None,
        executor_id: str | None = None,
        executor_type: ActorType | None = None,
    ) -> None:
        async with self._lock:
            key = (notebook_id, cell_id)
            existing = self._cell_attribution.get(key)
            now = time.time()
            if existing is None:
                existing = CellAttribution(
                    notebook_id=notebook_id,
                    cell_id=cell_id,
                    updated_at=now,
                )
                self._cell_attribution[key] = existing

            if editor_id is not None:
                existing.last_editor_id = editor_id
                existing.last_editor_type = editor_type.value if editor_type else None
            if executor_id is not None:
                existing.last_executor_id = executor_id
                existing.last_executor_type = executor_type.value if executor_type else None
            existing.updated_at = now

    async def get_cell_attribution(
        self,
        notebook_id: str,
        cell_id: str,
    ) -> CellAttribution | None:
        async with self._lock:
            attr = self._cell_attribution.get((notebook_id, cell_id))
            return None if attr is None else _copy_attribution(attr)

    async def list_cell_attributions(self, notebook_id: str) -> list[CellAttribution]:
        async with self._lock:
            attrs = [
                attr
                for attr in self._cell_attribution.values()
                if attr.notebook_id == notebook_id
            ]
            attrs.sort(key=lambda attr: attr.updated_at, reverse=True)
            return [_copy_attribution(attr) for attr in attrs]

    async def record_cell_read(
        self,
        notebook_id: str,
        actor_id: str,
        cell_id: str,
        source_hash: str,
        *,
        complete: bool = True,
    ) -> None:
        """Record the version of a cell's text that an actor was shown or wrote.

        A clipped read is not recorded: the writer has not seen the rest of the text."""
        key = (notebook_id, actor_id, cell_id)
        async with self._lock:
            if complete:
                self._cell_reads[key] = source_hash
                self._cell_reads.move_to_end(key)
                while len(self._cell_reads) > self._policy.max_cell_reads:
                    self._cell_reads.popitem(last=False)

    async def get_cell_read(
        self,
        notebook_id: str,
        actor_id: str,
        cell_id: str,
    ) -> str | None:
        key = (notebook_id, actor_id, cell_id)
        async with self._lock:
            if key in self._cell_reads:
                self._cell_reads.move_to_end(key)
            return self._cell_reads.get(key)

    async def forget_cell(self, notebook_id: str, cell_id: str) -> None:
        """Drop what every actor read of a deleted cell, and who edited and ran it."""
        async with self._lock:
            self._cell_attribution.pop((notebook_id, cell_id), None)
            stale_keys = [
                key for key in self._cell_reads if key[0] == notebook_id and key[2] == cell_id
            ]
            for key in stale_keys:
                del self._cell_reads[key]

    async def evict_notebook(self, notebook_id: str) -> None:
        async with self._lock:
            for job_id in self._job_ids_by_notebook.pop(notebook_id, []):
                self._jobs_by_id.pop(job_id, None)

            stale_keys = [
                key for key in self._cell_attribution if key[0] == notebook_id
            ]
            for key in stale_keys:
                self._cell_attribution.pop(key, None)

    def _iter_jobs_locked(
        self,
        *,
        notebook_id: str | None = None,
        status: JobStatus | None = None,
    ) -> list[Job]:
        if notebook_id is None:
            jobs = list(self._jobs_by_id.values())
        else:
            jobs = [
                self._jobs_by_id[job_id]
                for job_id in self._job_ids_by_notebook.get(notebook_id, [])
                if job_id in self._jobs_by_id
            ]

        if status is not None:
            jobs = [job for job in jobs if job.status == status]

        jobs.sort(key=lambda job: job.created_at, reverse=True)
        return jobs

    def _prune_completed_jobs_locked(self, notebook_id: str) -> None:
        max_completed = self._policy.max_completed_jobs_per_notebook
        if max_completed < 0:
            return

        completed_runs: list[str] = []
        completed_controls: list[str] = []
        for job_id in self._job_ids_by_notebook.get(notebook_id, []):
            job = self._jobs_by_id.get(job_id)
            if job is not None and job.status in FINAL_JOB_STATUSES:
                is_run = job.action == JobAction.EXECUTE
                (completed_runs if is_run else completed_controls).append(job_id)
        stale_ids = {
            job_id
            for completed in (completed_runs, completed_controls)
            for job_id in completed[: max(0, len(completed) - max_completed)]
        }
        if not stale_ids:
            return

        self._job_ids_by_notebook[notebook_id] = [
            job_id
            for job_id in self._job_ids_by_notebook.get(notebook_id, [])
            if job_id not in stale_ids
        ]
        for job_id in stale_ids:
            self._jobs_by_id.pop(job_id, None)


def _copy_job(job: Job) -> Job:
    return Job(
        job_id=job.job_id,
        notebook_id=job.notebook_id,
        runtime_id=job.runtime_id,
        actor_id=job.actor_id,
        actor_type=job.actor_type,
        action=job.action,
        status=job.status,
        created_at=job.created_at,
        target_cells=job.target_cells,
        request_uids=list(job.request_uids),
        started_at=job.started_at,
        completed_at=job.completed_at,
    )


def _copy_attribution(attr: CellAttribution) -> CellAttribution:
    return CellAttribution(
        notebook_id=attr.notebook_id,
        cell_id=attr.cell_id,
        last_editor_id=attr.last_editor_id,
        last_editor_type=attr.last_editor_type,
        last_executor_id=attr.last_executor_id,
        last_executor_type=attr.last_executor_type,
        updated_at=attr.updated_at,
    )
