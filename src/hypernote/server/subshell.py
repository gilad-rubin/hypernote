"""Subshell routing for Hypernote-driven kernel execution.

Background: when a Jupyter kernel is busy executing a cell on the main shell
channel, any other shell-channel request from a concurrent client (e.g. a
JupyterLab tab opening mid-run) blocks behind it. JupyterLab's notebook init
issues `kernel_info_request` on shell, so opening Lab while Hypernote is
running a long cell stalls Lab's notebook UI until the cell completes.

ipykernel 7+ supports subshells (JEP 91). A subshell is a separate handler
thread on the kernel side; an `execute_request` whose header includes
`subshell_id` runs there instead of the main shell, leaving the main shell
free to answer `kernel_info_request`, `comm_info_request`, etc. immediately.

This module provides these operations against a `jupyter_client`
`AsyncKernelClient`:

* `connect_before_first_run(execution_stack, kernel_manager)` — makes every
  client nbmodel creates call `connect_client` before it sends its first cell,
  whoever runs it, and registers the restart hook below.
* `connect_client(client, kernel_id, execution_stack, timeout)` — opens a new
  client's channels once the kernel answers, without waiting for the code another
  client runs on the main shell. All callers share one connect task per client.
* `ensure_subshell(client)` — sends `create_subshell_request` on the kernel's
  control channel and caches the returned `subshell_id` on the client. The
  control channel is unblocked by an in-flight `execute_request`, so this
  works even mid-run. It also creates a second subshell that only carries
  interrupts, so a busy main shell cannot delay them, and installs
  `_INTERRUPT_SUPPORT` in the kernel.
* `interrupt_subshell(client, subshell_id)` — stops the cell running in the
  subshell, and does nothing when the subshell is idle. It returns once that is
  done, so it never reaches a cell sent after it.
* `install_subshell_routing(client)` — replaces `client.execute` with a
  variant that injects `header["subshell_id"]` into outgoing
  `execute_request` messages. nbmodel's `_async_execute_interactive` calls
  `self.execute(...)` internally, so it picks up the routing transparently.
* `reset_subshell_state(client)` — clears the cached subshell ids so the next
  `ensure_subshell` requests a fresh one. Required after kernel restart,
  because the old subshell does not survive the new kernel process.
* `release_stopped_kernels(execution_stack, kernel_manager)` — closes the client of
  every kernel that leaves the kernel manager, whoever stopped it.
* `register_restart_hook(kernel_manager, kernel_id, client, execution_stack)` —
  installs a Jupyter kernel-restart callback that calls
  `cleanup_after_restart`, so an autorestart leaves neither a stale subshell id
  nor an nbmodel worker waiting on the dead kernel.

Why monkey-patch instead of subclass? nbmodel constructs the kernel client
via `km.client()` from the per-kernel `KernelManager`, outside Hypernote's
control. Configuring `kernel_manager_class.client_class` globally would
affect every kernel client in the Jupyter Server, including those Hypernote
does not drive. Patching the specific client instance Hypernote uses is the
narrower seam, at the cost of relying on the upstream call shape
`_async_execute_interactive` -> `self.execute(...)`.

The routing is best-effort: if the kernel does not support subshells
(non-IPython kernels), `ensure_subshell` returns `None` and routing falls
back to the main shell.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import queue
import time
import uuid
from collections.abc import Callable, Container
from typing import Any, Protocol

from jupyter_server.gateway.managers import GatewayKernelClient
from jupyter_server_nbmodel.execution_stack import NO_RESULT

logger = logging.getLogger(__name__)

_SUBSHELL_ID_ATTR = "_hypernote_subshell_id"
_INTERRUPT_SUBSHELL_ID_ATTR = "_hypernote_interrupt_subshell_id"
_ROUTING_ATTR = "_hypernote_routing_installed"
_RESTART_HOOK_ATTR = "_hypernote_restart_hook_installed"
_ORIGINAL_EXECUTE_ATTR = "_hypernote_original_execute"
_CONNECT_ON_EXECUTE_ATTR = "_hypernote_connect_on_execute_installed"
_CONNECT_TASK_ATTR = "_hypernote_connect_task"
_RELEASES_CLIENT_ATTR = "_hypernote_releases_client"
_SUBSHELL_TIMEOUT_SECONDS = 5.0
_INTERRUPT_WAIT_SECONDS = 2.0
_PROCESS_TIMEOUT_SECONDS = 10.0

# Private attributes Hypernote reaches into on jupyter_server_nbmodel's
# ExecutionStack. Used by `cleanup_after_restart` and `connect_before_first_run`,
# and verified at extension startup so a name change in nbmodel prevents an
# unsafe partial startup.
NBMODEL_PRIVATE_ATTRS: tuple[str, ...] = (
    "_ExecutionStack__kernel_clients",
    "_ExecutionStack__workers",
    "_ExecutionStack__tasks",
    "_ExecutionStack__execution_results",
    "_ExecutionStack__pending_inputs",
    "_get_client",
)


def validate_nbmodel_internals(execution_stack: Any) -> None:
    """Reject an nbmodel version missing Hypernote's required private seam.

    `cleanup_after_restart` reaches into name-mangled internals of
    `jupyter_server_nbmodel.execution_stack.ExecutionStack`. If nbmodel
    refactors any of those attributes, our cleanup silently no-ops and the
    "Lab Restart leaves the kernel ready" invariant breaks invisibly. Run
    this once at extension startup so a missing attribute prevents the server
    from advertising a restart path that cannot satisfy its contract.
    """
    missing = [name for name in NBMODEL_PRIVATE_ATTRS if not hasattr(execution_stack, name)]
    if missing:
        raise RuntimeError(
            "incompatible jupyter-server-nbmodel: ExecutionStack is missing "
            f"required attributes {missing}; reinstall Hypernote's pinned dependencies"
        )


def connect_before_first_run(execution_stack: Any, kernel_manager: Any) -> None:
    """Make each client nbmodel creates reach its kernel before it sends a cell.

    Why nbmodel needs this: ``dev/current-architecture.md``."""
    get_client = execution_stack._get_client  # noqa: SLF001 - checked at startup

    def get_connecting_client(kernel_id: str) -> Any:
        client = get_client(kernel_id)
        if not hasattr(client, _CONNECT_ON_EXECUTE_ATTR):
            _connect_on_execute(client, kernel_id, execution_stack)
            register_restart_hook(kernel_manager, kernel_id, client, execution_stack)
            evict_stopped_kernels(execution_stack, kernel_manager)
        return client

    execution_stack._get_client = get_connecting_client  # noqa: SLF001


class KernelRegistry(Container[str], Protocol):
    """The part of Jupyter's kernel manager that forgets a stopped kernel."""

    remove_kernel: Callable[[str], object]


