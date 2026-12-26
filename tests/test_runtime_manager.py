"""Tests for NotebookRoom-based runtime lifecycle."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from tornado import web

from hypernote.runtime_manager import (
    RuntimeKernelMismatchError,
    RuntimeManager,
    RuntimePolicy,
    RuntimeState,
)


class MockKernelManager:
    def __init__(self):
        self._alive: set[str] = set()
        self.kernels: dict[str, SimpleNamespace] = {}

    def get_kernel(self, kernel_id: str) -> SimpleNamespace:
        return self.kernels.setdefault(kernel_id, SimpleNamespace())

    def __contains__(self, kernel_id: str) -> bool:
        return kernel_id in self._alive

    async def shutdown_kernel(self, kernel_id: str) -> None:
        self._alive.discard(kernel_id)


class MockSessionManager:
    def __init__(self, kernel_manager: MockKernelManager):
        self._kernel_manager = kernel_manager
        self._sessions: dict[str, dict] = {}
        self._next_id = 0

    async def create_session(
        self,
        path=None,
        name=None,
        type=None,
        kernel_name=None,
        kernel_id=None,
    ):
        self._next_id += 1
        sid = f"session-{self._next_id}"
        kid = kernel_id or f"kernel-{self._next_id}"
        self._kernel_manager._alive.add(kid)
        session = {
            "id": sid,
            "path": path,
            "name": name,
            "type": type,
            "kernel": {"id": kid, "name": kernel_name or "python3"},
        }
        self._sessions[sid] = session
        return session

    async def get_session(self, **kwargs):
        for session in self._sessions.values():
            if all(session.get(key) == value for key, value in kwargs.items()):
                return session
        raise web.HTTPError(404, "Session not found")

    async def list_sessions(self):
        return list(self._sessions.values())

    async def delete_session(self, session_id):
        session = self._sessions.pop(session_id)
        await self._kernel_manager.shutdown_kernel(session["kernel"]["id"])


@pytest.fixture
def kernel_manager():
    return MockKernelManager()


@pytest.fixture
def session_manager(kernel_manager):
    return MockSessionManager(kernel_manager)


@pytest.fixture
def manager(session_manager, kernel_manager):
    return RuntimeManager(session_manager, kernel_manager, RuntimePolicy(idle_ttl_seconds=10))


async def test_open_runtime_attaches_client(manager: RuntimeManager):
    room = await manager.open_runtime("nb-1.ipynb", "client-a")
    assert room.state == RuntimeState.LIVE_ATTACHED
    assert room.kernel_id is not None
    assert "client-a" in room.attached_clients


async def test_ensure_room_without_client_is_detached(manager: RuntimeManager):
    room = await manager.ensure_room("nb-1.ipynb")
    assert room.state == RuntimeState.LIVE_DETACHED
    assert room.attached_clients == set()


async def test_reuse_existing_runtime(manager: RuntimeManager):
    room1 = await manager.open_runtime("nb-1.ipynb", "client-a")
    room2 = await manager.open_runtime("nb-1.ipynb", "client-b")
    assert room1.room_id == room2.room_id
    assert room2.attached_clients == {"client-a", "client-b"}


async def test_ensure_room_rejects_live_kernel_mismatch(manager: RuntimeManager):
    await manager.ensure_room("nb-1.ipynb", kernel_name="python3")

    with pytest.raises(RuntimeKernelMismatchError, match="wants kernel 'other-kernel'"):
        await manager.ensure_room("nb-1.ipynb", kernel_name="other-kernel")


async def test_ensure_room_none_kernel_reuses_existing_without_mismatch(
    manager: RuntimeManager,
):
    await manager.ensure_room("nb-1.ipynb", kernel_name="custom-kernel")
    # Internal callers omit kernel_name — must not raise even for non-python3 rooms
    room = await manager.ensure_room("nb-1.ipynb", kernel_name=None)
    assert room is not None


async def test_detach_transitions_to_live_detached(manager: RuntimeManager):
    room = await manager.open_runtime("nb-1.ipynb", "client-a")
    await manager.detach_client(room.room_id, "client-a")
    assert room.state == RuntimeState.LIVE_DETACHED
    assert room.attached_clients == set()


async def test_stop_runtime_stops_session_and_kernel(
    manager: RuntimeManager,
    kernel_manager: MockKernelManager,
):
    room = await manager.open_runtime("nb-1.ipynb", "client-a")
    kernel_id = room.kernel_id
    await manager.stop_runtime(room.room_id)
    assert room.state == RuntimeState.STOPPED
    assert kernel_id not in kernel_manager._alive


async def test_gc_stops_idle_detached(manager: RuntimeManager):
    room = await manager.ensure_room("nb-1.ipynb")
    room.last_activity -= 20
    stopped = await manager.gc_sweep()
    assert room.room_id in stopped
    assert room.state == RuntimeState.STOPPED


async def test_gc_keeps_idle_detached_runtime_with_active_job(manager: RuntimeManager):
    room = await manager.ensure_room("nb-1.ipynb")
    manager.mark_job_started("nb-1.ipynb", "job-1")
    room.last_activity -= 20

    stopped = await manager.gc_sweep()

    assert room.room_id not in stopped
    assert room.state == RuntimeState.LIVE_DETACHED
    assert room.active_jobs == {"job-1"}


async def test_get_runtime_status_for_missing_notebook(manager: RuntimeManager):
    status = await manager.get_runtime_status("missing.ipynb")
    assert status["state"] == RuntimeState.STOPPED.value
    assert status["room_id"] is None


async def test_mark_job_started_and_finished(manager: RuntimeManager):
    room = await manager.ensure_room("nb-1.ipynb")
    manager.mark_job_started("nb-1.ipynb", "job-1")
    assert room.active_jobs == {"job-1"}
    manager.mark_job_finished("nb-1.ipynb", "job-1")
    assert room.active_jobs == set()


async def test_stop_runtime_evicts_notebook_via_callback(
    session_manager: MockSessionManager,
    kernel_manager: MockKernelManager,
):
    evicted: list[str] = []
    manager = RuntimeManager(
        session_manager,
        kernel_manager,
        RuntimePolicy(idle_ttl_seconds=10),
        on_notebook_stopped=evicted.append,
    )

    room = await manager.open_runtime("nb-1.ipynb", "client-a")
    await manager.stop_runtime(room.room_id)

    assert evicted == ["nb-1.ipynb"]
    assert manager.get_room_for_notebook("nb-1.ipynb") is None


class SlowSessionManager(MockSessionManager):
    async def create_session(self, **kwargs):
        await asyncio.sleep(0.02)
        return await super().create_session(**kwargs)

    async def get_session(self, **kwargs):
        await asyncio.sleep(0)
        return await super().get_session(**kwargs)

    async def delete_session(self, session_id):
        await asyncio.sleep(0.02)
        await super().delete_session(session_id)


@pytest.fixture
def slow_manager(kernel_manager):
    return RuntimeManager(SlowSessionManager(kernel_manager), kernel_manager)


async def _during(first, second):
    started = asyncio.ensure_future(first)
    await asyncio.sleep(0.01)
    return await second, await started


async def test_simultaneous_first_runs_share_one_kernel(slow_manager, kernel_manager):
    rooms = await asyncio.gather(
        slow_manager.ensure_room("nb-1.ipynb"),
        slow_manager.open_runtime("nb-1.ipynb", "client-a"),
        slow_manager.ensure_room("nb-1.ipynb"),
    )

    assert {room.room_id for room in rooms} == {rooms[0].room_id}
    assert slow_manager.get_room_for_notebook("nb-1.ipynb") is rooms[0]
    assert len(kernel_manager._alive) == 1


async def test_notebooks_start_their_kernels_at_the_same_time(slow_manager, kernel_manager):
    starting = asyncio.ensure_future(slow_manager.ensure_room("nb-1.ipynb"))
    await asyncio.sleep(0.01)
    other = asyncio.ensure_future(slow_manager.ensure_room("nb-2.ipynb"))
    await asyncio.sleep(0.005)

    assert (await slow_manager.get_runtime_status("nb-2.ipynb"))["state"] == "starting"
    await asyncio.gather(starting, other)
    assert len(kernel_manager._alive) == 2


async def test_reading_the_status_leaves_a_starting_runtime_alone(slow_manager):
    status, room = await _during(
        slow_manager.ensure_room("nb-1.ipynb"), slow_manager.get_runtime_status("nb-1.ipynb")
    )

    assert status["state"] == "starting"
    assert room.state == RuntimeState.LIVE_DETACHED


async def test_reading_the_status_does_not_replace_a_runtime_being_adopted(
    slow_manager, kernel_manager
):
    await slow_manager._session_manager.create_session(path="nb-1.ipynb")

    room, status = await asyncio.gather(
        slow_manager.ensure_room("nb-1.ipynb"), slow_manager.get_runtime_status("nb-1.ipynb")
    )

    assert status["room_id"] == room.room_id
    assert slow_manager.get_room_for_notebook("nb-1.ipynb") is room


async def test_stopping_a_starting_runtime_leaves_no_kernel(slow_manager, kernel_manager):
    starting = asyncio.ensure_future(slow_manager.ensure_room("nb-1.ipynb"))
    await asyncio.sleep(0.01)
    room = slow_manager.get_room_for_notebook("nb-1.ipynb")

    await asyncio.gather(slow_manager.stop_runtime(room.room_id), starting)

    assert kernel_manager._alive == set()
    assert slow_manager.get_room_for_notebook("nb-1.ipynb") is None


async def test_a_run_during_a_stop_gets_a_working_runtime(slow_manager, kernel_manager):
    stopping = await slow_manager.ensure_room("nb-1.ipynb")

    room, _ = await _during(
        slow_manager.stop_runtime(stopping.room_id), slow_manager.ensure_room("nb-1.ipynb")
    )

    assert slow_manager.get_room_for_notebook("nb-1.ipynb") is room
    assert kernel_manager._alive == {room.kernel_id}


async def test_a_failed_start_does_not_block_the_next_one(slow_manager, monkeypatch):
    create_session = slow_manager._session_manager.create_session
    attempts = []

    async def fail_once(**kwargs):
        attempts.append(kwargs["path"])
        if len(attempts) == 1:
            await asyncio.sleep(0.01)
            raise RuntimeError("no such kernel")
        return await create_session(**kwargs)

    monkeypatch.setattr(slow_manager._session_manager, "create_session", fail_once)

    failed, room = await asyncio.gather(
        slow_manager.ensure_room("nb-1.ipynb"),
        slow_manager.ensure_room("nb-1.ipynb"),
        return_exceptions=True,
    )

    assert isinstance(failed, RuntimeError)
    assert room.state == RuntimeState.LIVE_DETACHED


@pytest.mark.parametrize("opened_by", ["run", "sdk-ensure"])
async def test_gc_stops_an_idle_runtime_however_it_was_opened(manager, kernel_manager, opened_by):
    if opened_by == "run":
        room = await manager.ensure_room("nb-1.ipynb")
    else:
        room = await manager.open_runtime("nb-1.ipynb", "python-sdk")
    room.last_activity -= 20

    assert await manager.gc_sweep() == [room.room_id]
    assert kernel_manager._alive == set()


@pytest.mark.parametrize(
    "kernel",
    [
        {"execution_state": "busy", "last_activity": timedelta(seconds=20)},
        {"execution_state": "idle", "last_activity": timedelta(seconds=1)},
    ],
    ids=["running-a-persons-cell", "used-by-a-person-just-now"],
)
async def test_gc_keeps_a_kernel_someone_else_is_using(manager, kernel_manager, kernel):
    room = await manager.open_runtime("nb-1.ipynb", "python-sdk")
    room.last_activity -= 20
    kernel_manager.kernels[room.kernel_id] = SimpleNamespace(
        execution_state=kernel["execution_state"],
        last_activity=datetime.now(timezone.utc) - kernel["last_activity"],
    )

    assert await manager.gc_sweep() == []


async def test_gc_keeps_a_runtime_the_sdk_opened_recently(manager):
    await manager.open_runtime("nb-1.ipynb", "python-sdk")

    assert await manager.gc_sweep() == []
