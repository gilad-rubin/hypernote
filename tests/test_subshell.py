"""Tests for hypernote.server.subshell.

These exercise a real ipykernel because the subshell mechanism is a kernel-side
feature and mocking it would not prove anything useful. They verify that:

* `ensure_subshell` returns a non-None subshell id from an IPython kernel.
* `install_subshell_routing` injects `subshell_id` into outgoing
  `execute_request` headers.
* While an `execute_request` is busy on the subshell, the kernel still answers
  `kernel_info_request` on the main shell within a tight latency budget.

The third assertion is the load-bearing one — it is the entire reason this
module exists.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import signal
import time
from types import SimpleNamespace
from typing import Any, Callable

import pytest
from jupyter_client import AsyncKernelManager, AsyncMultiKernelManager
from jupyter_server_nbmodel.execution_stack import ExecutionStack

from hypernote import execution_orchestrator
from hypernote.execution_orchestrator import ExecutionOrchestrator
from hypernote.runtime_manager import RuntimeManager
from hypernote.server.subshell import (
    NBMODEL_PRIVATE_ATTRS,
    cleanup_after_restart,
    connect_before_first_run,
    ensure_subshell,
    has_subshell,
    install_subshell_routing,
    interrupt_subshell,
    register_restart_hook,
    release_stopped_kernels,
    reset_subshell_state,
    validate_nbmodel_internals,
)
from tests.helpers import collect_stream_text
from tests.late_output import LateOutputClient


async def _read_until_parent(channel, request_id: str, timeout: float):
    """Wait for a reply on a kernel client channel matching `request_id`.

    `channel.get_msg(timeout=...)` raises `queue.Empty` when the timeout
    elapses with no message — that is the normal "keep polling" signal
    here. Any other exception (closed channel, malformed message) is a
    real bug and is allowed to propagate so the test fails loud rather
    than converting it into a late TimeoutError.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            msg = await asyncio.wait_for(
                channel.get_msg(timeout=min(remaining, 0.5)),
                timeout=remaining + 0.5,
            )
        except (asyncio.TimeoutError, TimeoutError, queue.Empty):
            continue
        if msg.get("parent_header", {}).get("msg_id") == request_id:
            return msg
    raise TimeoutError(f"no reply for {request_id} within {timeout}s")


@pytest.fixture
async def kernel_setup():
    km = AsyncKernelManager(kernel_name="python3")
    await km.start_kernel()
    client = km.client()
    client.start_channels()
    await client.wait_for_ready()
    try:
        yield km, client
    finally:
        client.stop_channels()
        await km.shutdown_kernel(now=True)


@pytest.fixture
async def kernel_client(kernel_setup):
    _km, client = kernel_setup
    yield client