def release_stopped_kernels(execution_stack: object, kernel_manager: KernelRegistry) -> None:
    """Close a kernel's nbmodel client as soon as the kernel manager drops the kernel.

    Idempotent. Why it sits on ``remove_kernel``: ``dev/current-architecture.md``."""
    remove_kernel = kernel_manager.remove_kernel
    if getattr(remove_kernel, _RELEASES_CLIENT_ATTR, False):
        return

    @functools.wraps(remove_kernel)
    def remove_and_release(kernel_id: str) -> object:
        removed = remove_kernel(kernel_id)
        if kernel_id in _kernel_clients(execution_stack):
            _release_client(execution_stack, kernel_id)
        return removed

    setattr(remove_and_release, _RELEASES_CLIENT_ATTR, True)
    kernel_manager.remove_kernel = remove_and_release


def evict_stopped_kernels(execution_stack: object, running_kernels: Container[str]) -> None:
    for kernel_id in list(_kernel_clients(execution_stack)):
        if kernel_id not in running_kernels:
            _release_client(execution_stack, kernel_id)


def _kernel_clients(execution_stack: object) -> dict[str, object]:
    return getattr(execution_stack, "_ExecutionStack__kernel_clients")


def _release_client(execution_stack: object, kernel_id: str) -> None:
    """Clean up after a stopped kernel; a failure must not reach Jupyter's own teardown."""
    try:
        cleanup_after_restart(execution_stack, kernel_id)
    except Exception:
        logger.exception("could not release the client of stopped kernel %s", kernel_id)


