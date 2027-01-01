"""Minimal Hypernote REST handlers."""

from __future__ import annotations

import inspect
import json
import urllib.parse
import uuid
from http import HTTPStatus
from typing import Any, Awaitable, Callable, Iterable, Mapping

import tornado.web
from jupyter_server.base.handlers import APIHandler

from hypernote.actor_ledger import ActorType, JobStatus
from hypernote.errors import StaleCellError
from hypernote.execution_orchestrator import (
    DuplicateCellIdError,
    ExecutionOrchestrator,
    NotCodeCellError,
    WriteGuard,
)
from hypernote.observation import MAX_SUMMARY_OUTPUT_CHARS, hash_text
from hypernote.runtime_manager import RuntimeKernelMismatchError


class BaseHypernoteHandler(APIHandler):
    def initialize(self, get_orchestrator: Callable[[], Awaitable[ExecutionOrchestrator]]) -> None:
        self._get_orchestrator = get_orchestrator

    async def get_orch(self) -> ExecutionOrchestrator:
        return await self._get_orchestrator()

    def get_actor(self) -> tuple[str, ActorType]:
        actor_id = self.request.headers.get("X-Hypernote-Actor-Id", "anonymous")
        actor_type_str = self.request.headers.get("X-Hypernote-Actor-Type", "human")
        actor_type = (
            ActorType(actor_type_str) if actor_type_str in {"human", "agent"} else ActorType.HUMAN
        )
        return actor_id, actor_type

    def get_json_body(self) -> dict[str, Any]:
        try:
            return json.loads(self.request.body) if self.request.body else {}
        except (json.JSONDecodeError, TypeError):
            return {}

    def write_json(self, data: Any, status: int = 200) -> None:
        self.set_status(status)
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(data, default=str))

    @staticmethod
    def decode_notebook_id(notebook_id: str) -> str:
        return urllib.parse.unquote(notebook_id)

    async def record_cell_text(
        self,
        orch: ExecutionOrchestrator,
        notebook_id: str,
        cells: Iterable[Mapping[str, object]],
    ) -> None:
        """Record that this actor now knows the text of these cells: it wrote or was sent it."""
        actor_id, _ = self.get_actor()
        for cell in cells:
            if "id" in cell:
                await orch.ledger.record_cell_read(
                    notebook_id,
                    actor_id,
                    str(cell["id"]),
                    hash_text(_joined_source(cell)),
                )

    async def record_read(
        self,
        orch: ExecutionOrchestrator,
        notebook_id: str,
        cells: Iterable[Mapping[str, object]],
    ) -> None:
        """Count this request as a read, unless its client says that it only peeks."""
        if self.get_query_argument("peek", "0") == "0":
            await self.record_cell_text(orch, notebook_id, cells)

    async def write_guard(
        self, orch: ExecutionOrchestrator, notebook_id: str, cell_id: str
    ) -> WriteGuard:
        actor_id, _ = self.get_actor()
        last_read_hash = await orch.ledger.get_cell_read(notebook_id, actor_id, cell_id)
        return WriteGuard(notebook_id, actor_id, cell_id, last_read_hash)

    def refuse_stale_write(self, refusal: StaleCellError) -> None:
        self.write_json(
            {
                "message": str(refusal),
                "cell_id": refusal.cell_id,
                "current_source": refusal.current_source,
            },
            status=HTTPStatus.CONFLICT,
        )


class ServerDiagnosticsHandler(APIHandler):
    def initialize(self, get_diagnostics: Callable[[], dict[str, str]]) -> None:
        self._get_diagnostics = get_diagnostics

    @tornado.web.authenticated
    async def get(self) -> None:
        self.set_header("Content-Type", "application/json")
        self.finish(json.dumps(self._get_diagnostics(), default=str))


class ExecuteHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        body = self.get_json_body()
        cell_ids = body.get("cell_ids", [])
        if not cell_ids:
            raise tornado.web.HTTPError(400, reason="cell_ids required")
        actor_id, actor_type = self.get_actor()
        orch = await self.get_orch()
        try:
            job = await orch.queue_execution(
                notebook_id,
                cell_ids,
                actor_id,
                actor_type,
                kernel_name=body.get("kernel_name"),
            )
        except RuntimeKernelMismatchError as exc:
            raise tornado.web.HTTPError(409, reason=str(exc)) from exc
        except Exception as exc:
            raise tornado.web.HTTPError(400, reason=str(exc) or exc.__class__.__name__) from exc
        self.write_json(
            {
                "job_id": job.job_id,
                "status": job.status.value,
                "notebook_id": notebook_id,
                "request_uids": job.request_uids,
            },
            status=HTTPStatus.ACCEPTED,
        )


class NotebookDocumentHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        content = self.get_argument("content", "1") != "0"
        orch = await self.get_orch()
        try:
            model = await orch.notebook_accessor.get_notebook_model(notebook_id, content=content)
        except Exception as exc:
            raise tornado.web.HTTPError(404, reason=str(exc)) from exc
        if content:
            await self.record_read(orch, notebook_id, model["content"]["cells"])
        self.write_json(model)

    @tornado.web.authenticated
    async def put(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        body = self.get_json_body()
        try:
            model = await orch.notebook_accessor.create_notebook(notebook_id, body)
        except DuplicateCellIdError as exc:
            raise tornado.web.HTTPError(409, reason=str(exc)) from exc
        except Exception as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc
        await self.record_cell_text(orch, notebook_id, model["content"]["cells"])
        self.write_json(model)


class NotebookCellsHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        view = self.get_argument("view", "full")
        if view not in {"full", "summary"}:
            raise tornado.web.HTTPError(400, reason="view must be 'full' or 'summary'")
        try:
            max_chars = int(self.get_argument("max_chars", "400"))
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason="max_chars must be an integer") from exc
        if max_chars < 1 or max_chars > MAX_SUMMARY_OUTPUT_CHARS:
            raise tornado.web.HTTPError(
                400,
                reason=f"max_chars must be between 1 and {MAX_SUMMARY_OUTPUT_CHARS}",
            )
        orch = await self.get_orch()
        cells = await orch.notebook_accessor.list_cells(
            notebook_id,
            summary=view == "summary",
            max_output_chars=max_chars,
        )
        await self.record_read(orch, notebook_id, cells)
        self.write_json({"cells": cells})

    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        body = self.get_json_body()
        actor_id, actor_type = self.get_actor()
        cell_type = body.get("cell_type", "code")
        cell_id = body.get("id") or uuid.uuid4().hex[:12]
        source = _joined_source(body)
        cell = {
            "id": cell_id,
            "cell_type": cell_type,
            "metadata": body.get("metadata", {}),
            "source": source,
        }
        orch = await self.get_orch()
        try:
            created = await orch.notebook_accessor.insert_cell(
                notebook_id,
                cell,
                before=body.get("before"),
                after=body.get("after"),
            )
        except DuplicateCellIdError as exc:
            raise tornado.web.HTTPError(409, reason=str(exc)) from exc
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc
        await self.record_cell_text(orch, notebook_id, [{"id": cell_id, "source": source}])
        await orch.ledger.update_cell_attribution(
            notebook_id,
            created["id"],
            editor_id=actor_id,
            editor_type=actor_type,
        )
        self.write_json({"cell": created}, status=HTTPStatus.CREATED)


class NotebookReadsHandler(BaseHypernoteHandler):
    """Takes what a client showed its reader of the cells it peeked at."""

    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        actor_id, _ = self.get_actor()
        orch = await self.get_orch()
        malformed = tornado.web.HTTPError(
            400, reason="cells must list an id, source_hash and complete for each cell"
        )
        try:
            cells = self.get_json_body()["cells"]
            reads = [(read["id"], read["source_hash"], read["complete"]) for read in cells]
        except (KeyError, TypeError) as exc:
            raise malformed from exc
        if not isinstance(cells, list) or not all(
            isinstance(cell_id, str) and isinstance(source_hash, str) and isinstance(complete, bool)
            for cell_id, source_hash, complete in reads
        ):
            raise malformed
        for cell_id, source_hash, complete in reads:
            await orch.ledger.record_cell_read(
                notebook_id, actor_id, cell_id, source_hash, complete=complete
            )
        self.write_json({"recorded": len(reads)})


class NotebookCellHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        try:
            cell = await orch.notebook_accessor.get_cell(notebook_id, cell_id)
        except ValueError as exc:
            raise tornado.web.HTTPError(404, reason=str(exc)) from exc
        await self.record_read(orch, notebook_id, [cell])
        self.write_json({"cell": cell})

    @tornado.web.authenticated
    async def patch(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        actor_id, actor_type = self.get_actor()
        body = self.get_json_body()
        if "source" not in body:
            raise tornado.web.HTTPError(400, reason="source required")
        source = _joined_source(body)
        orch = await self.get_orch()
        try:
            cell = await orch.notebook_accessor.replace_cell_source(
                notebook_id,
                cell_id,
                source,
                guard=await self.write_guard(orch, notebook_id, cell_id),
            )
        except StaleCellError as exc:
            return self.refuse_stale_write(exc)
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc
        await self.record_cell_text(orch, notebook_id, [{"id": cell_id, "source": source}])
        await orch.ledger.update_cell_attribution(
            notebook_id,
            cell_id,
            editor_id=actor_id,
            editor_type=actor_type,
        )
        self.write_json({"cell": cell})

    @tornado.web.authenticated
    async def delete(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        try:
            await orch.notebook_accessor.delete_cell(
                notebook_id,
                cell_id,
                guard=await self.write_guard(orch, notebook_id, cell_id),
            )
        except StaleCellError as exc:
            return self.refuse_stale_write(exc)
        except ValueError as exc:
            raise tornado.web.HTTPError(404, reason=str(exc)) from exc
        self.write_json({"deleted": True})


class NotebookCellMoveHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        actor_id, actor_type = self.get_actor()
        body = self.get_json_body()
        orch = await self.get_orch()
        try:
            cell = await orch.notebook_accessor.move_cell(
                notebook_id,
                cell_id,
                before=body.get("before"),
                after=body.get("after"),
                guard=await self.write_guard(orch, notebook_id, cell_id),
            )
        except StaleCellError as exc:
            return self.refuse_stale_write(exc)
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc
        await orch.ledger.update_cell_attribution(
            notebook_id,
            cell_id,
            editor_id=actor_id,
            editor_type=actor_type,
        )
        self.write_json({"cell": cell})


class NotebookCellClearOutputsHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        actor_id, actor_type = self.get_actor()
        orch = await self.get_orch()
        try:
            cell = await orch.notebook_accessor.clear_outputs(
                notebook_id,
                cell_id,
                guard=await self.write_guard(orch, notebook_id, cell_id),
            )
        except StaleCellError as exc:
            return self.refuse_stale_write(exc)
        except NotCodeCellError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc
        except ValueError as exc:
            raise tornado.web.HTTPError(404, reason=str(exc)) from exc
        await orch.ledger.update_cell_attribution(
            notebook_id,
            cell_id,
            editor_id=actor_id,
            editor_type=actor_type,
        )
        self.write_json({"cell": cell})


class JobsHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self) -> None:
        notebook_id = self.get_argument("notebook_id", None)
        if notebook_id is not None:
            notebook_id = self.decode_notebook_id(notebook_id)
        status_str = self.get_argument("status", None)
        status = JobStatus(status_str) if status_str else None
        orch = await self.get_orch()
        jobs = await orch.list_jobs(notebook_id=notebook_id, status=status)
        self.write_json(
            {
                "jobs": [
                    {
                        "job_id": job.job_id,
                        "notebook_id": job.notebook_id,
                        "actor_id": job.actor_id,
                        "actor_type": job.actor_type.value,
                        "action": job.action.value,
                        "status": job.status.value,
                        "target_cells": job.target_cells,
                        "request_uids": job.request_uids,
                        "created_at": job.created_at,
                        "started_at": job.started_at,
                        "completed_at": job.completed_at,
                        "runtime_id": job.runtime_id,
                    }
                    for job in jobs
                ]
            }
        )


class JobHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, job_id: str) -> None:
        orch = await self.get_orch()
        job = await orch.get_job(job_id)
        if job is None:
            raise tornado.web.HTTPError(404, reason=f"Job {job_id} not found")
        self.write_json(
            {
                "job_id": job.job_id,
                "notebook_id": job.notebook_id,
                "actor_id": job.actor_id,
                "actor_type": job.actor_type.value,
                "action": job.action.value,
                "status": job.status.value,
                "target_cells": job.target_cells,
                "request_uids": job.request_uids,
                "created_at": job.created_at,
                "started_at": job.started_at,
                "completed_at": job.completed_at,
                "runtime_id": job.runtime_id,
            }
        )


class SendStdinHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, job_id: str) -> None:
        body = self.get_json_body()
        value = body.get("value", "")
        actor_id, actor_type = self.get_actor()
        orch = await self.get_orch()
        try:
            await orch.send_stdin(job_id, value, actor_id, actor_type)
            self.write_json({"sent": True})
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc


class RuntimeStatusHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        runtime = await orch.get_runtime_status(notebook_id)
        active_jobs = await orch.list_active_jobs(notebook_id)
        runtime["jobs"] = [job.job_id for job in active_jobs]
        self.write_json(runtime)


class RuntimeOpenHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        body = self.get_json_body()
        client_id = body.get("client_id", "api-client")
        orch = await self.get_orch()
        try:
            kernel_name = await orch.resolve_kernel_name(
                notebook_id,
                explicit_kernel_name=body.get("kernel_name"),
            )
            room = await orch.runtime_manager.open_runtime(
                notebook_id,
                client_id,
                kernel_name=kernel_name,
            )
        except RuntimeKernelMismatchError as exc:
            raise tornado.web.HTTPError(409, reason=str(exc)) from exc
        except Exception as exc:
            raise tornado.web.HTTPError(400, reason=str(exc) or exc.__class__.__name__) from exc
        self.write_json(
            {
                "room_id": room.room_id,
                "state": room.state.value,
                "session_id": room.session_id,
                "kernel_id": room.kernel_id,
                "kernel_name": room.kernel_name,
                "attached_clients": sorted(room.attached_clients),
            }
        )


class RuntimeStopHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        room = orch.runtime_manager.get_room_for_notebook(notebook_id)
        if room is None:
            raise tornado.web.HTTPError(404, reason="No runtime for notebook")
        room = await orch.runtime_manager.stop_runtime(room.room_id)
        self.write_json({"room_id": room.room_id, "state": room.state.value})


class InterruptHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def post(self, notebook_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        actor_id, actor_type = self.get_actor()
        orch = await self.get_orch()
        try:
            await orch.interrupt(notebook_id, actor_id, actor_type)
            self.write_json({"interrupted": True})
        except ValueError as exc:
            raise tornado.web.HTTPError(400, reason=str(exc)) from exc


class KernelInterruptInterceptHandler(BaseHypernoteHandler):
    """Override Jupyter Server's POST /api/kernels/{kernel_id}/interrupt.

    JupyterLab's Stop button posts here. The default handler's SIGINT stops the
    main shell but never reaches a cell in Hypernote's subshell.
    """

    @tornado.web.authenticated
    async def post(self, kernel_id: str) -> None:
        orch = await self.get_orch()
        await orch.interrupt_kernel(kernel_id)
        self.set_status(204)
        self.finish()


class KernelRestartInterceptHandler(BaseHypernoteHandler):
    """Override Jupyter Server's POST /api/kernels/{kernel_id}/restart.

    JupyterLab's Restart button posts to this route. The default handler
    kills the kernel and starts a new one with the same `kernel_id`. The
    autorestarter's restart callbacks do NOT fire on this explicit-restart
    path, so without an override Hypernote's cached subshell id and
    nbmodel's cached kernel client both go stale: the next execute_request
    sends a `subshell_id` the new kernel does not know, and nbmodel's worker
    is stuck on a read from a dead socket.

    We do the default restart, then call `cleanup_after_restart` to evict
    the stale state. The next execute_request through the orchestrator
    rebuilds everything fresh against the new kernel.
    """

    @tornado.web.authenticated
    async def post(self, kernel_id: str) -> None:
        kernel_manager = self.settings["kernel_manager"]
        try:
            await _ensure_async(kernel_manager.restart_kernel(kernel_id))
        except tornado.web.HTTPError:
            # Typed HTTP errors (e.g. 404 for unknown kernel) carry status
            # codes Lab depends on for its UX. Let them propagate.
            raise
        except Exception:
            # Match Jupyter Server's default behavior for unexpected
            # failures: log the traceback, respond with 500 and a JSON
            # body shaped the way Lab expects.
            self.log.exception("Exception restarting kernel %s", kernel_id)
            self.set_status(500)
            self.set_header("Content-Type", "application/json")
            self.write(json.dumps({"message": "Exception restarting kernel", "traceback": ""}))
            self.finish()
            return

        # After the kernel restart succeeded, evict our and nbmodel's stale
        # per-kernel state so the next execute rebuilds against the new
        # kernel process.
        from hypernote.server.subshell import cleanup_after_restart

        orch = await self.get_orch()
        try:
            cleanup_after_restart(orch._stack, kernel_id)  # noqa: SLF001 - intentional
        except Exception:
            # Cleanup is best-effort; do not fail the restart itself.
            self.log.exception("cleanup_after_restart failed for kernel %s", kernel_id)

        # Match Jupyter Server's default restart response: the kernel model.
        model = await _ensure_async(kernel_manager.kernel_model(kernel_id))
        self.set_status(200)
        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(model, default=str))
        self.finish()


def _joined_source(cell: Mapping[str, object]) -> str:
    """The cell's text as one string: notebook JSON may hold it as a list of lines."""
    source = cell.get("source")
    return "".join(source) if isinstance(source, list) else str(source or "")


async def _ensure_async(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class CellAttributionHandler(BaseHypernoteHandler):
    @tornado.web.authenticated
    async def get(self, notebook_id: str, cell_id: str) -> None:
        notebook_id = self.decode_notebook_id(notebook_id)
        orch = await self.get_orch()
        attr = await orch.ledger.get_cell_attribution(notebook_id, cell_id)
        if attr is None:
            self.write_json({})
            return
        self.write_json(
            {
                "last_editor_id": attr.last_editor_id,
                "last_editor_type": attr.last_editor_type,
                "last_executor_id": attr.last_executor_id,
                "last_executor_type": attr.last_executor_type,
                "updated_at": attr.updated_at,
            }
        )