async def _wait_for_iopub_busy(client, parent_msg_id: str, timeout: float = 5.0):
    """Wait until the kernel reports execution_state=busy for the given parent."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        try:
            msg = await asyncio.wait_for(
                client.iopub_channel.get_msg(timeout=min(remaining, 0.5)),
                timeout=remaining,
            )
        except (asyncio.TimeoutError, TimeoutError):
            continue
        if (
            msg.get("msg_type") == "status"
            and msg.get("parent_header", {}).get("msg_id") == parent_msg_id
            and msg.get("content", {}).get("execution_state") == "busy"
        ):
            return msg
    raise TimeoutError(f"kernel did not report busy for {parent_msg_id} within {timeout}s")


async def test_ensure_subshell_returns_id_for_ipykernel(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    assert isinstance(subshell_id, str)
    assert subshell_id


async def test_ensure_subshell_is_idempotent(kernel_client):
    first = await ensure_subshell(kernel_client)
    second = await ensure_subshell(kernel_client)
    assert first == second


async def test_install_subshell_routing_injects_subshell_id(kernel_client):
    await ensure_subshell(kernel_client)
    install_subshell_routing(kernel_client)

    sent_messages: list[dict] = []
    original_send = kernel_client.shell_channel.send

    def capture(msg, *args, **kwargs):
        # Forward args/kwargs in case a future jupyter_client passes
        # extras (e.g. ident, buffers) — tests should not break across
        # client versions.
        sent_messages.append(msg)
        return original_send(msg, *args, **kwargs)

    kernel_client.shell_channel.send = capture
    try:
        kernel_client.execute("pass")
    finally:
        kernel_client.shell_channel.send = original_send

    assert len(sent_messages) == 1
    header = sent_messages[0]["header"]
    assert header.get("subshell_id") is not None
    assert header["msg_type"] == "execute_request"


async def test_kernel_info_unblocked_while_subshell_busy(kernel_client):
    """The point of this whole module: kernel_info on main shell stays fast."""
    subshell_id = await ensure_subshell(kernel_client)
    assert subshell_id is not None

    install_subshell_routing(kernel_client)

    long_running = "import time; time.sleep(8); print('done')"
    exec_msg_id = kernel_client.execute(long_running, allow_stdin=False)

    # Wait until the kernel actually reports the subshell is busy. Without
    # this, sleeping a fixed interval can pass for the wrong reason — kernel
    # still on main shell, kernel_info trivially fast, but the test never
    # exercised the subshell path.
    await _wait_for_iopub_busy(kernel_client, exec_msg_id, timeout=5.0)

    info_request = kernel_client.session.msg("kernel_info_request", {})
    info_id = info_request["header"]["msg_id"]
    info_start = time.monotonic()
    kernel_client.shell_channel.send(info_request)

    info_reply = await _read_until_parent(kernel_client.shell_channel, info_id, timeout=3.0)
    info_elapsed = time.monotonic() - info_start

    assert info_reply["content"]["status"] == "ok"
    assert info_elapsed < 1.0, (
        f"kernel_info_reply took {info_elapsed:.2f}s — main shell was blocked "
        "even though execute was supposed to be on a subshell."
    )

    # And the execute eventually completes — proves we didn't break execution.
    exec_reply = await _read_until_parent(kernel_client.shell_channel, exec_msg_id, timeout=15.0)
    assert exec_reply["content"]["status"] == "ok"


async def test_reset_subshell_state_drops_cache(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    assert subshell_id is not None

    reset_subshell_state(kernel_client)
    assert not has_subshell(kernel_client)
    new_id = await ensure_subshell(kernel_client)
    assert new_id is not None
    assert new_id != subshell_id


class _StubKernelManager:
    """Minimal stand-in for MultiKernelManager.add_restart_callback."""

    def __init__(self):
        self.callbacks: list[tuple[str, Callable[[], None], str]] = []

    def add_restart_callback(self, kernel_id, callback, event="restart"):
        self.callbacks.append((kernel_id, callback, event))


async def test_interrupt_subshell_terminates_busy_cell(kernel_client):
    """The point of this test: ipykernel's interrupt_request ignores subshell_id
    and only interrupts the main thread. We work around that by raising
    KeyboardInterrupt in the subshell thread via PyThreadState_SetAsyncExc.
    """
    subshell_id = await ensure_subshell(kernel_client)
    assert subshell_id is not None
    install_subshell_routing(kernel_client)

    long_code = "import time\nfor i in range(20):\n    time.sleep(1)\nprint('did NOT interrupt')\n"
    exec_msg_id = kernel_client.execute(long_code, allow_stdin=False)
    await _wait_for_iopub_busy(kernel_client, exec_msg_id, timeout=5.0)

    interrupt_start = time.monotonic()
    await interrupt_subshell(kernel_client, subshell_id)

    exec_reply = await _read_until_parent(kernel_client.shell_channel, exec_msg_id, timeout=5.0)
    interrupt_elapsed = time.monotonic() - interrupt_start

    assert exec_reply["content"]["status"] == "error"
    assert exec_reply["content"].get("ename") == "KeyboardInterrupt"
    assert interrupt_elapsed < 3.0, (
        f"interrupt took {interrupt_elapsed:.2f}s — should be sub-second"
    )


async def _run_in_subshell(client, code: str, timeout: float = 5.0) -> dict:
    msg_id = client.execute(code, allow_stdin=False)
    return await _read_until_parent(client.shell_channel, msg_id, timeout=timeout)


async def _wait_for_stream(client, parent_msg_id: str, timeout: float = 5.0) -> None:
    async def read() -> None:
        while True:
            msg = await client.iopub_channel.get_msg(timeout=timeout)
            if msg["msg_type"] == "stream" and msg["parent_header"].get("msg_id") == parent_msg_id:
                return

    await asyncio.wait_for(read(), timeout=timeout)


async def test_interrupt_leaves_an_idle_subshell_usable(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    install_subshell_routing(kernel_client)
    assert (await _run_in_subshell(kernel_client, "value = 1"))["content"]["status"] == "ok"

    await interrupt_subshell(kernel_client, subshell_id)

    reply = await _run_in_subshell(kernel_client, "assert value == 1")
    assert reply["content"]["status"] == "ok"


_DELIVER_INTERRUPTS_LATE = """
import ctypes, time
_deliver = ctypes.pythonapi.PyThreadState_SetAsyncExc
def _deliver_late(ident, exception):
    if exception is not None:
        time.sleep(1.5)
    return _deliver(ident, exception)