def _connect_on_execute(client: Any, kernel_id: str, execution_stack: Any) -> None:
    execute_interactive = client.execute_interactive

    async def execute_once_connected(*args: Any, **kwargs: Any) -> dict[str, Any]:
        await connect_client(client, kernel_id, execution_stack)
        return await execute_interactive(*args, **kwargs)

    client.execute_interactive = execute_once_connected
    client._hypernote_connect_on_execute_installed = True  # noqa: SLF001


async def connect_client(
    client: Any, kernel_id: str, execution_stack: Any, timeout: float | None = None
) -> None:
    """Wait for the client's shared connect task, whose success means connected.

    A caller that gives up leaves the task and the other callers waiting."""
    task: asyncio.Task[None] | None = getattr(client, _CONNECT_TASK_ATTR, None)
    if task is None:
        task = asyncio.create_task(_open_channels(client))
        client._hypernote_connect_task = task  # noqa: SLF001

        def evict_if_failed(connecting: asyncio.Task[None]) -> None:
            if not connecting.cancelled() and connecting.exception() is not None:
                cleanup_after_restart(execution_stack, kernel_id)

        task.add_done_callback(evict_if_failed)
    await asyncio.wait({task}, timeout=timeout)
    if not task.done():
        raise RuntimeError(f"The kernel did not answer within {timeout:g} seconds.")
    if task.cancelled():
        raise RuntimeError("The kernel died or was restarted before it was ready.")
    task.result()


async def _open_channels(client: Any) -> None:
    """Open a new client's channels once the kernel answers, and wait for its output.

    A channel opened before the kernel listens connects late, and the kernel drops
    what it sends there until then, such as the question of an ``input()``.

    jupyter_client's ``wait_for_ready`` asks only the main shell, which answers
    between cells. The control channel answers while a cell runs; a kernel that
    ignores the request there still answers on the main shell. Both are asked on
    their own connection, because nbmodel does not send an answer to ``input()``
    while the client has an unread reply.
    """
    if isinstance(client, GatewayKernelClient):
        return
    await _wait_for_process(client)
    connection = _open_connection(client)
    channels = (connection.control_channel, connection.shell_channel)
    opened = False
    try:
        while True:
            for channel in channels:
                channel.send(connection.session.msg("kernel_info_request", {}))
            reply = await _first_reply(channels)
            if reply is None:
                if not await client.is_alive():
                    raise RuntimeError("The kernel died before it was ready.")
            elif opened:
                try:
                    await client.iopub_channel.get_msg(timeout=0.1)
                    return
                except queue.Empty:
                    continue
            else:
                client._handle_kernel_info_reply(reply)  # noqa: SLF001 - sets the protocol version
                client.start_channels()
                opened = True
    finally:
        for channel in channels:
            channel.stop()


async def _wait_for_process(client: Any) -> None:
    """Wait out an autorestart, which may give the new process new ports."""
    deadline = time.monotonic() + _PROCESS_TIMEOUT_SECONDS
    while not await client.is_alive():
        if time.monotonic() >= deadline:
            raise RuntimeError("The kernel is not running.")
        await asyncio.sleep(0.1)
    for name, value in client.parent.get_connection_info().items():
        if name.endswith("_port"):
            setattr(client, name, value)


async def _first_reply(channels: tuple[Any, ...]) -> dict[str, Any] | None:
    for channel in channels:
        try:
            return await channel.get_msg(timeout=0.5)
        except queue.Empty:
            continue
    return None


def _open_connection(client: Any) -> Any:
    """Connect to the client's kernel a second time.

    It needs a session id of its own, because the kernel sends an id's replies to
    one socket.
    """
    info = client.get_connection_info(session=True)
    info["session"].session = uuid.uuid4().hex
    return type(client)(context=client.context, **info)


async def ensure_subshell(client: Any) -> str | None:
    """Ensure the client has an associated subshell, creating one if needed.

    Returns the subshell id, or ``None`` if the kernel does not support
    subshells.
    """
    cached = getattr(client, _SUBSHELL_ID_ATTR, None)
    if cached is not None:
        return cached

    subshell_id = await _create_subshell(client)
    if subshell_id is not None:
        interrupt_subshell_id = await _create_subshell(client)
        await _run_in_subshell(client, interrupt_subshell_id, _INTERRUPT_SUPPORT)
        client._hypernote_interrupt_subshell_id = interrupt_subshell_id  # noqa: SLF001
        client._hypernote_subshell_id = subshell_id  # noqa: SLF001 - intentional patch attr
    return subshell_id


