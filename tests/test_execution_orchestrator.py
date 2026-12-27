"""Execution orchestration lifecycle regressions."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from hypernote import execution_orchestrator
from hypernote.actor_ledger import ActorType, JobAction, JobStatus, MemoryLedger
from hypernote.execution_orchestrator import ExecutionOrchestrator
from hypernote.runtime_manager import NotebookRoom, RuntimeState


class FakeRuntimeManager:
    def __init__(self, room: NotebookRoom | None) -> None:
        self.room = room
        self.ensure_calls = 0
        self.kernel_exists = True
        self.kernel_alive = True

    def has_kernel(self, kernel_id: str) -> bool:  # noqa: ARG002
        return self.kernel_exists

    async def is_kernel_alive(self, kernel_id: str) -> bool:  # noqa: ARG002
        return self.kernel_exists and self.kernel_alive

    async def ensure_room(self, notebook_id: str, kernel_name: str | None = None) -> NotebookRoom:
        self.ensure_calls += 1
        if self.ensure_calls > 1 or self.room is None:
            raise AssertionError("runtime creation must not be retried")
        return self.room

    def get_room_for_notebook(self, notebook_id: str) -> NotebookRoom | None:  # noqa: ARG002
        return self.room

    def mark_job_started(self, notebook_id: str, job_id: str) -> None:  # noqa: ARG002
        if self.room is not None:
            self.room.active_jobs.add(job_id)

    def mark_job_finished(self, notebook_id: str, job_id: str) -> None:  # noqa: ARG002
        if self.room is not None:
            self.room.active_jobs.discard(job_id)

    def touch_activity(self, room_id: str) -> None:  # noqa: ARG002
        return None

    def set_runtime_state(self, room_id: str, state: RuntimeState) -> None:  # noqa: ARG002
        if self.room is not None:
            self.room.state = state


class FakeNotebookAccessor:
    def __init__(self) -> None:
        self.kernel_deaths: list[tuple[str, str]] = []

    async def record_kernel_death(self, notebook_id: str, cell_id: str, reason: str) -> None:
        self.kernel_deaths.append((notebook_id, cell_id))

    async def get_kernelspec_name(self, notebook_id: str) -> str:  # noqa: ARG002
        return "python3"

    async def require_code_cells(self, notebook_id: str, cell_ids: list[str]) -> None:  # noqa: ARG002
        return None

    async def get_cell_source(self, notebook_id: str, cell_id: str) -> str:  # noqa: ARG002
        return "print(42)"

    async def ensure_document_room(self, notebook_id: str) -> str:  # noqa: ARG002
        return "document-room"

    async def flush_document(self, notebook_id: str) -> None:  # noqa: ARG002
        return None


class FakeExecutionStack:
    def __init__(self) -> None:
        self.put_calls = 0
        self.input_calls = 0

    def put(self, kernel_id: str, source: str, metadata: dict) -> str:  # noqa: ARG002
        self.put_calls += 1
        return "request-1"

    def get(self, kernel_id: str, request_uid: str) -> dict:  # noqa: ARG002
        return {"status": "ok"}

    async def send_input(self, kernel_id: str, value: str) -> None:  # noqa: ARG002
        self.input_calls += 1


class NeverCompletesExecutionStack(FakeExecutionStack):
    def get(self, kernel_id: str, request_uid: str) -> None:  # noqa: ARG002
        return None


def make_orchestrator(
    runtime_manager: FakeRuntimeManager,
    ledger: MemoryLedger,
    execution_stack: FakeExecutionStack | None = None,
) -> ExecutionOrchestrator:
    return ExecutionOrchestrator(
        ledger,
        runtime_manager,  # type: ignore[arg-type]
        execution_stack or FakeExecutionStack(),
        FakeNotebookAccessor(),  # type: ignore[arg-type]
    )


@pytest.mark.asyncio
async def test_queued_job_keeps_the_runtime_selected_at_queue_time(monkeypatch):
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(runtime_manager, ledger)
    monkeypatch.setattr(orchestrator, "_ensure_kernel_client_ready", _ready)

    job = await orchestrator.queue_execution(
        "demo.ipynb",
        ["cell-a"],
        "agent-1",
        ActorType.AGENT,
    )
    final = await _wait_for_job_status(ledger, job.job_id, JobStatus.SUCCEEDED)
    assert runtime_manager.ensure_calls == 1
    assert final.status == JobStatus.SUCCEEDED
    assert final.runtime_id == "room-1"


@pytest.mark.asyncio
async def test_queued_job_rejects_a_replacement_runtime_before_dispatch():
    original_room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(original_room)
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(runtime_manager, ledger)

    job = await orchestrator.queue_execution(
        "demo.ipynb",
        ["cell-a"],
        "agent-1",
        ActorType.AGENT,
    )
    runtime_manager.room = NotebookRoom(
        room_id="room-2",
        notebook_id="demo.ipynb",
        kernel_id="kernel-2",
        state=RuntimeState.LIVE_DETACHED,
    )

    final = await _wait_for_job_status(ledger, job.job_id, JobStatus.FAILED)
    assert final.status == JobStatus.FAILED
    assert orchestrator._stack.put_calls == 0


@pytest.mark.asyncio
async def test_shutdown_cancels_running_jobs_and_releases_the_runtime(monkeypatch):
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(
        runtime_manager,
        ledger,
        NeverCompletesExecutionStack(),
    )
    monkeypatch.setattr(orchestrator, "_ensure_kernel_client_ready", _ready)
    job = await orchestrator.queue_execution(
        "demo.ipynb",
        ["cell-a"],
        "agent-1",
        ActorType.AGENT,
    )
    for _ in range(10):
        current = await ledger.get_job(job.job_id)
        if current is not None and current.status == JobStatus.RUNNING:
            break
        await asyncio.sleep(0)

    assert room.active_jobs == {job.job_id}
    await orchestrator.shutdown()

    assert room.active_jobs == set()


async def _ready(kernel_id: str | None) -> None:  # noqa: ARG001
    return None


async def _wait_for_job_status(
    ledger: MemoryLedger,
    job_id: str,
    expected: JobStatus,
):
    for _ in range(20):
        job = await ledger.get_job(job_id)
        if job is not None and job.status == expected:
            return job
        await asyncio.sleep(0)
    raise AssertionError(f"job {job_id} did not reach {expected.value}")


@pytest.mark.asyncio
async def test_interrupt_without_runtime_does_not_create_one():
    runtime_manager = FakeRuntimeManager(None)
    orchestrator = make_orchestrator(runtime_manager, MemoryLedger())

    with pytest.raises(ValueError, match="no live runtime"):
        await orchestrator.interrupt("demo.ipynb", "agent-1", ActorType.AGENT)

    assert runtime_manager.ensure_calls == 0


@pytest.mark.asyncio
async def test_stdin_without_runtime_does_not_create_one():
    runtime_manager = FakeRuntimeManager(None)
    ledger = MemoryLedger()
    job = await ledger.create_job(
        notebook_id="demo.ipynb",
        actor_id="agent-1",
        actor_type=ActorType.AGENT,
        action=JobAction.EXECUTE,
        runtime_id="room-1",
    )
    await ledger.update_job_status(job.job_id, JobStatus.AWAITING_INPUT)
    orchestrator = make_orchestrator(runtime_manager, ledger)

    with pytest.raises(ValueError, match="no live runtime"):
        await orchestrator.send_stdin(job.job_id, "hello", "agent-1", ActorType.AGENT)

    assert runtime_manager.ensure_calls == 0


@pytest.mark.asyncio
async def test_stdin_rejects_a_replacement_runtime():
    replacement = NotebookRoom(
        room_id="room-2",
        notebook_id="demo.ipynb",
        kernel_id="kernel-2",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(replacement)
    ledger = MemoryLedger()
    job = await ledger.create_job(
        notebook_id="demo.ipynb",
        actor_id="agent-1",
        actor_type=ActorType.AGENT,
        action=JobAction.EXECUTE,
        runtime_id="room-1",
    )
    await ledger.update_job_status(job.job_id, JobStatus.AWAITING_INPUT)
    orchestrator = make_orchestrator(runtime_manager, ledger)

    with pytest.raises(ValueError, match="runtime changed from room-1 to room-2"):
        await orchestrator.send_stdin(job.job_id, "hello", "agent-1", ActorType.AGENT)

    assert orchestrator._stack.input_calls == 0


async def _run_job_on_a_silent_kernel(monkeypatch, **kernel):
    monkeypatch.setattr(execution_orchestrator, "KERNEL_CHECK_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(execution_orchestrator, "DEAD_KERNEL_GRACE_SECONDS", 0.05, raising=False)
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(runtime_manager, ledger, NeverCompletesExecutionStack())
    monkeypatch.setattr(orchestrator, "_ensure_kernel_client_ready", _ready)
    job = await orchestrator.queue_execution(
        "demo.ipynb", ["cell-a"], "agent-1", ActorType.AGENT
    )
    for name, value in kernel.items():
        setattr(runtime_manager, name, value)
    await asyncio.sleep(0.5)
    finished = await ledger.get_job(job.job_id)
    busy = room.job_lock.locked()
    await orchestrator.shutdown()
    return finished.status, busy, orchestrator.notebook_accessor.kernel_deaths


@pytest.mark.parametrize(
    "kernel", [{"kernel_exists": False}, {"kernel_alive": False}], ids=["removed", "not-restarted"]
)
async def test_job_fails_and_frees_the_notebook_when_its_kernel_is_gone(monkeypatch, kernel):
    status, busy, deaths = await _run_job_on_a_silent_kernel(monkeypatch, **kernel)

    assert status == JobStatus.FAILED
    assert not busy
    assert deaths == [("demo.ipynb", "cell-a")]


async def test_job_keeps_running_while_its_kernel_is_alive(monkeypatch):
    status, busy, deaths = await _run_job_on_a_silent_kernel(monkeypatch)

    assert status == JobStatus.RUNNING
    assert busy
    assert deaths == []


class ReplacedExecutionStack(FakeExecutionStack):
    """A stack whose request is evicted while a Lab cell's worker takes its place."""

    def __init__(self) -> None:
        super().__init__()
        self.evicted = False
        self._ExecutionStack__workers: dict[str, asyncio.Task] = {}

    def get(self, kernel_id: str, request_uid: str) -> None:  # noqa: ARG002
        if self.evicted:
            raise ValueError("no such request")