ctypes.pythonapi.PyThreadState_SetAsyncExc = _deliver_late
"""


async def test_interrupt_that_lands_as_the_cell_ends_leaves_the_subshell_usable(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    install_subshell_routing(kernel_client)
    await _run_in_subshell(kernel_client, _DELIVER_INTERRUPTS_LATE)
    exec_msg_id = kernel_client.execute(
        "import time\nprint('started', flush=True)\ntime.sleep(0.5)", allow_stdin=False
    )
    await _wait_for_stream(kernel_client, exec_msg_id)

    await interrupt_subshell(kernel_client, subshell_id)

    await _read_until_parent(kernel_client.shell_channel, exec_msg_id, timeout=5.0)
    following = await _run_in_subshell(kernel_client, "pass")
    assert following["content"]["status"] == "ok"


async def test_interrupt_stops_a_cell_that_is_awaiting(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    install_subshell_routing(kernel_client)
    exec_msg_id = kernel_client.execute(
        "import asyncio\nprint('started', flush=True)\nawait asyncio.sleep(20)",
        allow_stdin=False,
    )
    await _wait_for_stream(kernel_client, exec_msg_id)

    await interrupt_subshell(kernel_client, subshell_id)

    reply = await _read_until_parent(kernel_client.shell_channel, exec_msg_id, timeout=5.0)
    assert reply["content"]["status"] == "error"
    following = await _run_in_subshell(kernel_client, "pass")
    assert following["content"]["status"] == "ok"


async def test_interrupt_reaches_the_subshell_while_the_main_shell_is_busy(kernel_client):
    subshell_id = await ensure_subshell(kernel_client)
    main_shell_execute = kernel_client.execute
    install_subshell_routing(kernel_client)
    busy_loop = "import time\nprint('started', flush=True)\nfor _ in range(160): time.sleep(0.05)"
    main_msg_id = main_shell_execute(busy_loop, allow_stdin=False)
    await _wait_for_stream(kernel_client, main_msg_id)
    exec_msg_id = kernel_client.execute(busy_loop, allow_stdin=False)
    await _wait_for_stream(kernel_client, exec_msg_id)

    await interrupt_subshell(kernel_client, subshell_id)

    reply = await _read_until_parent(kernel_client.shell_channel, exec_msg_id, timeout=3.0)
    assert reply["content"]["ename"] == "KeyboardInterrupt"


def test_cleanup_after_restart_evicts_nbmodel_state():
    """After explicit restart, nbmodel's stale per-kernel state is cleared so
    the next execute rebuilds against the new kernel process.
    """

    class _StubClient:
        def __init__(self):
            self.stop_calls = 0
            self._hypernote_subshell_id = "old-subshell"
            self._hypernote_routing_installed = True
            self._hypernote_restart_hook_installed = True

        def stop_channels(self):
            self.stop_calls += 1

    class _StubWorker:
        def __init__(self):
            self.cancelled = 0

        def done(self):
            return False

        def cancel(self):
            self.cancelled += 1

    class _StubStack:
        def __init__(self, kernel_id, client, worker):
            # nbmodel's name-mangled attributes: _ExecutionStack__<name>
            self._ExecutionStack__kernel_clients = {kernel_id: client}
            self._ExecutionStack__workers = {kernel_id: worker}
            self._ExecutionStack__tasks = {kernel_id: object()}
            self._ExecutionStack__execution_results = {kernel_id: object()}
            self._ExecutionStack__pending_inputs = {kernel_id: object()}

    kernel_id = "k1"
    client = _StubClient()
    worker = _StubWorker()
    stack = _StubStack(kernel_id, client, worker)

    cleanup_after_restart(stack, kernel_id)

    assert worker.cancelled == 1
    assert client.stop_calls == 1
    assert kernel_id not in stack._ExecutionStack__kernel_clients
    assert kernel_id not in stack._ExecutionStack__workers
    assert kernel_id not in stack._ExecutionStack__tasks
    assert kernel_id not in stack._ExecutionStack__execution_results
    assert kernel_id not in stack._ExecutionStack__pending_inputs
    assert not has_subshell(client)
    assert not getattr(client, "_hypernote_routing_installed", False)
    assert not getattr(client, "_hypernote_restart_hook_installed", False)


def test_validate_nbmodel_internals_fails_on_missing_attrs():
    """Refuse startup when jupyter_server_nbmodel's private contract changed.

    Without this, `cleanup_after_restart` silently no-ops when nbmodel
    renames its name-mangled attributes — the bug returns invisibly.
    """

    class _BareStack:
        pass

    with pytest.raises(RuntimeError, match="incompatible jupyter-server-nbmodel"):
        validate_nbmodel_internals(_BareStack())


def test_validate_nbmodel_internals_accepts_complete_contract():
    """Startup continues when nbmodel internals match expectations."""

    class _CompleteStack:
        pass

    for attr in NBMODEL_PRIVATE_ATTRS:
        setattr(_CompleteStack, attr, {})

    validate_nbmodel_internals(_CompleteStack())


def test_cleanup_after_restart_is_safe_when_kernel_unknown():
    """If the stack has no entry for this kernel, cleanup is a no-op."""

    class _EmptyStack:
        def __init__(self) -> None:
            # Per-instance dicts so concurrent or re-running tests do not
            # share state through class-level mutable attributes.
            self._ExecutionStack__kernel_clients: dict = {}
            self._ExecutionStack__workers: dict = {}
            self._ExecutionStack__tasks: dict = {}
            self._ExecutionStack__execution_results: dict = {}
            self._ExecutionStack__pending_inputs: dict = {}

    cleanup_after_restart(_EmptyStack(), "unknown-kernel")  # should not raise


class _StubRegistry(dict):
    """A kernel manager that only knows which kernels run."""

    def remove_kernel(self, kernel_id: str) -> object:
        return self.pop(kernel_id)


def _stack_with_clients(*kernel_ids: str) -> SimpleNamespace:
    clients = {
        kernel_id: SimpleNamespace(stop_channels=lambda: None, execute_interactive=None)
        for kernel_id in kernel_ids
    }
    return SimpleNamespace(
        _get_client=clients.__getitem__,
        _ExecutionStack__kernel_clients=clients,
        _ExecutionStack__workers={},
    )


def _worker_that_fails() -> SimpleNamespace:
    def done() -> bool:
        raise RuntimeError("the worker broke")

    return SimpleNamespace(done=done)


def test_releasing_stopped_kernels_twice_wraps_the_kernel_manager_once():
    registry, stack = _StubRegistry(), _stack_with_clients()

    release_stopped_kernels(stack, registry)
    remove_kernel = registry.remove_kernel
    release_stopped_kernels(stack, registry)

    assert registry.remove_kernel is remove_kernel
    assert remove_kernel.__name__ == "remove_kernel"


def test_removing_a_kernel_releases_its_client_alone():
    registry = _StubRegistry(removed="its manager", running="another manager")
    stack = _stack_with_clients("removed", "running", "unknown to the manager")
    release_stopped_kernels(stack, registry)

    assert registry.remove_kernel("removed") == "its manager"

    assert list(stack._ExecutionStack__kernel_clients) == ["running", "unknown to the manager"]


def test_a_failed_release_does_not_break_the_removal_of_a_kernel(caplog):
    registry, stack = _StubRegistry(broken="its manager"), _stack_with_clients("broken")
    stack._ExecutionStack__workers["broken"] = _worker_that_fails()
    release_stopped_kernels(stack, registry)

    assert registry.remove_kernel("broken") == "its manager"

    assert "could not release the client of stopped kernel broken" in caplog.text
    assert "the worker broke" in caplog.text


def test_a_failed_release_does_not_stop_a_new_kernels_client(caplog):
    registry = _StubRegistry(new="its manager")
    stack = _stack_with_clients("broken", "gone", "new")
    client = stack._ExecutionStack__kernel_clients["new"]
    stack._ExecutionStack__workers["broken"] = _worker_that_fails()
    connect_before_first_run(stack, registry)

    assert stack._get_client("new") is client

    assert "gone" not in stack._ExecutionStack__kernel_clients
    assert "could not release the client of stopped kernel broken" in caplog.text


def test_cleanup_after_restart_accepts_a_client_without_a_context(caplog):
    caplog.set_level(logging.DEBUG, logger="hypernote.server.subshell")
    stack = _stack_with_clients("k1")
    client = stack._ExecutionStack__kernel_clients["k1"]
    client._created_context, client.context = True, None

    cleanup_after_restart(stack, "k1")

    assert stack._ExecutionStack__kernel_clients == {}
    assert "could not stop_channels" not in caplog.text


async def test_restart_hook_evicts_the_dead_kernels_client(kernel_client):
    await ensure_subshell(kernel_client)
    install_subshell_routing(kernel_client)
    stack = SimpleNamespace(_ExecutionStack__kernel_clients={"test-kernel": kernel_client})

    km_stub = _StubKernelManager()
    register_restart_hook(km_stub, "test-kernel", kernel_client, stack)
    register_restart_hook(km_stub, "test-kernel", kernel_client, stack)
    assert len(km_stub.callbacks) == 1
    kernel_id, callback, event = km_stub.callbacks[0]
    assert kernel_id == "test-kernel"
    assert event == "restart"

    callback()

    assert stack._ExecutionStack__kernel_clients == {}
    assert not has_subshell(kernel_client)


@pytest.fixture
async def new_kernel():
    """A kernel that has only just started, with nbmodel and Hypernote both on it."""
    manager = AsyncMultiKernelManager()
    kernel_id = await manager.start_kernel(kernel_name="python3")
    stack = ExecutionStack(manager, None)
    connect_before_first_run(stack, manager)
    release_stopped_kernels(stack, manager)
    orchestrator: Any = ExecutionOrchestrator(None, RuntimeManager(None, manager), stack, None)
    try:
        yield manager.get_kernel(kernel_id), kernel_id, stack, orchestrator
    finally:
        cleanup_after_restart(stack, kernel_id)
        await manager.shutdown_all(now=True)


async def _printed(stack, kernel_id: str, uid: str) -> list[str]:
    deadline = time.monotonic() + 15
    while (result := stack.get(kernel_id, uid)) is None:
        assert time.monotonic() < deadline, "the Lab cell never got its result"
        await asyncio.sleep(0.1)
    return collect_stream_text(json.loads(result["outputs"])).split()


@pytest.mark.parametrize("first", ["lab", "hypernote"])
async def test_a_job_that_gives_up_on_a_slow_kernel_leaves_lab_cells_waiting(
    new_kernel, monkeypatch, first
):
    kernel, kernel_id, stack, orchestrator = new_kernel
    monkeypatch.setattr(execution_orchestrator, "KERNEL_READY_TIMEOUT_SECONDS", 2.0)
    os.kill(kernel.provisioner.pid, signal.SIGSTOP)
    if first == "hypernote":
        job = asyncio.create_task(orchestrator._ensure_kernel_client_ready(kernel_id))
        await asyncio.sleep(0.5)
    cells = [stack.put(kernel_id, f"print('{n}-1')\nprint('{n}-2')") for n in ("a", "b")]
    if first == "lab":
        await asyncio.sleep(0.5)
        job = asyncio.create_task(orchestrator._ensure_kernel_client_ready(kernel_id))

    with pytest.raises(RuntimeError, match="did not answer within 2 seconds"):
        await job
    await asyncio.sleep(0.5)
    os.kill(kernel.provisioner.pid, signal.SIGCONT)

    printed = [await _printed(stack, kernel_id, uid) for uid in cells]
    assert printed == [["a-1", "a-2"], ["b-1", "b-2"]]
    await orchestrator._ensure_kernel_client_ready(kernel_id)


async def test_first_cell_connects_when_an_old_answer_opened_the_channels(new_kernel):
    kernel, kernel_id, stack, _orchestrator = new_kernel
    kernel.client_factory = LateOutputClient
    with pytest.raises(KeyError):
        await stack.send_input(kernel_id, "an answer from before a restart")
    assert stack._get_client(kernel_id).channels_running

    cell = stack.put(kernel_id, "print('a-1')\nprint('a-2')")

    assert await _printed(stack, kernel_id, cell) == ["a-1", "a-2"]


async def test_a_restart_ends_every_wait_for_the_old_kernel(new_kernel):
    kernel, kernel_id, stack, orchestrator = new_kernel
    os.kill(kernel.provisioner.pid, signal.SIGSTOP)
    before = asyncio.all_tasks()
    stack.put(kernel_id, "print(1)")
    job = asyncio.create_task(orchestrator._ensure_kernel_client_ready(kernel_id))
    await asyncio.sleep(0.5)
    waiting = asyncio.all_tasks() - before

    cleanup_after_restart(stack, kernel_id)

    _, pending = await asyncio.wait(waiting, timeout=3)
    assert not pending
    with pytest.raises(RuntimeError, match="died or was restarted"):
        await job


@pytest.mark.parametrize("ending", ["stopped", "died", "dropped by a gateway"])
async def test_a_kernel_that_is_gone_keeps_no_client_and_a_running_one_keeps_its_own(
    new_kernel, ending
):
    _kernel, running_id, stack, orchestrator = new_kernel
    manager = orchestrator._runtime_mgr.kernel_manager
    gone_id = await manager.start_kernel(kernel_name="python3")
    for kernel_id in (running_id, gone_id):
        assert await _printed(stack, kernel_id, stack.put(kernel_id, "print('ran')")) == ["ran"]
    running_client, gone_client = stack._get_client(running_id), stack._get_client(gone_id)

    if ending == "stopped":
        await manager.shutdown_kernel(gone_id, now=True)
    else:
        kernel = manager.get_kernel(gone_id)
        await kernel.shutdown_kernel(now=True)
        if ending == "died":
            manager.remove_kernel(gone_id)
        else:
            manager._kernels.pop(gone_id)
            next_id = await manager.start_kernel(kernel_name="python3")
            stack._get_client(next_id)

    assert gone_client.context.closed
    assert not gone_client.channels_running
    for name in ("kernel_clients", "workers", "tasks", "execution_results", "pending_inputs"):
        assert gone_id not in getattr(stack, f"_ExecutionStack__{name}"), name
    assert stack._get_client(running_id) is running_client
    cell = stack.put(running_id, "print('still', 'here')")
    assert await _printed(stack, running_id, cell) == ["still", "here"]