async def _create_subshell(client: Any) -> str | None:
    request = client.session.msg("create_subshell_request", {})
    request_id = request["header"]["msg_id"]
    client.control_channel.send(request)

    deadline = time.monotonic() + _SUBSHELL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        remaining = max(0.0, deadline - time.monotonic())
        try:
            reply = await asyncio.wait_for(
                client.control_channel.get_msg(timeout=remaining),
                timeout=remaining,
            )
        except (asyncio.TimeoutError, TimeoutError):
            break
        except Exception:
            # The module promises "returns None if the kernel does not
            # support subshells" — honour that on any non-timeout error
            # (e.g. zmq socket closed, malformed message) so callers fall
            # back to the main shell instead of seeing an unhandled
            # exception.
            logger.warning(
                "unexpected error reading subshell create reply; falling back to main shell",
                exc_info=True,
            )
            return None
        if reply.get("parent_header", {}).get("msg_id") != request_id:
            continue
        content = reply.get("content", {})
        if content.get("status") != "ok" or "subshell_id" not in content:
            logger.info(
                "subshell create rejected by kernel; falling back to main shell (status=%s)",
                content.get("status"),
            )
            return None
        subshell_id = content["subshell_id"]
        logger.info("subshell created: %s", subshell_id)
        return subshell_id

    logger.warning(
        "subshell create timed out after %ss; falling back to main shell",
        _SUBSHELL_TIMEOUT_SECONDS,
    )
    return None


def install_subshell_routing(client: Any) -> None:
    """Replace ``client.execute`` so outgoing execute_requests target the subshell.

    Idempotent. If no subshell id is present on the client, the patched
    method behaves identically to the original (sends to main shell).
    """
    if getattr(client, _ROUTING_ATTR, False):
        return

    # Stash the upstream execute so callers / tests can revert if needed.
    if not hasattr(client, _ORIGINAL_EXECUTE_ATTR):
        client._hypernote_original_execute = client.execute  # noqa: SLF001 - intentional

    def execute_via_subshell(
        code: str,
        silent: bool = False,
        store_history: bool = True,
        user_expressions: dict[str, Any] | None = None,
        allow_stdin: bool | None = None,
        stop_on_error: bool = True,
    ) -> str:
        if user_expressions is None:
            user_expressions = {}
        if allow_stdin is None:
            allow_stdin = client.allow_stdin
        if not isinstance(code, str):
            raise ValueError(f"code {code!r} must be a string")
        content = {
            "code": code,
            "silent": silent,
            "store_history": store_history,
            "user_expressions": user_expressions,
            "allow_stdin": allow_stdin,
            "stop_on_error": stop_on_error,
        }
        subshell_id = getattr(client, _SUBSHELL_ID_ATTR, None)
        if subshell_id is None:
            msg = client.session.msg("execute_request", content)
        else:
            header = client.session.msg_header("execute_request")
            header["subshell_id"] = subshell_id
            msg = client.session.msg("execute_request", content, header=header)
        client.shell_channel.send(msg)
        return msg["header"]["msg_id"]

    client.execute = execute_via_subshell
    client._hypernote_routing_installed = True  # noqa: SLF001 - intentional patch attr


def reset_subshell_state(client: Any) -> None:
    """Clear cached subshell state on the client (e.g. after kernel restart).

    Routing remains installed; the next `ensure_subshell` call will request a
    new subshell against the new kernel.
    """
    for attr in (_SUBSHELL_ID_ATTR, _INTERRUPT_SUBSHELL_ID_ATTR):
        if hasattr(client, attr):
            delattr(client, attr)


def has_subshell(client: Any) -> bool:
    """Whether the client currently has a cached subshell id."""
    return getattr(client, _SUBSHELL_ID_ATTR, None) is not None


