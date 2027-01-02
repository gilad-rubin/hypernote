"""Synchronous user-facing Hypernote SDK."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shlex
import time
import urllib.parse
from dataclasses import asdict, dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

import httpx

from hypernote.errors import (
    CellNotFoundError,
    ExecutionTimeoutError,
    HypernoteError,
    InputNotExpectedError,
    NotebookNotFoundError,
    RuntimeUnavailableError,
    StaleCellError,
)
from hypernote.observation import (
    MAX_READS_PER_REQUEST,
    MAX_SUMMARY_OUTPUT_CHARS,
)
from hypernote.observation import (
    hash_json as _hash_json,
)
from hypernote.observation import (
    hash_text as _hash_text,
)
from hypernote.observation import (
    is_summarized_output as _is_summarized_output,
)
from hypernote.observation import (
    output_text as _output_text,
)
from hypernote.observation import (
    render_text_preview as _render_text_preview,
)
from hypernote.observation import (
    summarize_output as _summarize_output,
)

SUMMARY_SOURCE_CHARS = 120
DEFAULT_READ_OUTPUT_CHARS = 400
IMAGE_MIME_EXTENSIONS = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/svg+xml": "svg",
}


class CellType(str, Enum):
    CODE = "code"
    MARKDOWN = "markdown"
    RAW = "raw"


class RuntimeStatus(str, Enum):
    STARTING = "starting"
    LIVE_ATTACHED = "live-attached"
    LIVE_DETACHED = "live-detached"
    AWAITING_INPUT = "awaiting-input"
    STOPPING = "stopping"
    STOPPED = "stopped"
    FAILED = "failed"


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_INPUT = "awaiting_input"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class ChangeKind(str, Enum):
    ADDED = "added"
    DELETED = "deleted"
    MOVED = "moved"
    SOURCE_EDITED = "source_edited"
    OUTPUT_CHANGED = "output_changed"
    EXECUTION_COUNT = "execution_count"


@dataclass(frozen=True)
class Snapshot:
    token: str
    timestamp: float
    cell_count: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CellStatus:
    id: str
    type: CellType
    changed: bool
    change_kinds: tuple[ChangeKind, ...]
    source: str | None
    outputs: tuple[dict[str, Any], ...] | None
    execution_count: int | None
    source_hash: str | None = None

    @classmethod
    def from_handle(
        cls,
        cell: Any,
        *,
        include_outputs: bool = True,
        include_execution_count: bool = True,
    ) -> CellStatus:
        """Build observation state from a live cell handle."""
        source = cell.source
        return cls(
            id=cell.id,
            type=cell.type,
            changed=False,
            change_kinds=(),
            source=source,
            outputs=tuple(cell.outputs) if include_outputs else (),
            execution_count=cell.execution_count if include_execution_count else None,
            source_hash=_hash_text(source),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type.value,
            "changed": self.changed,
            "change_kinds": [kind.value for kind in self.change_kinds],
            "source": self.source,
            "outputs": list(self.outputs) if self.outputs is not None else None,
            "execution_count": self.execution_count,
        }

    def has_error_output(self) -> bool:
        return _has_error_output(self.outputs or ())

    def source_preview(
        self,
        *,
        full: bool = False,
        limit: int = SUMMARY_SOURCE_CHARS,
    ) -> dict[str, Any]:
        return _render_text_preview(self.source, limit=limit, full=full)

    def output_preview(
        self,
        *,
        max_chars: int = DEFAULT_READ_OUTPUT_CHARS,
        full_output: bool = False,
    ) -> dict[str, Any] | None:
        return _cell_output_preview(
            self.outputs or (),
            max_chars=max_chars,
            full_output=full_output,
        )

    def compact_dict(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
    ) -> dict[str, Any]:
        outputs = list(self.outputs or ())
        source_preview = self.source_preview(full=full_source)
        entry: dict[str, Any] = {
            "id": self.id,
            "type": self.type.value,
            "execution_count": self.execution_count,
            "output_count": len(outputs),
            "has_error_output": self.has_error_output(),
            "source_preview": source_preview["text"],
        }
        if source_preview.get("truncated"):
            entry["source_truncated"] = True
            entry["source_total_chars"] = source_preview["total_chars"]
            entry["source_hint"] = "truncated, use --full to see complete source"
        if full_source:
            entry["source"] = self.source
        if self.source_hash is not None and (full_source or source_preview["text"] == self.source):
            entry["source_hash"] = self.source_hash
        preview = self.output_preview(
            max_chars=max_output_chars,
            full_output=full_output,
        )
        if preview is not None:
            entry["output_preview"] = preview["text"]
            if preview.get("truncated"):
                entry["output_truncated"] = True
                entry["output_total_chars"] = preview["total_chars"]
                if preview.get("hint"):
                    entry["output_hint"] = preview["hint"]
        if self.change_kinds:
            entry["change_kinds"] = [kind.value for kind in self.change_kinds]
        if include_outputs:
            entry["outputs"] = [
                _summarize_output(
                    output,
                    max_chars=max_output_chars,
                    full_output=full_output,
                )
                for output in outputs
            ]
        return entry

    def output_payload(
        self,
        *,
        max_chars: int = DEFAULT_READ_OUTPUT_CHARS,
        full_output: bool = False,
        tail: bool = False,
    ) -> dict[str, Any]:
        outputs = list(self.outputs or ())
        payload: dict[str, Any] = {
            "cell_id": self.id,
            "output_count": len(outputs),
            "outputs": [
                _summarize_output(
                    output,
                    max_chars=max_chars,
                    full_output=full_output,
                    preserve_lines=True,
                )
                for output in outputs
            ],
        }
        if tail and outputs:
            tail_preview = _render_text_preview(
                _output_text(outputs[-1]),
                limit=max_chars,
                full=full_output,
                preserve_lines=True,
            )
            payload["tail_output"] = tail_preview["text"]
            if tail_preview.get("truncated") or outputs[-1].get("truncated"):
                payload["tail_output_truncated"] = True
                payload["tail_output_total_chars"] = max(
                    int(tail_preview.get("total_chars", 0)),
                    int(outputs[-1].get("total_chars", 0)),
                )
        return payload

    def output_mime_bundles(
        self,
        *,
        max_content_chars: int | None = None,
    ) -> list[dict[str, Any]]:
        """Raw MIME bundle view of this cell's outputs.

        This is the explicit "give me everything" escape hatch behind the
        summary-first preview helpers. Each entry is shaped as
        ``{"output_type", "data", "metadata"}`` with notebook MIME payloads
        (including base64 images) returned intact. ``max_content_chars``
        truncates string payloads for transport-friendly reads; truncated
        entries gain ``data_truncated`` with the original character counts.

        Requires raw outputs, so build the status with ``nb.status(full=True)``
        or ``CellStatus.from_handle(cell)``.
        """
        outputs = list(self.outputs or ())
        _require_raw_outputs(outputs)
        return [
            _output_mime_bundle(output, max_content_chars=max_content_chars) for output in outputs
        ]

    def mime_bundle_payload(
        self,
        *,
        max_content_chars: int | None = None,
    ) -> dict[str, Any]:
        """Focused MIME-bundle payload for one cell, mirroring output_payload."""
        bundles = self.output_mime_bundles(max_content_chars=max_content_chars)
        return {
            "cell_id": self.id,
            "output_count": len(bundles),
            "mime_bundles": bundles,
        }

    def save_image_outputs(self, directory: str | Path) -> list[str]:
        """Write this cell's image outputs (png, jpeg, svg) into a directory.

        Base64 payloads are decoded to real image bytes; SVG payloads are
        written as text. Returns the written file paths so callers can open
        the rendered outputs directly.
        """
        outputs = list(self.outputs or ())
        _require_raw_outputs(outputs)
        target = Path(directory)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HypernoteError(f"Could not create image directory {target}: {exc}") from exc
        saved: list[str] = []
        for index, output in enumerate(outputs):
            data = output.get("data")
            if not isinstance(data, dict):
                continue
            for mime_type, extension in IMAGE_MIME_EXTENSIONS.items():
                if mime_type not in data:
                    continue
                content = _joined_data_content(data[mime_type])
                if not isinstance(content, str) or not content.strip():
                    continue
                path = target / f"{_safe_file_stem(self.id)}-out{index}.{extension}"
                try:
                    if mime_type == "image/svg+xml":
                        # nbformat stores SVG as UTF-8 text; pin the encoding so
                        # non-ASCII labels survive on non-UTF-8 locales.
                        path.write_text(content, encoding="utf-8")
                    else:
                        # ValueError covers binascii.Error from malformed base64.
                        path.write_bytes(base64.b64decode("".join(content.split())))
                except ValueError as exc:
                    raise HypernoteError(
                        f"Could not decode {mime_type} output for cell {self.id!r}: {exc}"
                    ) from exc
                except OSError as exc:
                    raise HypernoteError(f"Could not write image output to {path}: {exc}") from exc
                saved.append(str(path))
        return saved


@dataclass(frozen=True)
class NotebookStatus:
    notebook_path: str
    baseline: Snapshot | None
    current: Snapshot
    runtime: RuntimeStatus
    cells: tuple[CellStatus, ...]
    summary: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "notebook_path": self.notebook_path,
            "baseline": self.baseline.to_dict() if self.baseline is not None else None,
            "current": self.current.to_dict(),
            "runtime": self.runtime.value,
            "cells": [cell.to_dict() for cell in self.cells],
            "summary": self.summary,
        }

    def aggregates(self) -> dict[str, Any]:
        return _status_aggregates(self)

    def compact_cells(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        failed_only: bool = False,
        query: str | None = None,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
    ) -> list[dict[str, Any]]:
        cells: list[dict[str, Any]] = []
        for cell in self.cells:
            if failed_only and not cell.has_error_output():
                continue
            preview = cell.compact_dict(
                full_source=full_source,
                include_outputs=include_outputs,
                full_output=full_output,
                max_output_chars=max_output_chars,
            )
            if not _matches_query(
                query=query,
                text_parts=[
                    cell.source,
                    preview.get("output_preview"),
                    cell.id,
                ],
            ):
                continue
            cells.append(preview)
        return cells

    def compact_dict(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        failed_only: bool = False,
        query: str | None = None,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
        include_details: bool = False,
    ) -> dict[str, Any]:
        payload = {
            **self.aggregates(),
            "filters": {"failed_only": failed_only, "query": query},
            "cells": self.compact_cells(
                full_source=full_source,
                include_outputs=include_outputs,
                full_output=full_output,
                failed_only=failed_only,
                query=query,
                max_output_chars=max_output_chars,
            ),
        }
        if include_details:
            payload["details"] = self.to_dict()
        return payload

    def cell(self, cell_id: str) -> CellStatus:
        for cell in self.cells:
            if cell.id == cell_id:
                return cell
        raise CellNotFoundError(cell_id)

    def save_image_outputs(self, directory: str | Path) -> list[str]:
        """Write image outputs from every cell into a directory; see CellStatus."""
        saved: list[str] = []
        for cell in self.cells:
            saved.extend(cell.save_image_outputs(directory))
        return saved


@dataclass(frozen=True)
class _SnapshotCell:
    id: str
    type: str
    order: str
    source_hash: str
    outputs_hash: str
    execution_count: int | None


@dataclass(frozen=True)
class _Config:
    server: str
    token: str | None
    actor_id: str
    actor_type: str
    timeout: float
    transport: httpx.BaseTransport | None = None


def connect(
    path: str,
    create: bool = False,
    *,
    server: str | None = None,
    token: str | None = None,
    actor_id: str = "python-sdk",
    actor_type: str = "human",
    timeout: float = 30.0,
    transport: httpx.BaseTransport | None = None,
) -> Notebook:
    """Connect to a notebook path on a Hypernote-enabled JupyterLab server."""
    cfg = _Config(
        server=(server or os.environ.get("HYPERNOTE_SERVER", "http://127.0.0.1:8888")).rstrip("/"),
        token=token or os.environ.get("HYPERNOTE_TOKEN"),
        actor_id=actor_id,
        actor_type=actor_type,
        timeout=timeout,
        transport=transport,
    )
    notebook = Notebook(path=path, _config=cfg)
    notebook._was_created = notebook._ensure_exists(create=create)
    return notebook


class _SDKMixin:
    _config: _Config

    def _jupyter_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._config.token:
            headers["Authorization"] = f"token {self._config.token}"
        return headers

    def _hypernote_headers(self) -> dict[str, str]:
        return {
            **self._jupyter_headers(),
            "X-Hypernote-Actor-Id": self._config.actor_id,
            "X-Hypernote-Actor-Type": self._config.actor_type,
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        hypernote: bool = False,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        headers = self._hypernote_headers() if hypernote else self._jupyter_headers()
        with httpx.Client(
            base_url=self._config.server,
            headers={**headers, **(extra_headers or {})},
            timeout=self._config.timeout,
            transport=self._config.transport,
        ) as client:
            response = client.request(method, path, json=json_body, params=params)
        return response


class _ControlPlane(_SDKMixin):
    """Internal control-plane helper for CLI/operator commands.

    This keeps low-level job and diagnostics transport logic in one place
    without expanding the public notebook-first SDK surface.
    """

    def __init__(self, config: _Config):
        self._config = config

    def get_job_payload(self, job_id: str) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/hypernote/api/jobs/{job_id}",
            hypernote=True,
        )
        _raise_response(response)
        return response.json()

    def get_job(self, job_id: str) -> Job:
        return _job_from_payload(self._config, self.get_job_payload(job_id))

    def list_jobs(
        self,
        *,
        notebook_id: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if notebook_id:
            params["notebook_id"] = notebook_id
        if status:
            params["status"] = status
        response = self._request(
            "GET",
            "/hypernote/api/jobs",
            hypernote=True,
            params=params or None,
        )
        _raise_response(response)
        return response.json()

    def get_notebook_document(
        self,
        notebook_id: str,
        *,
        content: bool = True,
    ) -> dict[str, Any]:
        quoted = urllib.parse.quote(notebook_id, safe="")
        response = self._request(
            "GET",
            f"/hypernote/api/notebooks/{quoted}/document",
            hypernote=True,
            params={"content": int(content), "peek": 1},
        )
        _raise_notebook_response(response, notebook_id)
        return response.json()

    def get_runtime_status(self, notebook_id: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(notebook_id, safe="")
        response = self._request(
            "GET",
            f"/hypernote/api/notebooks/{quoted}/runtime",
            hypernote=True,
        )
        _raise_notebook_response(response, notebook_id)
        return response.json()

    def get_kernelspec(self, kernel_name: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(kernel_name, safe="")
        response = self._request(
            "GET",
            f"/api/kernelspecs/{quoted}",
        )
        _raise_response(response)
        return response.json()

    def get_lab_extensions(self) -> list[dict[str, Any]]:
        response = self._request("GET", "/lab/api/extensions")
        _raise_response(response)
        payload = response.json()
        return payload if isinstance(payload, list) else []

    def get_server_diagnostics(self) -> dict[str, Any]:
        response = self._request(
            "GET",
            "/hypernote/api/diagnostics",
            hypernote=True,
        )
        _raise_response(response)
        payload = response.json()
        return payload if isinstance(payload, dict) else {}

    def send_job_stdin(self, job_id: str, value: str) -> dict[str, Any]:
        response = self._request(
            "POST",
            f"/hypernote/api/jobs/{job_id}/stdin",
            hypernote=True,
            json_body={"value": value},
        )
        try:
            _raise_response(response)
        except HypernoteError as exc:
            if response.status_code == 400:
                raise InputNotExpectedError(str(exc)) from exc
            raise
        return response.json()


class Notebook(_SDKMixin):
    """Main user-facing notebook handle."""

    def __init__(self, path: str, _config: _Config):
        self.path = path
        self._config = _config
        self._was_created = False
        self._records_reads = True
        self._read_source_hashes: dict[str, str] = {}
        self.cells = CellCollection(self)
        self.runtime = Runtime(self)

    def _quote_path(self) -> str:
        return urllib.parse.quote(self.path, safe="")

    def _ensure_exists(self, create: bool) -> bool:
        """Return True if the notebook was created, False if it already existed."""
        response = self._request(
            "GET",
            f"/hypernote/api/notebooks/{self._quote_path()}/document",
            hypernote=True,
            params={"content": 0},
        )
        if response.status_code == 404 and create:
            model = _new_notebook_model()
            created = self._request(
                "PUT",
                f"/hypernote/api/notebooks/{self._quote_path()}/document",
                hypernote=True,
                json_body=model,
            )
            _raise_notebook_response(created, self.path)
            return True
        _raise_notebook_response(response, self.path)
        return False

    def _get_notebook_model(self, *, content: bool = True) -> dict[str, Any]:
        response = self._request(
            "GET",
            f"/hypernote/api/notebooks/{self._quote_path()}/document",
            hypernote=True,
            params={"content": int(content), "peek": 1},
        )
        _raise_notebook_response(response, self.path)
        return response.json()

    def _save_notebook_model(self, model: dict[str, Any]) -> dict[str, Any]:
        response = self._request(
            "PUT",
            f"/hypernote/api/notebooks/{self._quote_path()}/document",
            hypernote=True,
            json_body=model,
        )
        _raise_notebook_response(response, self.path)
        return response.json()

    def _cell_model(self, cell_id: str, *, shows_source: bool = False) -> dict[str, Any]:
        quoted_cell_id = urllib.parse.quote(cell_id, safe="")
        is_read = shows_source and self._records_reads
        response = self._request(
            "GET",
            f"/hypernote/api/notebooks/{self._quote_path()}/cells/{quoted_cell_id}",
            hypernote=True,
            params={"peek": int(not is_read)},
        )
        if response.status_code == 404:
            raise CellNotFoundError(cell_id)
        _raise_response(response)
        cell = response.json()["cell"]
        if is_read:
            self._read_source_hashes[cell_id] = _hash_text(_cell_source(cell))
        return cell

    def _cell_order(
        self,
        *,
        summary: bool = False,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
    ) -> list[dict[str, Any]]:
        if summary and 1 <= max_output_chars <= MAX_SUMMARY_OUTPUT_CHARS:
            response = self._request(
                "GET",
                f"/hypernote/api/notebooks/{self._quote_path()}/cells",
                hypernote=True,
                params={"view": "summary", "max_chars": max_output_chars, "peek": 1},
            )
            _raise_notebook_response(response, self.path)
            cells = response.json()["cells"]
            return [
                {
                    **cell,
                    "cell_type": cell.get("cell_type", cell.get("type", CellType.CODE.value)),
                }
                for cell in cells
            ]
        model = self._get_notebook_model(content=True)
        return list(model["content"].get("cells", []))

    def _record_reads(
        self, status: NotebookStatus, displayed_sources: Mapping[str, str | None]
    ) -> None:
        """Tell the server what its reader was shown of each cell, which counts if exact.

        A server older than write guards has no such route and refuses no write."""
        source_hashes = {
            cell.id: cell.source_hash for cell in _decode_snapshot_token(status.current.token)
        }
        reads = []
        for cell_id, source in displayed_sources.items():
            if source is None:
                continue
            source_hash = source_hashes[cell_id]
            complete = _hash_text(source) == source_hash
            reads.append({"id": cell_id, "source_hash": source_hash, "complete": complete})
            if complete and self._records_reads:
                self._read_source_hashes[cell_id] = source_hash
        for start in range(0, len(reads), MAX_READS_PER_REQUEST):
            response = self._request(
                "POST",
                f"/hypernote/api/notebooks/{self._quote_path()}/reads",
                hypernote=True,
                json_body={"cells": reads[start : start + MAX_READS_PER_REQUEST]},
            )
            if response.status_code == 404:
                return
            _raise_response(response)

    def _kernelspec_name(self) -> str:
        model = self._get_notebook_model(content=True)
        metadata = model["content"].get("metadata", {})
        return metadata.get("kernelspec", {}).get("name", "python3")

    def _run_cells(self, cell_ids: list[str]) -> Job:
        if not cell_ids:
            raise HypernoteError("No code cells to run")
        response = self._request(
            "POST",
            f"/hypernote/api/notebooks/{self._quote_path()}/execute",
            hypernote=True,
            json_body={"cell_ids": cell_ids},
        )
        _raise_response(response)
        payload = response.json()
        return Job(
            notebook=self,
            id=payload["job_id"],
            status=JobStatus(payload["status"]),
            cell_ids=tuple(cell_ids),
            notebook_path=self.path,
        )

    def run(self, *cell_ids: str) -> Job:
        normalized: list[str] = []
        for cell_id in cell_ids:
            if isinstance(cell_id, (list, tuple)):
                normalized.extend(str(item) for item in cell_id)
            else:
                normalized.append(str(cell_id))
        return self._run_cells(normalized)

    def run_all(self) -> Job:
        cells = self._cell_order(summary=True)
        code_ids = [cell["id"] for cell in cells if cell.get("cell_type") == CellType.CODE.value]
        return self._run_cells(code_ids)

    def interrupt(self) -> None:
        response = self._request(
            "POST",
            f"/hypernote/api/notebooks/{self._quote_path()}/interrupt",
            hypernote=True,
            json_body={},
        )
        _raise_response(response)

    def restart(self) -> Runtime:
        self.runtime.stop()
        return self.runtime.ensure()

    def snapshot(self) -> Snapshot:
        cells = self._cell_order(summary=True)
        token = _encode_snapshot_token(cells)
        return Snapshot(token=token, timestamp=time.time(), cell_count=len(cells))

    def status(
        self,
        *,
        full: bool = False,
        full_source: bool = False,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
    ) -> NotebookStatus:
        cells = self._cell_order(summary=not full, max_output_chars=max_output_chars)
        current = Snapshot(
            token=_encode_snapshot_token(cells),
            timestamp=time.time(),
            cell_count=len(cells),
        )
        runtime_status = self.runtime.status
        cell_statuses = tuple(
            _build_cell_status(
                cell,
                full=full,
                full_source=full_source,
                max_output_chars=max_output_chars,
                changed=False,
                change_kinds=(),
            )
            for cell in cells
        )
        status = NotebookStatus(
            notebook_path=self.path,
            baseline=None,
            current=current,
            runtime=runtime_status,
            cells=cell_statuses,
            summary=_build_summary(self.path, runtime_status, cells, diff=False),
        )
        if self._records_reads:
            self._record_reads(status, {cell.id: cell.source for cell in status.cells})
        return status

    def diff(
        self,
        *,
        snapshot: Snapshot,
        full: bool = False,
        full_source: bool = False,
        max_output_chars: int = DEFAULT_READ_OUTPUT_CHARS,
    ) -> NotebookStatus:
        cells = self._cell_order(summary=not full, max_output_chars=max_output_chars)
        current = Snapshot(
            token=_encode_snapshot_token(cells),
            timestamp=time.time(),
            cell_count=len(cells),
        )
        baseline_data = _decode_snapshot_token(snapshot.token)
        current_data = _snapshot_cells(cells)

        baseline_by_id = {cell.id: cell for cell in baseline_data}
        current_by_id = {cell.id: cell for cell in current_data}
        changed: list[CellStatus] = []

        for cell in cells:
            cell_id = str(cell["id"])
            current_entry = current_by_id[cell_id]
            baseline_entry = baseline_by_id.get(cell_id)
            change_kinds: list[ChangeKind] = []
            if baseline_entry is None:
                change_kinds.append(ChangeKind.ADDED)
            else:
                if baseline_entry.order != current_entry.order:
                    change_kinds.append(ChangeKind.MOVED)
                if baseline_entry.source_hash != current_entry.source_hash:
                    change_kinds.append(ChangeKind.SOURCE_EDITED)
                if baseline_entry.outputs_hash != current_entry.outputs_hash:
                    change_kinds.append(ChangeKind.OUTPUT_CHANGED)
                if baseline_entry.execution_count != current_entry.execution_count:
                    change_kinds.append(ChangeKind.EXECUTION_COUNT)
            if change_kinds:
                changed.append(
                    _build_cell_status(
                        cell,
                        full=full,
                        full_source=full_source,
                        max_output_chars=max_output_chars,
                        changed=True,
                        change_kinds=tuple(change_kinds),
                    )
                )

        for removed_id, removed in baseline_by_id.items():
            if removed_id not in current_by_id:
                changed.append(
                    CellStatus(
                        id=removed_id,
                        type=CellType(removed.type),
                        changed=True,
                        change_kinds=(ChangeKind.DELETED,),
                        source=None,
                        outputs=None,
                        execution_count=removed.execution_count,
                    )
                )

        runtime_status = self.runtime.status
        status = NotebookStatus(
            notebook_path=self.path,
            baseline=snapshot,
            current=current,
            runtime=runtime_status,
            cells=tuple(changed),
            summary=_build_summary(
                self.path,
                runtime_status,
                cells,
                diff=True,
                changed_count=len(changed),
            ),
        )
        if self._records_reads:
            self._record_reads(status, {cell.id: cell.source for cell in status.cells})
        return status

    def to_dict(self) -> dict[str, Any]:
        return self.status(full=True).to_dict()


class CellCollection:
    """Lookup, iteration, and insertion surface for notebook cells."""

    def __init__(self, notebook: Notebook):
        self._notebook = notebook

    def __getitem__(self, cell_id: str) -> CellHandle:
        _ = self._notebook._cell_model(cell_id)
        return CellHandle(self._notebook, cell_id)

    def __iter__(self) -> Iterator[CellHandle]:
        for cell in self._notebook._cell_order():
            yield CellHandle(self._notebook, cell["id"])

    def __len__(self) -> int:
        return len(self._notebook._cell_order())

    def __contains__(self, cell_id: str) -> bool:
        try:
            self._notebook._cell_model(cell_id)
            return True
        except CellNotFoundError:
            return False

    def insert_code(
        self,
        source: str,
        *,
        id: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> CellHandle:
        return self._insert(CellType.CODE, source, id=id, before=before, after=after)

    def insert_markdown(
        self,
        source: str,
        *,
        id: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> CellHandle:
        return self._insert(CellType.MARKDOWN, source, id=id, before=before, after=after)

    def _insert(
        self,
        cell_type: CellType,
        source: str,
        *,
        id: str | None,
        before: str | None,
        after: str | None,
    ) -> CellHandle:
        _validate_position(before=before, after=after)
        cell_id = id or _generated_cell_id()
        response = self._notebook._request(
            "POST",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/cells",
            hypernote=True,
            json_body={
                "id": cell_id,
                "cell_type": cell_type.value,
                "source": source,
                "before": before,
                "after": after,
            },
        )
        _raise_response(response)
        self._notebook._read_source_hashes[cell_id] = _hash_text(source)
        return CellHandle(self._notebook, cell_id)


class CellHandle:
    """Live notebook-bound handle for a specific cell."""

    def __init__(self, notebook: Notebook, cell_id: str):
        self._notebook = notebook
        self.id = cell_id

    @property
    def _cell(self) -> dict[str, Any]:
        return self._notebook._cell_model(self.id)

    @property
    def type(self) -> CellType:
        return CellType(self._cell.get("cell_type", CellType.CODE.value))

    @property
    def source(self) -> str:
        return _cell_source(self._notebook._cell_model(self.id, shows_source=True))

    @property
    def outputs(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._cell.get("outputs", []))

    @property
    def execution_count(self) -> int | None:
        return self._cell.get("execution_count")

    def _if_match(self, expected_source_hash: str | None) -> dict[str, str]:
        """Name the text a write is based on: the one given, or what this notebook handle read."""
        if expected_source_hash is None:
            expected_source_hash = self._notebook._read_source_hashes.get(self.id)
        return {} if expected_source_hash is None else {"If-Match": f'"{expected_source_hash}"'}

    def replace(self, source: str, *, expected_source_hash: str | None = None) -> CellHandle:
        """Change the cell's text, unless it changed since this notebook handle last read it.

        Pass `expected_source_hash`, such as a status's `source_hash`, to name the text
        this write is based on instead."""
        quoted_cell_id = urllib.parse.quote(self.id, safe="")
        response = self._notebook._request(
            "PATCH",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/cells/{quoted_cell_id}",
            hypernote=True,
            json_body={"source": source},
            extra_headers=self._if_match(expected_source_hash),
        )
        _raise_response(response)
        self._notebook._read_source_hashes[self.id] = _hash_text(source)
        return self

    def delete(self, *, expected_source_hash: str | None = None) -> None:
        quoted_cell_id = urllib.parse.quote(self.id, safe="")
        response = self._notebook._request(
            "DELETE",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/cells/{quoted_cell_id}",
            hypernote=True,
            extra_headers=self._if_match(expected_source_hash),
        )
        _raise_response(response)
        self._notebook._read_source_hashes.pop(self.id, None)

    def move(
        self,
        *,
        before: str | None = None,
        after: str | None = None,
        expected_source_hash: str | None = None,
    ) -> None:
        _validate_position(before=before, after=after)
        quoted_cell_id = urllib.parse.quote(self.id, safe="")
        response = self._notebook._request(
            "POST",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/cells/{quoted_cell_id}/move",
            hypernote=True,
            json_body={"before": before, "after": after},
            extra_headers=self._if_match(expected_source_hash),
        )
        _raise_response(response)

    def clear_outputs(self, *, expected_source_hash: str | None = None) -> CellHandle:
        quoted_cell_id = urllib.parse.quote(self.id, safe="")
        response = self._notebook._request(
            "POST",
            (
                f"/hypernote/api/notebooks/{self._notebook._quote_path()}/cells/"
                f"{quoted_cell_id}/clear-outputs"
            ),
            hypernote=True,
            json_body={},
            extra_headers=self._if_match(expected_source_hash),
        )
        _raise_response(response)
        return self

    def run(self) -> Job:
        if self.type != CellType.CODE:
            raise HypernoteError(f"Cell {self.id} is {self.type.value}, not code")
        return self._notebook._run_cells([self.id])

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "type": self.type.value,
            "source": self.source,
            "outputs": list(self.outputs),
            "execution_count": self.execution_count,
        }


class Runtime:
    """Live execution state for a notebook."""

    def __init__(self, notebook: Notebook):
        self._notebook = notebook

    def _payload(self) -> dict[str, Any]:
        response = self._notebook._request(
            "GET",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/runtime",
            hypernote=True,
        )
        _raise_response(response)
        return response.json()

    @property
    def status(self) -> RuntimeStatus:
        return RuntimeStatus(self._payload()["state"])

    @property
    def recoverable(self) -> bool:
        return bool(self._payload().get("recoverable", False))

    @property
    def session_id(self) -> str | None:
        return self._payload().get("session_id")

    @property
    def kernel_id(self) -> str | None:
        return self._payload().get("kernel_id")

    @property
    def kernel_name(self) -> str | None:
        return self._payload().get("kernel_name")

    def ensure(self) -> Runtime:
        response = self._notebook._request(
            "POST",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/runtime/open",
            hypernote=True,
            json_body={
                "client_id": self._notebook._config.actor_id,
                "kernel_name": self._notebook._kernelspec_name(),
            },
        )
        if response.status_code == 400:
            raise RuntimeUnavailableError(response.text or "Runtime unavailable")
        _raise_response(response)
        return self

    def stop(self) -> Runtime:
        response = self._notebook._request(
            "POST",
            f"/hypernote/api/notebooks/{self._notebook._quote_path()}/runtime/stop",
            hypernote=True,
            json_body={},
        )
        # 404 means the server has no runtime room for this notebook, i.e. there
        # is nothing to stop. Treat stop as idempotent so callers like restart()
        # work against a notebook whose kernel was never opened.
        if response.status_code == 404:
            return self
        if response.status_code == 400:
            raise RuntimeUnavailableError(response.text or "Runtime unavailable")
        _raise_response(response)
        return self

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload()
        payload["status"] = payload.pop("state")
        return payload


@dataclass
class Job:
    notebook: Notebook
    id: str
    status: JobStatus
    cell_ids: tuple[str, ...]
    notebook_path: str

    def refresh(self) -> Job:
        response = self.notebook._request(
            "GET",
            f"/hypernote/api/jobs/{self.id}",
            hypernote=True,
        )
        _raise_response(response)
        payload = response.json()
        self.status = JobStatus(payload["status"])
        if payload.get("target_cells"):
            self.cell_ids = tuple(json.loads(payload["target_cells"]))
        return self

    def wait(self, timeout: float | None = None) -> Job:
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            self.refresh()
            if self.status in {
                JobStatus.SUCCEEDED,
                JobStatus.FAILED,
                JobStatus.INTERRUPTED,
                JobStatus.AWAITING_INPUT,
            }:
                return self
            if deadline is not None and time.monotonic() >= deadline:
                raise ExecutionTimeoutError(_job_timeout_message(self))
            time.sleep(0.25)

    def send_stdin(self, value: str) -> None:
        response = self.notebook._request(
            "POST",
            f"/hypernote/api/jobs/{self.id}/stdin",
            hypernote=True,
            json_body={"value": value},
        )
        try:
            _raise_response(response)
        except HypernoteError as exc:
            if response.status_code == 400:
                raise InputNotExpectedError(str(exc)) from exc
            raise

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status.value,
            "cell_ids": list(self.cell_ids),
            "notebook_path": self.notebook_path,
        }


def _new_notebook_model() -> dict[str, Any]:
    return {
        "type": "notebook",
        "format": "json",
        "content": {
            "cells": [],
            "metadata": {
                "kernelspec": {"display_name": "Python 3", "name": "python3"},
                "language_info": {"name": "python"},
            },
            "nbformat": 4,
            "nbformat_minor": 5,
        },
    }


def _generated_cell_id() -> str:
    return hashlib.sha1(
        f"{time.time_ns()}".encode(),
        usedforsecurity=False,
    ).hexdigest()[:12]


def _control_plane(config: _Config) -> _ControlPlane:
    return _ControlPlane(config)


def _job_from_payload(config: _Config, payload: dict[str, Any]) -> Job:
    target_cells: tuple[str, ...] = ()
    if payload.get("target_cells"):
        target_cells = tuple(json.loads(payload["target_cells"]))
    notebook_path = payload["notebook_id"]
    notebook = Notebook(path=notebook_path, _config=config)
    return Job(
        notebook=notebook,
        id=payload["job_id"],
        status=JobStatus(payload["status"]),
        cell_ids=target_cells,
        notebook_path=notebook_path,
    )


def _validate_position(*, before: str | None, after: str | None) -> None:
    if before is not None and after is not None:
        raise HypernoteError("Specify only one of before= or after=")


def _cell_source(cell: dict[str, Any]) -> str:
    source = cell.get("source", "")
    if isinstance(source, list):
        return "".join(source)
    return str(source)


def _snapshot_cells(cells: list[dict[str, Any]]) -> tuple[_SnapshotCell, ...]:
    entries = []
    for index, cell in enumerate(cells):
        metadata = cell.get("metadata") or {}
        hypernote_meta = metadata.get("hypernote") or {}
        order = hypernote_meta.get("position_key", f"{index:09d}")
        entries.append(
            _SnapshotCell(
                id=str(cell["id"]),
                type=cell.get("cell_type", CellType.CODE.value),
                order=order,
                source_hash=str(cell.get("source_hash") or _hash_text(_cell_source(cell))),
                outputs_hash=str(cell.get("outputs_hash") or _hash_json(cell.get("outputs", []))),
                execution_count=cell.get("execution_count"),
            )
        )
    return tuple(entries)


def _encode_snapshot_token(cells: list[dict[str, Any]]) -> str:
    payload = {"cells": [asdict(entry) for entry in _snapshot_cells(cells)]}
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode()


def _decode_snapshot_token(token: str) -> tuple[_SnapshotCell, ...]:
    try:
        raw = base64.urlsafe_b64decode(token.encode())
        payload = json.loads(raw.decode())
        return tuple(_SnapshotCell(**entry) for entry in payload["cells"])
    except Exception as exc:  # pragma: no cover - defensive
        raise HypernoteError("Invalid snapshot token") from exc


def _build_cell_status(
    cell: dict[str, Any],
    *,
    full: bool,
    full_source: bool,
    max_output_chars: int,
    changed: bool,
    change_kinds: tuple[ChangeKind, ...],
) -> CellStatus:
    source = _cell_source(cell)
    outputs = cell.get("outputs", [])
    shown_source = source if full or full_source else _truncate(source, SUMMARY_SOURCE_CHARS)
    return CellStatus(
        id=cell["id"],
        type=CellType(cell.get("cell_type", CellType.CODE.value)),
        changed=changed,
        change_kinds=change_kinds,
        source=shown_source,
        outputs=(
            tuple(outputs)
            if full or all(_is_summarized_output(output) for output in outputs)
            else tuple(
                _summarize_output(output, max_chars=max_output_chars, preserve_lines=True)
                for output in outputs
            )
        ),
        execution_count=cell.get("execution_count"),
        source_hash=_hash_text(source) if shown_source == source else None,
    )


def _has_error_output(outputs: Iterable[dict[str, Any]]) -> bool:
    return any(output.get("output_type") == "error" for output in outputs)


def _require_raw_outputs(outputs: Iterable[dict[str, Any]]) -> None:
    for output in outputs:
        if _is_summarized_output(output):
            raise HypernoteError(
                "Cell outputs are summarized, so raw MIME data is unavailable. "
                "Build the status with nb.status(full=True) or "
                "CellStatus.from_handle(cell) before reading MIME bundles."
            )


def _joined_data_content(value: Any) -> Any:
    if isinstance(value, list) and all(isinstance(part, str) for part in value):
        return "".join(value)
    return value


def _safe_file_stem(value: str) -> str:
    stem = re.sub(r"[^A-Za-z0-9._-]", "-", value)
    if stem == value:
        return stem or "cell"
    # Sanitizing is lossy (e.g. "cell/1" and "cell:1" both -> "cell-1"), so append
    # a stable hash of the original id to keep distinct cells from colliding.
    digest = hashlib.sha1(value.encode("utf-8"), usedforsecurity=False).hexdigest()[:8]
    base = stem.strip("-") or "cell"
    return f"{base}-{digest}"


def _output_mime_bundle(
    output: dict[str, Any],
    *,
    max_content_chars: int | None = None,
) -> dict[str, Any]:
    output_type = output.get("output_type", "unknown")
    metadata = dict(output.get("metadata") or {})
    data: dict[str, Any] = {}
    if output_type == "stream":
        data["text/plain"] = _joined_data_content(output.get("text", ""))
        if output.get("name") is not None:
            metadata["stream_name"] = output.get("name")
    elif output_type == "error":
        data["text/plain"] = _output_text(output)
        metadata["ename"] = output.get("ename")
        metadata["evalue"] = output.get("evalue")
    else:
        raw_data = output.get("data")
        if isinstance(raw_data, dict):
            data = {
                mime_type: _joined_data_content(content) for mime_type, content in raw_data.items()
            }
    bundle: dict[str, Any] = {
        "output_type": output_type,
        "data": data,
        "metadata": metadata,
    }
    if max_content_chars is not None and max_content_chars > 0:
        truncated: dict[str, int] = {}
        for mime_type, content in data.items():
            if isinstance(content, str) and len(content) > max_content_chars:
                truncated[mime_type] = len(content)
                data[mime_type] = content[:max_content_chars]
        if truncated:
            bundle["data_truncated"] = truncated
            bundle["hint"] = (
                "data truncated; use --full-output or "
                "output_mime_bundles() without max_content_chars for intact payloads"
            )
    return bundle


def _cell_output_preview(
    outputs: Iterable[dict[str, Any]],
    *,
    max_chars: int,
    full_output: bool,
) -> dict[str, Any] | None:
    output_list = list(outputs)
    if not output_list:
        return None
    return _summarize_output(
        output_list[-1],
        max_chars=max_chars,
        full_output=full_output,
    )


def _matches_query(
    *,
    query: str | None,
    text_parts: list[str | None],
) -> bool:
    if not query:
        return True
    query_lower = query.lower()
    return any(query_lower in (part or "").lower() for part in text_parts)


def _status_aggregates(status: NotebookStatus) -> dict[str, Any]:
    code_cells = 0
    markdown_cells = 0
    raw_cells = 0
    executed_cells = 0
    failed_cells = 0
    changed_cells = 0
    output_cells = 0
    output_count = 0

    for cell in status.cells:
        if cell.type == CellType.CODE:
            code_cells += 1
        elif cell.type == CellType.MARKDOWN:
            markdown_cells += 1
        else:
            raw_cells += 1
        if cell.execution_count is not None:
            executed_cells += 1
        outputs = list(cell.outputs or ())
        if outputs:
            output_cells += 1
            output_count += len(outputs)
        if cell.has_error_output():
            failed_cells += 1
        if cell.change_kinds:
            changed_cells += 1

    return {
        "cells_total": len(status.cells),
        "code_cells": code_cells,
        "markdown_cells": markdown_cells,
        "raw_cells": raw_cells,
        "executed_cells": executed_cells,
        "failed_cells": failed_cells,
        "changed_cells": changed_cells,
        "output_cells": output_cells,
        "runtime_state": status.runtime.value,
        "snapshot": status.current.token,
        "summary": {
            "headline": status.summary,
            "cell_count": len(status.cells),
            "code_cells": code_cells,
            "markdown_cells": markdown_cells,
            "raw_cells": raw_cells,
            "executed_cells": executed_cells,
            "failed_cells": failed_cells,
            "output_count": output_count,
            "runtime_state": status.runtime.value,
        },
    }


def _truncate(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _build_summary(
    notebook_path: str,
    runtime_status: RuntimeStatus,
    cells: list[dict[str, Any]],
    *,
    diff: bool,
    changed_count: int = 0,
) -> str:
    code_cells = sum(1 for cell in cells if cell.get("cell_type") == CellType.CODE.value)
    markdown_cells = sum(1 for cell in cells if cell.get("cell_type") == CellType.MARKDOWN.value)
    executed = sum(1 for cell in cells if cell.get("execution_count") is not None)
    if diff:
        return (
            f"{os.path.basename(notebook_path)} · {changed_count} changed cells · "
            f"runtime {runtime_status.value}"
        )
    return (
        f"{os.path.basename(notebook_path)} · {len(cells)} cells "
        f"({code_cells} code, {markdown_cells} markdown) · "
        f"{executed} executed · runtime {runtime_status.value}"
    )


def _raise_notebook_response(response: httpx.Response, notebook_path: str) -> None:
    if response.is_success:
        return
    if response.status_code == 404:
        raise NotebookNotFoundError(notebook_path)
    _raise_response(response)


def _raise_response(response: httpx.Response) -> None:
    if response.is_success:
        return
    if response.status_code == 404:
        raise HypernoteError("Resource not found")
    if response.status_code == 400:
        raise HypernoteError(response.text or "Bad request")
    stale_cell = _stale_cell_error(response)
    if stale_cell is not None:
        raise stale_cell
    raise HypernoteError(f"{response.status_code}: {response.text}")


def _stale_cell_error(response: httpx.Response) -> StaleCellError | None:
    """Parse a refused cell write; any other response, such as a proxy's 409, is none."""
    if response.status_code != 409:
        return None
    try:
        refusal = response.json()
        return StaleCellError(
            refusal["message"],
            cell_id=refusal["cell_id"],
            current_source=refusal["current_source"],
        )
    except (ValueError, KeyError, TypeError):
        return None


def _job_timeout_message(job: Job) -> str:
    return (
        f"Timed out waiting for job {job.id} "
        f"(last status: {job.status.value}). "
        f"Check `hypernote job get {shlex.quote(job.id)}` or "
        f"`hypernote cat {shlex.quote(job.notebook_path)} --no-outputs` for current state."
    )