@pytest.mark.parametrize("kernel_exists", [True, False], ids=["restarted", "removed"])
async def test_only_a_kernel_that_is_gone_ends_the_cells_of_others(monkeypatch, kernel_exists):
    monkeypatch.setattr(execution_orchestrator, "KERNEL_CHECK_SECONDS", 0.01)
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    ledger = MemoryLedger()
    stack = ReplacedExecutionStack()
    orchestrator = make_orchestrator(runtime_manager, ledger, stack)
    monkeypatch.setattr(orchestrator, "_ensure_kernel_client_ready", _ready)
    job = await orchestrator.queue_execution("demo.ipynb", ["a"], "agent-1", ActorType.AGENT)
    await asyncio.sleep(0.05)

    lab_worker = asyncio.create_task(asyncio.sleep(60))
    stack._ExecutionStack__workers["kernel-1"] = lab_worker
    stack.evicted = kernel_exists
    runtime_manager.kernel_exists = kernel_exists
    await asyncio.sleep(0.4)

    assert (await ledger.get_job(job.job_id)).status == JobStatus.FAILED
    assert lab_worker.cancelled() is not kernel_exists
    lab_worker.cancel()


class EndedExecutionStack(FakeExecutionStack):
    def __init__(self, status: str, ename: str | None = None) -> None:
        super().__init__()
        self.result: dict | None = None
        outputs = [] if ename is None else [{"output_type": "error", "ename": ename}]
        self.ended = {"status": status, "outputs": json.dumps(outputs)}

    def get(self, kernel_id: str, request_uid: str) -> dict | None:  # noqa: ARG002
        return self.result