_INTERRUPT_SUPPORT = """\
def _hypernote_install():
    import asyncio, ctypes, sys, threading, time, types
    from IPython import get_ipython

    shell = get_ipython()
    if hasattr(shell, "_hypernote_interrupt"):
        return
    run_code = shell.run_code
    around_user_code = {shell.kernel.dispatch_shell.__code__, shell.run_cell_async.__code__}
    running = set()
    suspended = {}
    raising = []

    def set_exception(ident, exception):
        ctypes.pythonapi.PyThreadState_SetAsyncExc(
            ctypes.c_ulong(ident), exception and ctypes.py_object(exception)
        )

    @types.coroutine
    def run_steps(ident, cell):
        step, value = cell.send, None
        while True:
            try:
                running.add(ident)
                awaited = step(value)
            except StopIteration as done:
                return done.value
            finally:
                running.discard(ident)
                while raising:
                    time.sleep(0.001)
                set_exception(ident, None)
            suspended[ident] = asyncio.current_task()
            try:
                step, value = cell.send, (yield awaited)
            except BaseException as error:
                step, value = cell.throw, error
            finally:
                del suspended[ident]

    def run_interruptible_code(code_obj, result=None, *, async_=False):
        cell = run_code(code_obj, result, async_=async_)
        ident = threading.get_ident()
        if threading.current_thread() is threading.main_thread() or ident in running:
            return cell
        return run_steps(ident, cell)

    def is_between_cells(ident):
        frame = sys._current_frames().get(ident)
        while frame is not None:
            if frame.f_code in around_user_code:
                return False
            frame = frame.f_back
        return True

    def interrupt(thread_name, timeout):
        thread = next((t for t in threading.enumerate() if t.name == thread_name), None)
        deadline = time.monotonic() + timeout
        while thread is not None and time.monotonic() < deadline:
            raising.append(thread.ident)
            try:
                if thread.ident in running:
                    set_exception(thread.ident, KeyboardInterrupt)
                    return
            finally:
                raising.clear()
            task = suspended.get(thread.ident)
            if task is not None:
                task.get_loop().call_soon_threadsafe(task.cancel)
                return
            if is_between_cells(thread.ident):
                return
            time.sleep(0.01)

    shell.run_code = run_interruptible_code
    shell._hypernote_interrupt = interrupt

_hypernote_install()
del _hypernote_install
"""


async def interrupt_subshell(client: Any, subshell_id: str) -> None:
    """Stop the cell running in ``subshell_id``; do nothing when it is idle.

    Returns once the kernel has done so.
    """
    await _run_in_subshell(
        client,
        getattr(client, _INTERRUPT_SUBSHELL_ID_ATTR, None),
        f"get_ipython()._hypernote_interrupt("
        f"{f'subshell-{subshell_id}'!r}, {_INTERRUPT_WAIT_SECONDS})",
    )


async def _run_in_subshell(client: Any, subshell_id: str | None, code: str) -> None:
    """Run Hypernote's own code in the kernel and wait for it to end.

    It has its own connection, because nbmodel reads every reply on ``client``.
    """
    connection = _open_connection(client)
    header = connection.session.msg_header("execute_request")
    if subshell_id is not None:
        header["subshell_id"] = subshell_id
    content = {
        "code": code,
        "silent": True,
        "store_history": False,
        "user_expressions": {},
        "allow_stdin": False,
        "stop_on_error": False,
    }
    channel = connection.shell_channel
    try:
        channel.send(connection.session.msg("execute_request", content, header=header))
        reply = await channel.get_msg(timeout=_SUBSHELL_TIMEOUT_SECONDS)
    except queue.Empty:
        logger.warning("kernel did not answer Hypernote within %ss", _SUBSHELL_TIMEOUT_SECONDS)
        return
    finally:
        channel.stop()
    if reply["content"].get("status") != "ok":
        logger.warning("kernel could not run Hypernote's own code: %s", reply["content"])


def register_restart_hook(
    kernel_manager: Any, kernel_id: str, client: Any, execution_stack: Any
) -> None:
    """Register an autorestarter callback that evicts the dead kernel's state.

    Idempotent per (client, kernel_id) — installs at most once.

    Note: this only fires on the autorestarter's unexpected-death detection.
    Explicit restart via `POST /api/kernels/{id}/restart` does not fire
    these callbacks; that path is handled by the
    `KernelRestartInterceptHandler`, which calls `cleanup_after_restart`.
    """
    if getattr(client, _RESTART_HOOK_ATTR, False):
        return

    add_callback = getattr(kernel_manager, "add_restart_callback", None)
    if add_callback is None:
        # Custom / minimal kernel managers may not expose autorestarter
        # callbacks. The explicit-restart route override still gives us
        # cleanup; the autorestarter case just becomes a no-op for that
        # deployment. Skip silently rather than raising AttributeError
        # from inside nbmodel's _get_client.
        logger.debug(
            "kernel_manager %r has no add_restart_callback; "
            "skipping Hypernote autorestart hook for kernel %s",
            type(kernel_manager).__name__,
            kernel_id,
        )
        return

    def on_restart() -> None:
        logger.info("kernel %s died; evicting its Hypernote/nbmodel state", kernel_id)
        cleanup_after_restart(execution_stack, kernel_id)

    add_callback(kernel_id, on_restart)
    client._hypernote_restart_hook_installed = True  # noqa: SLF001 - intentional patch attr


