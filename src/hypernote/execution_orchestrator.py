"""Thin job service over Jupyter's ExecutionStack.

Hypernote does not own notebook execution semantics. It owns parent-job
tracking, actor attribution, and room-aware lifecycle coordination around
Jupyter's server-side execution path.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import shlex
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from jupyter_core.utils import ensure_async
from jupyter_server_ydoc.handlers import YDocWebSocketHandler
from jupyter_server_ydoc.rooms import DocumentRoom
from jupyter_server_ydoc.utils import encode_file_path, room_id_from_encoded_path
from pycrdt import Map

from hypernote.actor_ledger import ActorType, Job, JobAction, JobStatus, Ledger
from hypernote.errors import StaleCellError
from hypernote.observation import hash_json, hash_text, summarize_output
from hypernote.runtime_manager import (
    KernelDiedError,
    NotebookRoom,
    RuntimeManager,
    RuntimeState,
)
from hypernote.server.subshell import (
    cleanup_after_restart,
    clear_ended_input_request,
    connect_client,
    ensure_subshell,
    install_subshell_routing,
    interrupt_subshell,
)

logger = logging.getLogger(__name__)

KERNEL_READY_TIMEOUT_SECONDS = 30.0
KERNEL_CHECK_SECONDS = 1.0
DEAD_KERNEL_GRACE_SECONDS = 10.0


class DuplicateCellIdError(ValueError):
    """Raised when a new cell asks for an id the notebook already uses."""

    def __init__(self, cell_id: str) -> None:
        super().__init__(
            f"Cell id '{cell_id}' already exists. "
            "Replace that cell's source, or insert with a new id."
        )


class NotCodeCellError(ValueError):
    """Raised when a markdown or raw cell is asked to do what only code cells do."""

    def __init__(self, cell_id: str, cell_type: str) -> None:
        super().__init__(f"Cell '{cell_id}' is a {cell_type} cell, not code")


@dataclass(frozen=True)
class WriteGuard:
    """Refuses a write to a cell whose current text its writer does not know.

    The text a write names wins over the last read of its actor id, which others may share."""

    notebook_id: str
    actor_id: str
    cell_id: str
    last_read_hash: str | None
    expected_source_hash: str | None = None

    @property
    def known_source_hash(self) -> str:
        """The text the writer knows: a cell it never read may only be written while empty."""
        if self.expected_source_hash is not None:
            return self.expected_source_hash
        return hash_text("") if self.last_read_hash is None else self.last_read_hash

    def require_current(self, source: str) -> None:
        """Raise unless the cell still has the text its writer knows."""
        if self.known_source_hash == hash_text(source):
            return
        if self.expected_source_hash is not None:
            reason = f"Cell '{self.cell_id}' no longer has the text '{self.actor_id}' expects"
        elif self.last_read_hash is None:
            reason = (
                f"'{self.actor_id}' has not read all of cell '{self.cell_id}' "
                "since this server started"
            )
        else:
            reason = f"Cell '{self.cell_id}' changed after '{self.actor_id}' last read all of it"
        path, cell_id = shlex.quote(self.notebook_id), shlex.quote(self.cell_id)
        raise StaleCellError(
            f"{reason}, so nothing was written. Read it with "
            f"`hypernote cat {path} --cell {cell_id} --full` or "
            f"`nb.cells[{self.cell_id!r}].source`, make your change to that text, and retry.\n"
            f"Current text of cell '{self.cell_id}' (source hash {hash_text(source)}):\n{source}",
            cell_id=self.cell_id,
            current_source=source,
        )


class SharedNotebookAccessor:
    """Read and mutate notebook state through the shared YDoc model."""

    def __init__(self, ydoc_extension: Any, contents_manager: Any):
        if ydoc_extension is None:
            raise RuntimeError("Shared document rooms are unavailable without jupyter_server_ydoc")
        self._ydoc_extension = ydoc_extension
        self._contents_manager = contents_manager

    async def get_notebook_model(
        self,
        notebook_id: str,
        *,
        content: bool = True,
    ) -> dict[str, Any]:
        if not content:
            return await ensure_async(self._contents_manager.get(notebook_id, content=False))

        await ensure_async(self._contents_manager.get(notebook_id, content=False))

        room = await self.get_document_room(notebook_id)
        model: dict[str, Any] = {"path": notebook_id, "type": "notebook"}
        model["content"] = await room._document.aget()
        return model

    async def create_notebook(self, notebook_id: str, model: dict[str, Any]) -> dict[str, Any]:
        cell_ids: set[str] = set()
        for cell in model.get("content", {}).get("cells", []):
            _set_code_fields(cell)
            cell_id = cell.get("id")
            if cell_id in cell_ids:
                raise DuplicateCellIdError(cell_id)
            if cell_id is not None:
                cell_ids.add(cell_id)
        dir_path = str(PurePosixPath(notebook_id).parent)
        created = await ensure_async(
            self._contents_manager.new_untitled(
                path="" if dir_path == "." else dir_path,
                type="notebook",
                ext=".ipynb",
            )
        )
        if created["path"] != notebook_id:
            created = await ensure_async(
                self._contents_manager.rename_file(created["path"], notebook_id)
            )
        await ensure_async(self._contents_manager.save(model, notebook_id))
        room = await self.get_document_room(notebook_id)
        await room.initialize()
        await self._save_room(room)
        return await self.get_notebook_model(notebook_id, content=True)

    async def get_cell_source(self, notebook_id: str, cell_id: str) -> str:
        await self.ensure_document_room(notebook_id)
        ycell = await self.get_ycell(notebook_id, cell_id)
        if ycell is not None:
            _require_code(ycell)
            source = ycell["source"]
            return source.to_py() if hasattr(source, "to_py") else str(source)

        raise ValueError(f"Cell {cell_id} not found in notebook {notebook_id}")

    async def require_code_cells(self, notebook_id: str, cell_ids: list[str]) -> None:
        room = await self.get_document_room(notebook_id)
        for ycell in room._document.ycells:
            if ycell["id"] in cell_ids:
                _require_code(ycell)

    async def get_ycell(self, notebook_id: str, cell_id: str) -> Map | None:
        room = await self.get_document_room(notebook_id)
        notebook = room._document

        matches = [ycell for ycell in notebook.ycells if ycell["id"] == cell_id]
        if not matches:
            return None
        if len(matches) > 1:
            logger.warning("Multiple cells found for %s in %s; using first", cell_id, notebook_id)
        return matches[0]

    async def list_cells(
        self,
        notebook_id: str,
        *,
        summary: bool = False,
        max_output_chars: int = 400,
    ) -> list[dict[str, Any]]:
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        cells = []
        for idx in range(len(notebook.ycells)):
            cell = notebook.get_cell(idx)
            raw_outputs = cell.get("outputs", [])
            outputs = (
                [
                    summarize_output(
                        output,
                        max_chars=max_output_chars,
                        preserve_lines=True,
                    )
                    for output in raw_outputs
                ]
                if summary
                else raw_outputs
            )
            source = _cell_source(cell)
            cells.append(
                {
                    "id": cell["id"],
                    "type": cell.get("cell_type", "code"),
                    "source": source,
                    "index": idx,
                    "execution_count": cell.get("execution_count"),
                    "outputs": outputs,
                    "metadata": cell.get("metadata", {}),
                    **(
                        {
                            "source_hash": hash_text(source),
                            "outputs_hash": hash_json(raw_outputs),
                        }
                        if summary
                        else {}
                    ),
                }
            )
        return cells

    async def get_cell(self, notebook_id: str, cell_id: str) -> dict[str, Any]:
        model = await self.get_notebook_model(notebook_id, content=True)
        for cell in model["content"].get("cells", []):
            if cell.get("id") == cell_id:
                return cell
        raise ValueError(f"Cell {cell_id} not found in notebook {notebook_id}")

    async def cell_ids(self, notebook_id: str) -> set[str]:
        """The ids of the cells in a notebook that exists; a missing one raises."""
        await ensure_async(self._contents_manager.get(notebook_id, content=False))
        room = await self.get_document_room(notebook_id)
        return {ycell["id"] for ycell in room._document.ycells}

    async def get_kernelspec_name(self, notebook_id: str) -> str:
        model = await self.get_notebook_model(notebook_id, content=True)
        metadata = model.get("content", {}).get("metadata", {})
        kernelspec = metadata.get("kernelspec", {})
        return str(kernelspec.get("name") or "python3")

    async def insert_cell(
        self,
        notebook_id: str,
        cell: dict[str, Any],
        *,
        before: str | None = None,
        after: str | None = None,
    ) -> dict[str, Any]:
        _validate_position(before=before, after=after)
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        if any(ycell["id"] == cell["id"] for ycell in notebook.ycells):
            raise DuplicateCellIdError(cell["id"])
        index = _resolve_insert_index(notebook.ycells, before=before, after=after)
        _set_code_fields(cell)
        ycell = notebook.create_ycell(cell)
        if index >= len(notebook.ycells):
            notebook.ycells.append(ycell)
        else:
            notebook.ycells.insert(index, ycell)
        _assign_position_keys_ycells(notebook.ycells)
        await self._save_room(room)
        return await self.get_cell(notebook_id, cell["id"])

    async def replace_cell_source(
        self,
        notebook_id: str,
        cell_id: str,
        source: str,
        *,
        guard: WriteGuard | None = None,
    ) -> dict[str, Any]:
        """Rewrite the cell's own text, so what a person is typing in it right now stays."""
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        index = await self._writable_cell_index(room, cell_id, guard)
        ycell = notebook.ycells[index]
        with ycell.doc.transaction():
            text = ycell["source"]
            text.clear()
            text += source
            if ycell["cell_type"] != "code":
                ycell.pop("outputs", None)
                ycell.pop("execution_count", None)
        _assign_position_keys_ycells(notebook.ycells)
        await self._save_room(room)
        return await self.get_cell(notebook_id, cell_id)

    async def delete_cell(
        self,
        notebook_id: str,
        cell_id: str,
        *,
        guard: WriteGuard | None = None,
    ) -> None:
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        index = await self._writable_cell_index(room, cell_id, guard)
        notebook.ycells.pop(index)
        _assign_position_keys_ycells(notebook.ycells)
        await self._save_room(room)

    async def move_cell(
        self,
        notebook_id: str,
        cell_id: str,
        *,
        before: str | None = None,
        after: str | None = None,
        guard: WriteGuard | None = None,
    ) -> dict[str, Any]:
        _validate_position(before=before, after=after)
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        index = await self._writable_cell_index(room, cell_id, guard)
        target = _resolve_insert_index(notebook.ycells, before=before, after=after)
        if target > index:
            target -= 1
        if target != index:
            cell = notebook.ycells[index].to_py()
            _set_code_fields(cell)
            moved = notebook.create_ycell(cell)
            with notebook.ycells.doc.transaction():
                notebook.ycells.pop(index)
                notebook.ycells.insert(target, moved)
                _assign_position_keys_ycells(notebook.ycells)
            await self._save_room(room)
        return await self.get_cell(notebook_id, cell_id)

    async def clear_outputs(
        self,
        notebook_id: str,
        cell_id: str,
        *,
        guard: WriteGuard | None = None,
    ) -> dict[str, Any]:
        room = await self.get_document_room(notebook_id)
        notebook = room._document
        index = await self._writable_cell_index(room, cell_id, guard)
        ycell = notebook.ycells[index]
        _require_code(ycell)
        with ycell.doc.transaction():
            ycell["outputs"].clear()
            ycell["execution_count"] = None
        _assign_position_keys_ycells(notebook.ycells)
        await self._save_room(room)
        return await self.get_cell(notebook_id, cell_id)

    async def record_kernel_death(self, notebook_id: str, cell_id: str, reason: str) -> None:
        """End the cell in the document, where the dead kernel cannot."""
        ycell = await self.get_ycell(notebook_id, cell_id)
        if ycell is None:
            return
        with ycell.doc.transaction():
            ycell["outputs"].append(
                {
                    "output_type": "error",
                    "ename": "KernelDied",
                    "evalue": reason,
                    "traceback": [f"KernelDied: {reason}"],
                }
            )
            ycell["execution_state"] = "idle"
        await self.flush_document(notebook_id)

    async def flush_document(self, notebook_id: str) -> None:
        room = await self.get_document_room(notebook_id)
        await self._save_room(room)

    async def ensure_document_room(self, notebook_id: str) -> str:
        room = await self.get_document_room(notebook_id)
        return room.room_id

    async def get_document_room(self, notebook_id: str) -> DocumentRoom:
        file_id_manager = self._ydoc_extension.serverapp.web_app.settings["file_id_manager"]
        file_id = file_id_manager.index(notebook_id)
        encoded = encode_file_path("json", "notebook", file_id)
        room_id = room_id_from_encoded_path(encoded)
        server = self._ydoc_extension.ywebsocket_server
        if not server.started.is_set():
            asyncio.create_task(server.start())
            await server.started.wait()
        room_locks = YDocWebSocketHandler._room_locks
        async with room_locks.setdefault(room_id, asyncio.Lock()):
            room = await self._open_document_room(server, room_id, file_id)
            await room.initialize()
        await _add_missing_cell_ids(room)
        return room

    async def _open_document_room(self, server: Any, room_id: str, file_id: str) -> DocumentRoom:
        if server.room_exists(room_id):
            room = await server.get_room(room_id)
            if isinstance(room, DocumentRoom):
                return room
            raise RuntimeError(f"Room {room_id} is not a DocumentRoom")

        file_loader = self._ydoc_extension.file_loaders[file_id]
        updates_file_path = f".notebook:{file_id}.y"
        ystore = server.ystore_class(path=updates_file_path, log=self._ydoc_extension.log)
        room = DocumentRoom(
            room_id,
            "json",
            "notebook",
            file_loader,
            self._ydoc_extension.serverapp.event_logger,
            ystore,
            self._ydoc_extension.log,
            save_delay=self._ydoc_extension.document_save_delay,
        )
        await server.start_room(room)
        server.add_room(room_id, room)
        return room

    async def _writable_cell_index(
        self,
        room: DocumentRoom,
        cell_id: str,
        guard: WriteGuard | None,
    ) -> int:
        """Find the cell to change, once its guard has seen the text it holds now.

        The caller must change it before it awaits: an edit could come in between."""
        ycells = room._document.ycells
        if guard is None:
            return _find_ycell_index(ycells, cell_id)
        file_loader = getattr(room, "_file", None)
        if file_loader is not None:
            await file_loader.maybe_notify()
        index = _find_ycell_index(ycells, cell_id)
        guard.require_current(str(ycells[index]["source"]))
        return index

    async def _save_room(self, room: DocumentRoom) -> None:
        save_task = room._save_to_disc()
        if save_task is not None:
            await save_task