@pytest.mark.parametrize(
    ("status", "ename", "stopped", "expected"),
    [
        ("error", "KeyboardInterrupt", True, JobStatus.INTERRUPTED),
        ("error", "KeyboardInterrupt", False, JobStatus.INTERRUPTED),
        ("error", "CancelledError", True, JobStatus.INTERRUPTED),
        ("aborted", None, True, JobStatus.INTERRUPTED),
        ("error", "CancelledError", False, JobStatus.FAILED),
        ("error", "ValueError", False, JobStatus.FAILED),
        ("error", "ValueError", True, JobStatus.FAILED),
        ("aborted", None, False, JobStatus.FAILED),
        ("ok", None, True, JobStatus.SUCCEEDED),
    ],
)
async def test_job_status_says_how_its_cell_ended(monkeypatch, status, ename, stopped, expected):
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    runtime_manager.kernel_manager = SimpleNamespace(interrupt_kernel=lambda kernel_id: None)
    ledger = MemoryLedger()
    stack = EndedExecutionStack(status, ename)
    orchestrator = make_orchestrator(runtime_manager, ledger, stack)
    monkeypatch.setattr(orchestrator, "_ensure_kernel_client_ready", _ready)

    job = await orchestrator.queue_execution("demo.ipynb", ["a"], "agent-1", ActorType.AGENT)
    await asyncio.sleep(0.05)
    if stopped:
        await orchestrator.interrupt("demo.ipynb", "person", ActorType.HUMAN)
    stack.result = stack.ended
    await asyncio.sleep(0.2)

    finished = await ledger.get_job(job.job_id)
    assert finished.status == expected
    assert finished.completed_at is not None
    assert await orchestrator.list_active_jobs("demo.ipynb") == []