def clear_ended_input_request(execution_stack: Any, kernel_id: str, request_uid: str) -> None:
    """Drop the input request of a cell that has ended without an answer.

    nbmodel reports the request instead of the cell's result until it is answered,
    so an interrupted ``input()`` would look as if it still waited.
    """
    results = getattr(execution_stack, "_ExecutionStack__execution_results", {})
    pending_inputs = getattr(execution_stack, "_ExecutionStack__pending_inputs", {})
    pending = pending_inputs.get(kernel_id)
    if pending is None or pending.request_id != request_uid:
        return
    if results.get(kernel_id, {}).get(request_uid, NO_RESULT) is not NO_RESULT:
        pending.clear()


def cleanup_after_restart(execution_stack: Any, kernel_id: str) -> None:
    """Tear down nbmodel and Hypernote state for a kernel process that is gone.

    Called from the explicit-restart route override, from the autorestarter
    callback, when a kernel leaves the kernel manager, when a job finds that its
    kernel died, and when a client could not connect because its kernel is gone.
    Never because a caller gave up waiting: the state is shared by everyone who
    uses the kernel.

    nbmodel keeps a kernel client and an asyncio worker task per kernel_id.
    After restart the old client's ZMQ channels point to the dead process and
    the worker is stuck on a read from a dead socket. Without eviction the
    next execute would queue behind the stuck worker and never run.

    We:
      1. Cancel and remove the worker task.
      2. Cancel the cached client's connect task, stop its channels, destroy its ZMQ
         context, whose threads and file descriptors outlive the channels, and remove it.
      3. Reset Hypernote's subshell-id cache on the (now removed) client so
         the next run builds a fresh subshell on the new kernel.
    """
    workers = getattr(execution_stack, "_ExecutionStack__workers", None)
    if workers is not None:
        worker = workers.pop(kernel_id, None)
        if worker is not None and not worker.done():
            try:
                worker.cancel()
            except Exception:
                logger.debug("could not cancel nbmodel worker", exc_info=True)

    clients = getattr(execution_stack, "_ExecutionStack__kernel_clients", None)
    if clients is not None:
        client = clients.pop(kernel_id, None)
        if client is not None:
            connect_task = getattr(client, _CONNECT_TASK_ATTR, None)
            if connect_task is not None:
                connect_task.cancel()
            try:
                client.stop_channels()
                context = getattr(client, "context", None)
                if (
                    getattr(client, "_created_context", False)
                    and context is not None
                    and not context.closed
                ):
                    context.destroy(linger=0)
            except Exception:
                logger.debug("could not stop_channels on stale client", exc_info=True)
            reset_subshell_state(client)
            # Drop the routing-installed flag so the next client (built fresh
            # by nbmodel's _get_client) gets a clean install.
            for attr in (_ROUTING_ATTR, _RESTART_HOOK_ATTR):
                if hasattr(client, attr):
                    try:
                        delattr(client, attr)
                    except Exception:
                        logger.debug(
                            "could not delete attr %s on stale client",
                            attr,
                            exc_info=True,
                        )

    tasks = getattr(execution_stack, "_ExecutionStack__tasks", None)
    if tasks is not None:
        tasks.pop(kernel_id, None)
    results = getattr(execution_stack, "_ExecutionStack__execution_results", None)
    if results is not None:
        results.pop(kernel_id, None)
    pending = getattr(execution_stack, "_ExecutionStack__pending_inputs", None)
    if pending is not None:
        pending.pop(kernel_id, None)

    logger.info("cleared Hypernote/nbmodel state for kernel %s", kernel_id)