class ExecutionOrchestrator:
    """Hypernote job service over Jupyter's ExecutionStack."""

    def __init__(
        self,
        ledger: Ledger,
        runtime_mgr: RuntimeManager,
        execution_stack: Any,
        notebook_accessor: SharedNotebookAccessor,
    ):
        self._ledger = ledger
        self._runtime_mgr = runtime_mgr
        self._stack = execution_stack
        self._notebook = notebook_accessor
        self._awaiting_input_signatures: dict[str, str] = {}
        self._resumed_input_signatures: dict[str, str] = {}
        self._job_tasks: set[asyncio.Task[None]] = set()
        self._interrupted_at: dict[str, float] = {}

    @property
    def ledger(self) -> Ledger:
        return self._ledger

    @property
    def runtime_manager(self) -> RuntimeManager:
        return self._runtime_mgr

    @property
    def notebook_accessor(self) -> SharedNotebookAccessor:
        return self._notebook

    async def queue_execution(
        self,
        notebook_id: str,
        cell_ids: list[str],
        actor_id: str,
        actor_type: ActorType,
        *,
        kernel_name: str | None = None,
    ) -> Job:
        desired_kernel_name = await self.resolve_kernel_name(
            notebook_id,
            explicit_kernel_name=kernel_name,
        )
        await self._notebook.require_code_cells(notebook_id, cell_ids)
        room = await self._runtime_mgr.ensure_room(
            notebook_id,
            kernel_name=desired_kernel_name,
        )
        job = await self._ledger.create_job(
            notebook_id=notebook_id,
            actor_id=actor_id,
            actor_type=actor_type,
            action=JobAction.EXECUTE,
            target_cells=json.dumps(cell_ids),
            runtime_id=room.room_id,
        )
        self._runtime_mgr.mark_job_started(notebook_id, job.job_id)
        task = asyncio.create_task(self._run_job(job, room, cell_ids, actor_id, actor_type))
        self._job_tasks.add(task)
        task.add_done_callback(self._job_tasks.discard)
        return job

    async def shutdown(self) -> None:
        """Cancel and drain every job owned by this orchestrator."""
        tasks = tuple(self._job_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job(
        self,
        job: Job,
        room: NotebookRoom,
        cell_ids: list[str],
        actor_id: str,
        actor_type: ActorType,
    ) -> None:
        async with room.job_lock:
            try:
                room = self._require_live_room(
                    job.notebook_id,
                    expected_room_id=room.room_id,
                )
                kernel_id = room.kernel_id
                assert kernel_id is not None
                await self._ledger.update_job_status(
                    job.job_id,
                    JobStatus.RUNNING,
                    runtime_id=room.room_id,
                )
                self._runtime_mgr.touch_activity(room.room_id)

                for cell_id in cell_ids:
                    await self._ensure_kernel_client_ready(kernel_id)
                    source = await self._notebook.get_cell_source(job.notebook_id, cell_id)
                    document_id = await self._notebook.ensure_document_room(job.notebook_id)
                    dispatched_at = time.monotonic()
                    request_uid = self._stack.put(
                        kernel_id,
                        source,
                        {"document_id": document_id, "cell_id": cell_id},
                    )
                    await self._ledger.append_request_uid(job.job_id, request_uid)

                    try:
                        result = await self._poll_request(
                            room.room_id,
                            kernel_id,
                            request_uid,
                            job.job_id,
                        )
                    except KernelDiedError as exc:
                        await self._notebook.record_kernel_death(
                            job.notebook_id, cell_id, str(exc)
                        )
                        raise
                    await self._notebook.flush_document(job.notebook_id)

                    await self._ledger.update_cell_attribution(
                        job.notebook_id,
                        cell_id,
                        executor_id=actor_id,
                        executor_type=actor_type,
                    )

                    if result.get("status") != "ok":
                        interrupted = self._was_interrupted(kernel_id, dispatched_at, result)
                        await self._ledger.update_job_status(
                            job.job_id,
                            JobStatus.INTERRUPTED if interrupted else JobStatus.FAILED,
                        )
                        return

                await self._ledger.update_job_status(job.job_id, JobStatus.SUCCEEDED)
            except Exception:
                logger.exception("Job %s failed", job.job_id)
                await self._ledger.update_job_status(job.job_id, JobStatus.FAILED)
            finally:
                self._runtime_mgr.mark_job_finished(job.notebook_id, job.job_id)
                if room.state == RuntimeState.AWAITING_INPUT:
                    self._runtime_mgr.set_runtime_state(room.room_id, RuntimeState.LIVE_DETACHED)
                else:
                    self._runtime_mgr.touch_activity(room.room_id)

    def _was_interrupted(
        self, kernel_id: str, dispatched_at: float, result: dict[str, Any]
    ) -> bool:
        """Whether an interrupt ended the cell.

        It ends a top-level ``await`` with CancelledError, and aborts a cell still
        queued in the kernel. Both also happen without one.
        """
        errors = {output.get("ename") for output in json.loads(result.get("outputs") or "[]")}
        if "KeyboardInterrupt" in errors:
            return True
        interrupted_at = self._interrupted_at.get(kernel_id)
        return (
            interrupted_at is not None
            and interrupted_at >= dispatched_at
            and ("CancelledError" in errors or result.get("status") == "aborted")
        )

    async def _poll_request(
        self,
        room_id: str,
        kernel_id: str,
        request_uid: str,
        job_id: str,
    ) -> dict[str, Any]:
        last_check = last_alive = time.monotonic()
        while True:
            clear_ended_input_request(self._stack, kernel_id, request_uid)
            try:
                result = self._stack.get(kernel_id, request_uid)
            except ValueError as exc:
                ending = (
                    "died or was restarted"
                    if self._runtime_mgr.has_kernel(kernel_id)
                    else "was shut down"
                )
                raise KernelDiedError(f"The kernel {ending} before this cell finished.") from exc
            input_request = None if result is None else result.get("input_request")
            if result is not None and input_request is None:
                self._awaiting_input_signatures.pop(job_id, None)
                self._resumed_input_signatures.pop(job_id, None)
                self._runtime_mgr.touch_activity(room_id)
                return result

            now = time.monotonic()
            if now - last_check >= KERNEL_CHECK_SECONDS:
                last_check = now
                if await self._runtime_mgr.is_kernel_alive(kernel_id):
                    last_alive = now
                elif not self._runtime_mgr.has_kernel(kernel_id):
                    cleanup_after_restart(self._stack, kernel_id)
                    raise KernelDiedError("The kernel was shut down before this cell finished.")
                elif now - last_alive >= DEAD_KERNEL_GRACE_SECONDS:
                    cleanup_after_restart(self._stack, kernel_id)
                    raise KernelDiedError("The kernel died before this cell finished.")

            if input_request is None:
                await asyncio.sleep(0.1)
                continue
            signature = _input_request_signature(input_request)
            self._awaiting_input_signatures[job_id] = signature
            if self._resumed_input_signatures.get(job_id) != signature:
                await self._ledger.update_job_status(job_id, JobStatus.AWAITING_INPUT)
                self._runtime_mgr.set_runtime_state(room_id, RuntimeState.AWAITING_INPUT)
            await asyncio.sleep(0.25)

    async def get_job(self, job_id: str) -> Job | None:
        return await self._ledger.get_job(job_id)

    async def list_jobs(
        self,
        notebook_id: str | None = None,
        status: JobStatus | None = None,
    ) -> list[Job]:
        return await self._ledger.list_jobs(notebook_id=notebook_id, status=status)

    async def list_active_jobs(self, notebook_id: str) -> list[Job]:
        return await self._ledger.list_active_jobs(notebook_id)

    async def send_stdin(
        self,
        job_id: str,
        value: str,
        actor_id: str,
        actor_type: ActorType,
    ) -> None:
        job = await self._ledger.get_job(job_id)
        if job is None:
            raise ValueError(f"Job {job_id} not found")
        if job.status != JobStatus.AWAITING_INPUT:
            raise ValueError(f"Job {job_id} is {job.status}, not awaiting input")

        if job.runtime_id is None:
            raise ValueError(f"Job {job_id} has no recorded runtime")
        room = self._require_live_room(job.notebook_id, expected_room_id=job.runtime_id)

        await self._stack.send_input(room.kernel_id, value)
        awaiting_signature = self._awaiting_input_signatures.get(job.job_id)
        if awaiting_signature is not None:
            self._resumed_input_signatures[job.job_id] = awaiting_signature
        await self._ledger.create_job(
            notebook_id=job.notebook_id,
            actor_id=actor_id,
            actor_type=actor_type,
            action=JobAction.STDIN_REPLY,
            runtime_id=room.room_id,
            status=JobStatus.SUCCEEDED,
        )
        await self._ledger.update_job_status(job.job_id, JobStatus.RUNNING, runtime_id=room.room_id)
        next_state = (
            RuntimeState.LIVE_ATTACHED if room.attached_clients else RuntimeState.LIVE_DETACHED
        )
        self._runtime_mgr.set_runtime_state(room.room_id, next_state)

    async def interrupt(
        self,
        notebook_id: str,
        actor_id: str,
        actor_type: ActorType,
    ) -> None:
        room = self._require_live_room(notebook_id)
        assert room.kernel_id is not None
        await self.interrupt_kernel(room.kernel_id)
        self._runtime_mgr.touch_activity(room.room_id)
        await self._ledger.create_job(
            notebook_id=notebook_id,
            actor_id=actor_id,
            actor_type=actor_type,
            action=JobAction.INTERRUPT,
            runtime_id=room.room_id,
            status=JobStatus.SUCCEEDED,
        )

    def _require_live_room(
        self,
        notebook_id: str,
        *,
        expected_room_id: str | None = None,
    ) -> NotebookRoom:
        room = self._runtime_mgr.get_room_for_notebook(notebook_id)
        if room is None or not room.is_live or room.kernel_id is None:
            raise ValueError(f"Notebook {notebook_id} has no live runtime")
        if expected_room_id is not None and room.room_id != expected_room_id:
            raise ValueError(
                f"Notebook {notebook_id} runtime changed from {expected_room_id} to {room.room_id}"
            )
        return room

    async def interrupt_kernel(self, kernel_id: str) -> None:
        """Stop every cell running on this kernel, whoever started it.

        SIGINT only reaches the main shell, so the subshell gets its own interrupt.
        """
        self._interrupted_at[kernel_id] = time.monotonic()
        await ensure_async(self._runtime_mgr.kernel_manager.interrupt_kernel(kernel_id))
        get_client = getattr(self._stack, "_get_client", None)
        if get_client is None:
            return
        client = get_client(kernel_id)
        subshell_id = getattr(client, "_hypernote_subshell_id", None)
        if subshell_id is not None:
            await interrupt_subshell(client, subshell_id)

    async def get_runtime_status(self, notebook_id: str) -> dict[str, Any]:
        return await self._runtime_mgr.get_runtime_status(notebook_id)

    async def resolve_kernel_name(
        self,
        notebook_id: str,
        *,
        explicit_kernel_name: str | None = None,
    ) -> str:
        if explicit_kernel_name:
            return explicit_kernel_name
        return await self._notebook.get_kernelspec_name(notebook_id)

    async def _ensure_kernel_client_ready(self, kernel_id: str) -> None:
        get_client = getattr(self._stack, "_get_client", None)
        if get_client is None:
            return

        await self._wait_for_kernel_process(kernel_id)
        client = get_client(kernel_id)
        await connect_client(client, kernel_id, self._stack, KERNEL_READY_TIMEOUT_SECONDS)

        # Route Hypernote-driven execute_requests through a kernel subshell so
        # the kernel's main shell stays free for concurrent clients (e.g. a
        # JupyterLab tab opened mid-run sending kernel_info_request).
        subshell_id = await ensure_subshell(client)
        install_subshell_routing(client)
        if subshell_id is None:
            logger.debug(
                "kernel %s does not support subshells; falling back to main shell. "
                "Late-open during long cells will block JupyterLab init for this kernel.",
                kernel_id,
            )

    async def _wait_for_kernel_process(self, kernel_id: str) -> None:
        """Wait out an autorestart, which gives the new process new ports."""
        deadline = time.monotonic() + KERNEL_READY_TIMEOUT_SECONDS
        while not await self._runtime_mgr.is_kernel_alive(kernel_id):
            if not self._runtime_mgr.has_kernel(kernel_id) or time.monotonic() >= deadline:
                raise KernelDiedError(f"Kernel {kernel_id} is not running.")
            await asyncio.sleep(0.1)

    async def list_cells(self, notebook_id: str) -> list[dict[str, Any]]:
        return await self._notebook.list_cells(notebook_id)

    async def create_notebook(self, path: str) -> str:
        dir_path = str(PurePosixPath(path).parent)
        model = await ensure_async(
            self._notebook._contents_manager.new_untitled(
                path="" if dir_path == "." else dir_path,
                type="notebook",
                ext=".ipynb",
            )
        )
        if model["path"] != path:
            model = await ensure_async(
                self._notebook._contents_manager.rename_file(model["path"], path)
            )
        return model["path"]

    async def open_notebook(self, path: str) -> str:
        model = await ensure_async(self._notebook._contents_manager.get(path, content=False))
        return model["path"]


async def _add_missing_cell_ids(room: DocumentRoom) -> None:
    """Upgrade a notebook older than nbformat 4.5, whose cells have no ids, to 4.5.

    The ids come from the cells' text, so reopening the file gives the same ones.
    A tab that has the notebook open may be running a cell by the id its shared
    document already holds, so those are kept.
    """
    notebook = room._document
    meta = notebook.ydoc.get("meta", type=Map)
    if meta.get("nbformat") != 4 or meta.get("nbformat_minor", 5) >= 5:
        return
    # The room does not autosave under this lock, so reading a notebook leaves its file alone.
    async with room._update_lock:
        with notebook.ydoc.transaction():
            if not room.clients:
                copies: Counter[tuple[str, str]] = Counter()
                for ycell in notebook.ycells:
                    content = (ycell["cell_type"], str(ycell["source"]))
                    copies[content] += 1
                    digest = hashlib.sha1(
                        json.dumps([*content, copies[content]]).encode(), usedforsecurity=False
                    )
                    ycell["id"] = digest.hexdigest()[:12]
            meta["nbformat_minor"] = 5


def _set_code_fields(cell: dict[str, Any]) -> None:
    """Give a code cell the fields only code cells have, and take them from any other."""
    if cell.get("cell_type") == "code":
        cell.setdefault("outputs", [])
        cell.setdefault("execution_count", None)
    else:
        cell.pop("outputs", None)
        cell.pop("execution_count", None)


def _require_code(ycell: Map) -> None:
    if ycell["cell_type"] != "code":
        raise NotCodeCellError(ycell["id"], ycell["cell_type"])


def _cell_source(cell: dict[str, Any]) -> str:
    source = cell.get("source", "")
    if isinstance(source, list):
        return "".join(source)
    return str(source)


def _input_request_signature(input_request: Any) -> str:
    return json.dumps(input_request, sort_keys=True, default=str)


def _validate_position(*, before: str | None, after: str | None) -> None:
    if before is not None and after is not None:
        raise ValueError("Specify only one of before= or after=")


def _resolve_insert_index(
    ycells: Any,
    *,
    before: str | None,
    after: str | None,
) -> int:
    if before is None and after is None:
        return len(ycells)
    if before is not None:
        return _find_ycell_index(ycells, before)
    assert after is not None
    return _find_ycell_index(ycells, after) + 1


def _find_ycell_index(ycells: Any, cell_id: str) -> int:
    for index, ycell in enumerate(ycells):
        if ycell["id"] == cell_id:
            return index
    raise ValueError(f"Cell {cell_id} not found")


def _assign_position_keys(cells: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for index, cell in enumerate(cells):
        metadata = dict(cell.get("metadata") or {})
        hypernote_meta = dict(metadata.get("hypernote") or {})
        hypernote_meta["position_key"] = f"{index:09d}"
        metadata["hypernote"] = hypernote_meta
        cell["metadata"] = metadata
    return cells


def _assign_position_keys_ycells(ycells: Any) -> None:
    for index, ycell in enumerate(ycells):
        metadata = ycell.get("metadata")
        if not isinstance(metadata, Map):
            metadata = Map(metadata or {})
            ycell["metadata"] = metadata
            metadata = ycell["metadata"]
        hypernote_meta = metadata.get("hypernote")
        if not isinstance(hypernote_meta, Map):
            hypernote_meta = Map(hypernote_meta or {})
            metadata["hypernote"] = hypernote_meta
            hypernote_meta = metadata["hypernote"]
        hypernote_meta["position_key"] = f"{index:09d}"