async def test_stdin_and_interrupt_records_are_complete_when_they_are_written():
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    runtime_manager = FakeRuntimeManager(room)
    runtime_manager.kernel_manager = SimpleNamespace(interrupt_kernel=lambda kernel_id: None)
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(runtime_manager, ledger)
    job = await ledger.create_job(
        notebook_id="demo.ipynb",
        actor_id="agent-1",
        actor_type=ActorType.AGENT,
        action=JobAction.EXECUTE,
        runtime_id="room-1",
    )
    await ledger.update_job_status(job.job_id, JobStatus.AWAITING_INPUT)

    await orchestrator.send_stdin(job.job_id, "hello", "agent-1", ActorType.AGENT)
    await orchestrator.interrupt("demo.ipynb", "agent-1", ActorType.AGENT)

    active = await orchestrator.list_active_jobs("demo.ipynb")
    assert [entry.job_id for entry in active] == [job.job_id]
    records = [
        entry
        for entry in await orchestrator.list_jobs("demo.ipynb")
        if entry.action != JobAction.EXECUTE
    ]
    assert {entry.action for entry in records} == {JobAction.STDIN_REPLY, JobAction.INTERRUPT}
    for entry in records:
        assert entry.status == JobStatus.SUCCEEDED
        assert entry.started_at is not None
        assert entry.completed_at is not None


async def test_stdin_replies_do_not_push_the_job_they_answer_out_of_the_ledger():
    room = NotebookRoom(
        room_id="room-1",
        notebook_id="demo.ipynb",
        kernel_id="kernel-1",
        state=RuntimeState.LIVE_DETACHED,
    )
    ledger = MemoryLedger()
    orchestrator = make_orchestrator(FakeRuntimeManager(room), ledger)
    job = await ledger.create_job(
        notebook_id="demo.ipynb",
        actor_id="agent-1",
        actor_type=ActorType.AGENT,
        action=JobAction.EXECUTE,
        runtime_id="room-1",
    )
    for _ in range(50):
        await ledger.update_job_status(job.job_id, JobStatus.AWAITING_INPUT)
        await orchestrator.send_stdin(job.job_id, "hello", "agent-1", ActorType.AGENT)

    await ledger.update_job_status(job.job_id, JobStatus.SUCCEEDED)

    assert (await ledger.get_job(job.job_id)).status == JobStatus.SUCCEEDED
    assert len(await ledger.list_jobs("demo.ipynb")) == 21
