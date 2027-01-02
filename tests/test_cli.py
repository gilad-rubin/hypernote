"""Tests for the agent-first Hypernote CLI."""

from __future__ import annotations

import base64
import json
import stat
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from hypernote import CellStatus, CellType, ChangeKind, JobStatus, RuntimeStatus
from hypernote.cli import main as cli_main
from hypernote.cli.main import cli
from hypernote.observation import normalize_preview_text, output_text, summarize_output


def _fake_output_text(output: dict, *, preserve_lines: bool = False) -> str:
    return normalize_preview_text(output_text(output), preserve_lines=preserve_lines)


class FakeJob:
    def __init__(
        self,
        notebook: "FakeNotebook",
        cell_ids: tuple[str, ...],
        transitions: list[dict] | None = None,
    ):
        self.notebook = notebook
        self.id = f"job-{len(notebook.created_jobs) + 1}"
        self.status = JobStatus.RUNNING if transitions else JobStatus.SUCCEEDED
        self.cell_ids = cell_ids
        self.notebook_path = notebook.path
        self._transitions = list(transitions or [])

    def refresh(self) -> "FakeJob":
        if self._transitions:
            transition = self._transitions.pop(0)
            for cell_id, outputs in transition.get("outputs", {}).items():
                self.notebook._cells[cell_id]["outputs"] = outputs
            for cell_id, execution_count in transition.get("execution_counts", {}).items():
                self.notebook._cells[cell_id]["execution_count"] = execution_count
            if "status" in transition:
                self.status = transition["status"]
        return self

    def wait(self, timeout: float | None = None) -> "FakeJob":  # noqa: ARG002
        while self.status not in {
            JobStatus.SUCCEEDED,
            JobStatus.FAILED,
            JobStatus.INTERRUPTED,
            JobStatus.AWAITING_INPUT,
        }:
            self.refresh()
        return self

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "status": self.status.value,
            "cell_ids": list(self.cell_ids),
            "notebook_path": self.notebook_path,
        }


class FakeTimeoutJob(FakeJob):
    def wait(self, timeout: float | None = None) -> "FakeJob":  # noqa: ARG002
        raise cli_main.ExecutionTimeoutError(cli_main._job_timeout_message(self))


class FakeRuntime:
    def __init__(self, notebook: "FakeNotebook"):
        self.notebook = notebook
        self.status = RuntimeStatus.STOPPED

    def ensure(self) -> "FakeRuntime":
        self.status = RuntimeStatus.LIVE_ATTACHED
        return self

    def stop(self) -> "FakeRuntime":
        self.status = RuntimeStatus.STOPPED
        return self

    def to_dict(self) -> dict:
        return {
            "status": self.status.value,
            "recoverable": False,
            "session_id": None,
            "kernel_id": None,
            "kernel_name": "python3",
        }


class FakeCellHandle:
    def __init__(self, notebook: "FakeNotebook", cell_id: str):
        self._notebook = notebook
        self.id = cell_id

    @property
    def _cell(self) -> dict:
        return self._notebook._cells[self.id]

    @property
    def type(self) -> CellType:
        return CellType(self._cell["cell_type"])

    @property
    def source(self) -> str:
        return self._cell["source"]

    @property
    def outputs(self) -> tuple[dict, ...]:
        return tuple(self._cell.get("outputs", []))

    @property
    def execution_count(self) -> int | None:
        return self._cell.get("execution_count")

    def replace(self, source: str, *, expected_source_hash: str | None = None) -> "FakeCellHandle":
        self._notebook.expected_source_hashes.append(expected_source_hash)
        self._cell["source"] = source
        return self

    def delete(self, *, expected_source_hash: str | None = None) -> None:
        self._notebook.expected_source_hashes.append(expected_source_hash)
        self._notebook._order.remove(self.id)
        self._notebook._cells.pop(self.id, None)

    def move(
        self,
        *,
        before: str | None = None,
        after: str | None = None,
        expected_source_hash: str | None = None,
    ) -> None:
        self._notebook.expected_source_hashes.append(expected_source_hash)
        self._notebook._order.remove(self.id)
        if before is not None:
            index = self._notebook._order.index(before)
            self._notebook._order.insert(index, self.id)
        elif after is not None:
            index = self._notebook._order.index(after) + 1
            self._notebook._order.insert(index, self.id)
        else:
            self._notebook._order.append(self.id)

    def clear_outputs(self, *, expected_source_hash: str | None = None) -> "FakeCellHandle":
        self._notebook.expected_source_hashes.append(expected_source_hash)
        self._cell["outputs"] = []
        return self

    def run(self) -> FakeJob:
        if self.type != CellType.CODE:
            raise cli_main.click.ClickException(f"Cell {self.id} is {self.type.value}, not code")
        return self._notebook._create_job((self.id,))

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "type": self.type.value,
            "source": self.source,
            "outputs": list(self.outputs),
            "execution_count": self.execution_count,
        }


class FakeCellCollection:
    def __init__(self, notebook: "FakeNotebook"):
        self._notebook = notebook

    def __getitem__(self, cell_id: str) -> FakeCellHandle:
        if cell_id not in self._notebook._cells:
            raise cli_main.CellNotFoundError(cell_id)
        return FakeCellHandle(self._notebook, cell_id)

    def __iter__(self):
        for cell_id in self._notebook._order:
            yield FakeCellHandle(self._notebook, cell_id)

    def insert_code(
        self,
        source: str,
        *,
        id: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> FakeCellHandle:
        return self._insert("code", source, id=id, before=before, after=after)

    def insert_markdown(
        self,
        source: str,
        *,
        id: str | None = None,
        before: str | None = None,
        after: str | None = None,
    ) -> FakeCellHandle:
        return self._insert("markdown", source, id=id, before=before, after=after)

    def _insert(
        self,
        cell_type: str,
        source: str,
        *,
        id: str | None,
        before: str | None,
        after: str | None,
    ) -> FakeCellHandle:
        cell_id = id or f"cell-{len(self._notebook._order) + 1}"
        self._notebook._cells[cell_id] = {
            "id": cell_id,
            "cell_type": cell_type,
            "source": source,
            "outputs": [],
            "execution_count": None,
        }
        if before is not None:
            index = self._notebook._order.index(before)
            self._notebook._order.insert(index, cell_id)
        elif after is not None:
            index = self._notebook._order.index(after) + 1
            self._notebook._order.insert(index, cell_id)
        else:
            self._notebook._order.append(cell_id)
        return FakeCellHandle(self._notebook, cell_id)


@dataclass
class FakeCellStatus:
    id: str
    type: CellType
    source: str
    outputs: tuple[dict, ...]
    execution_count: int | None
    change_kinds: tuple[ChangeKind, ...] = ()

    def has_error_output(self) -> bool:
        return any(output.get("output_type") == "error" for output in self.outputs)

    def compact_dict(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        max_output_chars: int = 400,
    ) -> dict:
        return self._real_cell_status().compact_dict(
            full_source=full_source,
            include_outputs=include_outputs,
            full_output=full_output,
            max_output_chars=max_output_chars,
        )

    def _real_cell_status(self) -> CellStatus:
        return CellStatus(
            id=self.id,
            type=self.type,
            changed=False,
            change_kinds=self.change_kinds,
            source=self.source,
            outputs=self.outputs,
            execution_count=self.execution_count,
        )

    def output_mime_bundles(self, *, max_content_chars: int | None = None) -> list[dict]:
        return self._real_cell_status().output_mime_bundles(max_content_chars=max_content_chars)

    def mime_bundle_payload(self, *, max_content_chars: int | None = None) -> dict:
        return self._real_cell_status().mime_bundle_payload(max_content_chars=max_content_chars)

    def save_image_outputs(self, directory) -> list[str]:
        return self._real_cell_status().save_image_outputs(directory)

    def output_payload(
        self,
        *,
        max_chars: int = 400,
        full_output: bool = False,
        tail: bool = False,
    ) -> dict:
        return self._real_cell_status().output_payload(
            max_chars=max_chars,
            full_output=full_output,
            tail=tail,
        )


class FakeNotebookStatus:
    def __init__(
        self,
        notebook: "FakeNotebook",
        *,
        diff: bool = False,
        full: bool = False,
        max_output_chars: int = 400,
    ):
        self.notebook_path = notebook.path
        self.summary = f"{notebook.path} · {'diff' if diff else 'status'}"
        self.current = SimpleNamespace(token="snap-123")
        self.runtime = notebook.runtime.status
        self.cells = tuple(
            FakeCellStatus(
                id=cell_id,
                type=CellType(notebook._cells[cell_id]["cell_type"]),
                source=notebook._cells[cell_id]["source"],
                outputs=(
                    tuple(notebook._cells[cell_id]["outputs"])
                    if full
                    else tuple(
                        summarize_output(output, max_chars=max_output_chars, preserve_lines=True)
                        for output in notebook._cells[cell_id]["outputs"]
                    )
                ),
                execution_count=notebook._cells[cell_id]["execution_count"],
                change_kinds=((ChangeKind.ADDED,) if diff else ()),
            )
            for cell_id in notebook._order
        )

    def to_dict(self) -> dict:
        return {
            "summary": self.summary,
            "cells": [
                {
                    "id": cell.id,
                    "type": cell.type.value,
                    "source": cell.source,
                    "outputs": list(cell.outputs),
                    "execution_count": cell.execution_count,
                    "change_kinds": [kind.value for kind in cell.change_kinds],
                }
                for cell in self.cells
            ],
        }

    def aggregates(self) -> dict:
        code_cells = sum(1 for cell in self.cells if cell.type == CellType.CODE)
        markdown_cells = sum(1 for cell in self.cells if cell.type == CellType.MARKDOWN)
        executed_cells = sum(1 for cell in self.cells if cell.execution_count is not None)
        failed_cells = sum(1 for cell in self.cells if cell.has_error_output())
        output_count = sum(1 for cell in self.cells if cell.outputs)
        return {
            "cells_total": len(self.cells),
            "code_cells": code_cells,
            "markdown_cells": markdown_cells,
            "raw_cells": 0,
            "executed_cells": executed_cells,
            "failed_cells": failed_cells,
            "changed_cells": 0,
            "output_cells": output_count,
            "runtime_state": self.runtime.value,
            "snapshot": self.current.token,
            "summary": {
                "headline": self.summary,
                "cell_count": len(self.cells),
                "code_cells": code_cells,
                "markdown_cells": markdown_cells,
                "raw_cells": 0,
                "executed_cells": executed_cells,
                "failed_cells": failed_cells,
                "output_count": output_count,
                "runtime_state": self.runtime.value,
            },
        }

    def compact_cells(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        failed_only: bool = False,
        query: str | None = None,
        max_output_chars: int = 400,
    ) -> list[dict]:
        cells = []
        for cell in self.cells:
            if failed_only and not cell.has_error_output():
                continue
            payload = cell.compact_dict(
                full_source=full_source,
                include_outputs=include_outputs,
                full_output=full_output,
                max_output_chars=max_output_chars,
            )
            if query and query.lower() not in json.dumps(payload).lower():
                continue
            cells.append(payload)
        return cells

    def compact_dict(
        self,
        *,
        full_source: bool = False,
        include_outputs: bool = False,
        full_output: bool = False,
        failed_only: bool = False,
        query: str | None = None,
        max_output_chars: int = 400,
        include_details: bool = False,
    ) -> dict:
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

    def cell(self, cell_id: str) -> FakeCellStatus:
        for cell in self.cells:
            if cell.id == cell_id:
                return cell
        raise cli_main.CellNotFoundError(cell_id)

    def save_image_outputs(self, directory) -> list[str]:
        saved: list[str] = []
        for cell in self.cells:
            saved.extend(cell.save_image_outputs(directory))
        return saved


class FakeNotebook:
    def __init__(self, path: str):
        self.path = path
        self.runtime = FakeRuntime(self)
        self.cells = FakeCellCollection(self)
        self._cells: dict[str, dict] = {}
        self._order: list[str] = []
        self.created_jobs: list[FakeJob] = []
        self.next_job_transitions: list[list[dict]] = []
        self.status_full_args: list[bool] = []
        self.recorded_reads: list[dict[str, str | None]] = []
        self.expected_source_hashes: list[str | None] = []
        self.interrupted = False
        self.restarted = False

    def _create_job(self, cell_ids: tuple[str, ...]) -> FakeJob:
        transitions = self.next_job_transitions.pop(0) if self.next_job_transitions else None
        job = FakeJob(self, cell_ids, transitions)
        self.created_jobs.append(job)
        return job

    def run(self, *cell_ids: str) -> FakeJob:
        return self._create_job(tuple(cell_ids))

    def run_all(self) -> FakeJob:
        code_ids = tuple(
            cell_id for cell_id in self._order if self._cells[cell_id]["cell_type"] == "code"
        )
        return self._create_job(code_ids)

    def restart(self) -> FakeRuntime:
        self.restarted = True
        self.runtime.status = RuntimeStatus.LIVE_ATTACHED
        return self.runtime

    def interrupt(self) -> None:
        self.interrupted = True

    def status(
        self,
        *,
        full: bool = False,
        full_source: bool = False,  # noqa: ARG002
        max_output_chars: int = 400,
    ) -> FakeNotebookStatus:
        self.status_full_args.append(full)
        return FakeNotebookStatus(self, full=full, max_output_chars=max_output_chars)

    def diff(self, *, snapshot, full: bool = False) -> FakeNotebookStatus:  # noqa: ARG002
        return FakeNotebookStatus(self, diff=True, full=full)

    def _record_reads(
        self,
        status: FakeNotebookStatus,  # noqa: ARG002
        displayed_sources: dict[str, str | None],
    ) -> None:
        self.recorded_reads.append(displayed_sources)


@pytest.fixture
def runner():
    return CliRunner()


@pytest.fixture
def fake_notebooks(monkeypatch):
    notebooks: dict[str, FakeNotebook] = {}

    def factory(path: str, create: bool = False, **kwargs):  # noqa: ARG001
        if path not in notebooks and not create:
            raise cli_main.NotebookNotFoundError(path)
        was_created = path not in notebooks
        nb = notebooks.setdefault(path, FakeNotebook(path))
        nb._was_created = was_created
        return nb

    monkeypatch.setattr(cli_main, "connect", factory)
    return notebooks


def test_cli_help(runner):
    result = runner.invoke(cli, ["--help"])
    assert result.exit_code == 0
    for cmd in [
        "create",
        "ix",
        "exec",
        "edit",
        "run-all",
        "restart",
        "restart-run-all",
        "interrupt",
        "status",
        "diff",
        "cat",
        "job",
        "runtime",
        "setup",
    ]:
        assert cmd in result.output


def test_cli_home_view_reports_server_state_and_hints(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.chdir(tmp_path)

    class FakeControl:
        def list_jobs(self) -> dict:
            return {"jobs": []}

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, [])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "home"
    assert payload["bin"] == "hypernote"
    assert payload["server_reachable"] is True
    assert payload["active_job_count"] == 0
    assert any("create tmp/demo.ipynb --empty" in hint for hint in payload["hints"])
    assert any("setup doctor" in hint for hint in payload["hints"])


def test_cli_home_view_surfaces_unreachable_server_without_crashing(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)

    class FakeControl:
        def list_jobs(self) -> dict:
            raise RuntimeError("connection refused")

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, [])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "home"
    assert payload["server_reachable"] is False
    assert "connection refused" in payload["server_error"]
    assert any("setup serve" in hint for hint in payload["hints"])


def test_ix_non_tty_returns_compact_json_by_default(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [{"status": JobStatus.SUCCEEDED, "execution_counts": {"cell-1": 1}}]
    )

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "print(1)"])

    assert result.exit_code == 0
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["command"] == "ix"
    assert payload["job"]["status"] == "succeeded"
    assert payload["inserted_cells"][0]["id"] == "cell-1"
    assert any("hypernote cat demo.ipynb" in hint for hint in payload["hints"])
    assert any("hypernote status demo.ipynb" in hint for hint in payload["hints"])


def test_json_output_ceiling_spills_large_payload_to_disposable_file(
    runner,
    fake_notebooks,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.chdir(tmp_path)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "x" * 5_000}]
                },
                "execution_counts": {"cell-1": 1},
            }
        ]
    )

    result = runner.invoke(
        cli,
        ["--output-limit-bytes", "300", "ix", "demo.ipynb", "-s", "print('x' * 5000)"],
    )

    assert result.exit_code == 0
    envelope = json.loads(result.output)
    assert envelope["output_limited"] is True
    assert envelope["output_bytes"] > 5_000
    spilled = Path(envelope["output_file"])
    assert spilled.exists()
    assert stat.S_IMODE(spilled.stat().st_mode) == stat.S_IRUSR | stat.S_IWUSR
    full_payload = json.loads(spilled.read_text())
    assert full_payload["inserted_cells"][0]["outputs"][0]["text"] == "x" * 5_000


def test_no_output_limit_is_explicit_escape_hatch(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "x" * 1_000}]
                },
                "execution_counts": {"cell-1": 1},
            }
        ]
    )

    result = runner.invoke(
        cli,
        [
            "--output-limit-bytes",
            "300",
            "--no-output-limit",
            "ix",
            "demo.ipynb",
            "-s",
            "print('x' * 1000)",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "ix"
    assert payload["inserted_cells"][0]["outputs"][0]["text"] == "x" * 1_000


def test_ix_brief_returns_low_noise_json(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": ["42\n"]}]
                },
                "execution_counts": {"cell-1": 1},
            }
        ]
    )

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "print(42)", "--brief"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload == {
        "command": "ix",
        "path": "demo.ipynb",
        "status": "succeeded",
        "job_id": "job-1",
        "cell_ids": ["cell-1"],
        "cells": [
            {
                "id": "cell-1",
                "type": "code",
                "execution_count": 1,
                "output_count": 1,
                "has_error_output": False,
                "output_preview": "42",
            }
        ],
    }


def test_exec_brief_includes_rerun_cell_output_preview(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(42)", id="code-1")
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "code-1": [{"output_type": "stream", "name": "stdout", "text": "42\n"}]
                },
                "execution_counts": {"code-1": 2},
            }
        ]
    )

    result = runner.invoke(cli, ["exec", "demo.ipynb", "code-1", "--brief"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "exec"
    assert payload["status"] == "succeeded"
    assert payload["cell_ids"] == ["code-1"]
    assert payload["cells"][0]["id"] == "code-1"
    assert payload["cells"][0]["output_preview"] == "42"
    assert "hints" not in payload


def test_ix_brief_rejects_conflicting_modes_before_insert(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))

    result = runner.invoke(
        cli,
        ["ix", "demo.ipynb", "-s", "print(1)", "--brief", "--no-wait", "--human"],
    )

    assert result.exit_code != 0
    assert "--brief cannot be combined" in result.output
    assert nb._order == []
    assert nb.created_jobs == []


def test_ix_batch_brief_rejects_stream_json_before_insert(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--brief",
            "--stream-json",
            "--cells-json",
            json.dumps(
                [
                    {"id": "intro-md", "type": "markdown", "source": "# Intro"},
                    {"id": "setup-cell", "type": "code", "source": "print(1)"},
                ]
            ),
        ],
    )

    assert result.exit_code != 0
    assert "--brief cannot be combined" in result.output
    assert nb._order == []
    assert nb.created_jobs == []


def test_exec_brief_rejects_conflicting_modes_before_run(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")

    result = runner.invoke(
        cli,
        ["exec", "demo.ipynb", "code-1", "--brief", "--no-wait", "--human"],
    )

    assert result.exit_code != 0
    assert "--brief cannot be combined" in result.output
    assert nb.created_jobs == []


def test_exec_brief_no_wait_marks_cell_outputs_not_current(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("print(42)", id="code-1")
    nb._cells[cell.id]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": "old value\n"}
    ]
    nb._cells[cell.id]["execution_count"] = 1
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "code-1": [{"output_type": "stream", "name": "stdout", "text": "new value\n"}]
                },
                "execution_counts": {"code-1": 2},
            }
        ]
    )

    result = runner.invoke(cli, ["exec", "demo.ipynb", "code-1", "--brief", "--no-wait"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["status"] == "running"
    assert payload["cells"][0]["id"] == "code-1"
    assert payload["cells"][0]["execution_count"] is None
    assert payload["cells"][0]["output_count"] == 0
    assert payload["cells"][0]["outputs_current"] is False
    assert "output_preview" not in payload["cells"][0]


def test_ix_tty_streams_human_progress_by_default(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: True)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.RUNNING,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "42\n"}]
                },
            },
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "42\n"}]
                },
                "execution_counts": {"cell-1": 1},
            },
        ]
    )

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "print(42)"])

    assert result.exit_code == 0
    assert "Started job" in result.output
    assert "42" in result.output
    assert "succeeded" in result.output


def test_ix_stream_json_emits_events(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.RUNNING,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "tick:0\n"}]
                },
            },
            {
                "status": JobStatus.SUCCEEDED,
                "outputs": {
                    "cell-1": [{"output_type": "stream", "name": "stdout", "text": "tick:0\n"}]
                },
                "execution_counts": {"cell-1": 1},
            },
        ]
    )

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "print(1)", "--stream-json"])

    assert result.exit_code == 0
    events = [json.loads(line) for line in result.output.strip().splitlines()]
    event_names = [event["event"] for event in events]
    assert "cell_inserted" in event_names
    assert "job_started" in event_names
    assert "output_delta" in event_names
    assert "job_completed" in event_names


def test_stream_deltas_normalize_list_form_text():
    previous = ({"output_type": "stream", "name": "stdout", "text": ["one\n"]},)
    current = (
        {
            "output_type": "stream",
            "name": "stdout",
            "text": ["one\n", "two\n"],
        },
    )

    assert cli_main._output_deltas(previous, current) == [
        {"output_type": "stream", "name": "stdout", "text": "two\n"}
    ]


def test_create_empty_removes_default_cells_on_new_notebook(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    # Notebook does not exist yet — factory will mark _was_created=True
    result = runner.invoke(cli, ["create", "new.ipynb", "--empty"])
    nb = fake_notebooks["new.ipynb"]

    assert result.exit_code == 0
    assert len(nb._order) == 0
    payload = json.loads(result.output)
    assert payload["command"] == "create"


def test_create_empty_preserves_cells_on_existing_notebook(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("existing.ipynb", FakeNotebook("existing.ipynb"))
    nb.cells.insert_code("print(1)", id="existing-cell")

    result = runner.invoke(cli, ["create", "existing.ipynb", "--empty"])

    assert result.exit_code == 0
    assert len(nb._order) == 1  # cells NOT deleted on existing notebook
    payload = json.loads(result.output)
    assert payload["command"] == "create"


def test_exec_on_markdown_cell_fails_clearly(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_markdown("hello", id="md-1")

    result = runner.invoke(cli, ["exec", "demo.ipynb", "md-1"])

    assert result.exit_code != 0
    assert "not code" in result.output


def test_batch_ix_no_wait_is_rejected(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--cells-json",
            json.dumps(
                [
                    {"type": "markdown", "source": "# Title"},
                    {"type": "code", "source": "print(1)"},
                ]
            ),
            "--no-wait",
        ],
    )

    assert result.exit_code != 0
    assert "batch ix does not support --no-wait" in result.output


def test_batch_ix_reports_partial_state_after_failure(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.FAILED,
                "execution_counts": {"setup-cell": 1},
            }
        ]
    )

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--cells-json",
            json.dumps(
                [
                    {"id": "intro-md", "type": "markdown", "source": "# Intro"},
                    {"id": "setup-cell", "type": "code", "source": "raise RuntimeError('boom')"},
                    {"id": "later-cell", "type": "code", "source": "print('later')"},
                ]
            ),
        ],
    )

    # A halted batch reports failure both in the JSON summary and via a nonzero
    # exit code, so scripts can branch without parsing the payload.
    assert result.exit_code == 1
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["status"] == "error"
    assert payload["halt_reason"] == "job_failed"
    assert payload["last_processed_cell_id"] == "setup-cell"
    assert payload["cells_inserted"] == 2
    assert payload["cells_total"] == 3
    assert payload["cells_remaining"] == 1
    assert [entry["cell_id"] for entry in payload["results"]] == ["intro-md", "setup-cell"]


def test_batch_ix_brief_reports_partial_state_after_failure(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append(
        [
            {
                "status": JobStatus.FAILED,
                "outputs": {
                    "setup-cell": [
                        {
                            "output_type": "error",
                            "ename": "RuntimeError",
                            "evalue": "boom",
                            "traceback": ["RuntimeError: boom"],
                        }
                    ]
                },
                "execution_counts": {"setup-cell": 1},
            }
        ]
    )

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--brief",
            "--cells-json",
            json.dumps(
                [
                    {"id": "intro-md", "type": "markdown", "source": "# Intro"},
                    {"id": "setup-cell", "type": "code", "source": "raise RuntimeError('boom')"},
                    {"id": "later-cell", "type": "code", "source": "print('later')"},
                ]
            ),
        ],
    )

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "error"
    assert payload["halt_reason"] == "job_failed"
    assert payload["last_processed_cell_id"] == "setup-cell"
    assert payload["cells_inserted"] == 2
    assert payload["cells_total"] == 3
    assert payload["cells_remaining"] == 1
    assert [entry["id"] for entry in payload["results"]] == ["intro-md", "setup-cell"]
    assert payload["results"][1]["has_error_output"] is True
    assert "hints" not in payload


def test_run_all_exits_nonzero_when_job_fails(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["run-all", "demo.ipynb", "--json"])

    # Failure surfaces in both the JSON payload and the exit code.
    assert result.exit_code == 1
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["job"]["status"] == "failed"


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.INTERRUPTED])
def test_exec_hints_at_the_cell_that_ended_the_job(runner, fake_notebooks, monkeypatch, status):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("while True: pass", id="code-1")
    nb.next_job_transitions.append([{"status": status}])

    result = runner.invoke(cli, ["exec", "demo.ipynb", "code-1", "--json"])

    assert result.exit_code == 1
    hints = json.loads(result.output.strip().splitlines()[-1])["hints"]
    assert "hypernote cat demo.ipynb --output code-1" in str(hints)


def test_run_all_exits_zero_when_job_succeeds(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(42)", id="code-1")

    result = runner.invoke(cli, ["run-all", "demo.ipynb", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["job"]["status"] == "succeeded"


def test_restart_run_all_exits_nonzero_when_job_fails(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["restart-run-all", "demo.ipynb", "--json"])

    assert result.exit_code == 1
    assert nb.restarted is True
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["job"]["status"] == "failed"


def test_exec_exits_nonzero_when_job_fails(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["exec", "demo.ipynb", "code-1", "--brief"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"


def test_single_ix_exits_nonzero_when_job_fails(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "raise RuntimeError('boom')", "--brief"])

    assert result.exit_code == 1
    payload = json.loads(result.output)
    assert payload["status"] == "failed"


def test_exec_no_wait_exits_zero_even_when_unresolved(runner, fake_notebooks, monkeypatch):
    # --no-wait opts out of waiting for the result, so the exit code cannot
    # reflect a failure that has not happened yet; it stays 0.
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["exec", "demo.ipynb", "code-1", "--brief", "--no-wait"])

    assert result.exit_code == 0


def test_batch_ix_brief_emits_only_final_aggregate_with_output_previews(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.extend(
        [
            [
                {
                    "status": JobStatus.SUCCEEDED,
                    "outputs": {
                        "setup-cell": [
                            {"output_type": "stream", "name": "stdout", "text": "setup ok\n"}
                        ]
                    },
                    "execution_counts": {"setup-cell": 1},
                }
            ],
            [
                {
                    "status": JobStatus.SUCCEEDED,
                    "outputs": {
                        "final-cell": [
                            {
                                "output_type": "stream",
                                "name": "stdout",
                                "text": "final 42\n",
                            }
                        ]
                    },
                    "execution_counts": {"final-cell": 2},
                }
            ],
        ]
    )

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--brief",
            "--cells-json",
            json.dumps(
                [
                    {"id": "intro-md", "type": "markdown", "source": "# Intro"},
                    {"id": "setup-cell", "type": "code", "source": "print('setup ok')"},
                    {"id": "final-cell", "type": "code", "source": "print('final 42')"},
                ]
            ),
        ],
    )

    assert result.exit_code == 0
    lines = result.output.strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["status"] == "ok"
    assert payload["cells_inserted"] == 3
    assert payload["cells_total"] == 3
    assert "hints" not in payload
    assert [entry["id"] for entry in payload["results"]] == [
        "intro-md",
        "setup-cell",
        "final-cell",
    ]
    assert payload["results"][0]["output_count"] == 0
    assert payload["results"][1]["output_preview"] == "setup ok"
    assert payload["results"][2]["output_preview"] == "final 42"


def test_markdown_ix_brief_returns_low_noise_insert_payload(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))

    result = runner.invoke(
        cli,
        [
            "ix",
            "demo.ipynb",
            "--cells-json",
            json.dumps([{"id": "intro-md", "type": "markdown", "source": "# Intro"}]),
            "--brief",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload == {
        "command": "ix",
        "path": "demo.ipynb",
        "status": "ok",
        "cell_ids": ["intro-md"],
        "cells": [
            {
                "id": "intro-md",
                "type": "markdown",
                "execution_count": None,
                "output_count": 0,
                "has_error_output": False,
            }
        ],
    }


def test_ix_failure_returns_repair_hints(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.next_job_transitions.append([{"status": JobStatus.FAILED}])

    result = runner.invoke(cli, ["ix", "demo.ipynb", "-s", "raise RuntimeError('boom')"])

    # Nonzero exit on failure, but the JSON payload and repair hints are still
    # emitted first so callers retain the recovery guidance.
    assert result.exit_code == 1
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["job"]["status"] == "failed"
    assert any("edit replace demo.ipynb cell-1" in hint for hint in payload["hints"])
    assert any("exec demo.ipynb cell-1" in hint for hint in payload["hints"])


def test_edit_replace_maps_to_sdk_mutation(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")

    result = runner.invoke(cli, ["edit", "replace", "demo.ipynb", "code-1", "-s", "print(2)"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["cell"]["source"] == "print(2)"


def test_edit_replace_brief_omits_stale_outputs(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    nb._cells[cell.id]["outputs"] = [
        {
            "output_type": "error",
            "ename": "RuntimeError",
            "evalue": "boom",
            "traceback": ["RuntimeError: boom"],
        }
    ]

    result = runner.invoke(
        cli,
        ["edit", "replace", "demo.ipynb", "code-1", "-s", "print(2)", "--brief"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload == {
        "command": "edit.replace",
        "path": "demo.ipynb",
        "cell": {
            "id": "code-1",
            "type": "code",
            "execution_count": None,
            "source_preview": "print(2)",
            "outputs_preserved": 1,
        },
    }


def test_status_and_diff_surface_observation_model(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")

    status_result = runner.invoke(cli, ["status", "demo.ipynb"])
    diff_result = runner.invoke(cli, ["diff", "demo.ipynb", "--snapshot", "snap-123"])

    assert status_result.exit_code == 0
    assert diff_result.exit_code == 0
    assert json.loads(status_result.output)["command"] == "status"
    assert json.loads(diff_result.output)["command"] == "diff"


def test_status_returns_summary_first_payload_with_hints_and_truncation(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    long_source = "print('" + ("x" * 200) + "')"
    nb.cells.insert_code(long_source, id="code-1")
    nb._cells["code-1"]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": "y" * 500}
    ]
    nb._cells["code-1"]["execution_count"] = 1

    result = runner.invoke(cli, ["status", "demo.ipynb"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "status"
    assert payload["cells_total"] == 1
    assert payload["executed_cells"] == 1
    assert payload["failed_cells"] == 0
    assert payload["snapshot"] == "snap-123"
    cell = payload["cells"][0]
    assert cell["source_truncated"] is True
    assert cell["output_truncated"] is True
    assert "use --full" in cell["source_hint"]
    assert "use --full-output" in cell["output_hint"]
    assert any("hypernote cat demo.ipynb" in hint for hint in payload["hints"])
    assert nb.status_full_args == [False]


def test_status_brief_omits_snapshot_and_hints(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")

    result = runner.invoke(cli, ["status", "demo.ipynb", "--brief"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "status"
    assert payload["cells_total"] == 1
    assert payload["summary"]["cell_count"] == 1
    assert "snapshot" not in payload
    assert "hints" not in payload
    assert "cells" not in payload
    assert nb.status_full_args == [False]


def test_cat_defaults_to_compact_cells_and_truncates_outputs(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    long_source = "value = '" + ("x" * 180) + "'"
    nb.cells.insert_code(long_source, id="code-1")
    nb._cells["code-1"]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": "z" * 500}
    ]
    nb._cells["code-1"]["execution_count"] = 1

    result = runner.invoke(cli, ["cat", "demo.ipynb"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["summary"]["cell_count"] == 1
    assert payload["summary"]["output_count"] == 1
    cell = payload["cells"][0]
    assert "source_preview" in cell
    assert "source" not in cell
    assert cell["source_truncated"] is True
    output = cell["outputs"][0]
    assert output["truncated"] is True
    assert output["total_chars"] == 500
    assert "use --full-output" in output["hint"]
    assert any("hypernote status demo.ipynb" in hint for hint in payload["hints"])
    assert nb.status_full_args == [False]


def test_home_without_subcommand_returns_live_state_payload(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.ipynb").write_text("{}")

    class FakeControl:
        def list_jobs(self) -> dict:
            return {
                "jobs": [
                    {
                        "job_id": "job-1",
                        "status": "running",
                        "notebook_id": "demo.ipynb",
                        "target_cells": '["cell-1"]',
                    }
                ]
            }

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, [])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "home"
    assert payload["server_reachable"] is True
    assert payload["active_job_count"] == 1
    assert payload["workspace_notebook_count"] == 1
    assert payload["hints"]


def test_home_without_subcommand_accepts_list_target_cells(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "demo.ipynb").write_text("{}")

    class FakeControl:
        def list_jobs(self) -> dict:
            return {
                "jobs": [
                    {
                        "job_id": "job-1",
                        "status": "running",
                        "notebook_id": "demo.ipynb",
                        "target_cells": ["cell-1", "cell-2"],
                    }
                ]
            }

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, [])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["active_job_count"] == 1
    assert payload["active_jobs"][0]["target_cell_count"] == 2


def test_status_returns_aggregates_and_hints(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.runtime.status = RuntimeStatus.LIVE_ATTACHED
    nb.cells.insert_code("print(1)", id="code-1")

    result = runner.invoke(cli, ["status", "demo.ipynb"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "status"
    assert payload["cells_total"] == 1
    assert payload["runtime_state"] == "live-attached"
    assert payload["hints"]


def test_cat_cell_returns_compact_summary_and_hints(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("print('hello')", id="code-1")
    nb._cells[cell.id]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "hello\n"}]
    nb._cells[cell.id]["execution_count"] = 1

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--cell", "code-1"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["cell_id"] == "code-1"
    assert len(payload["cells"]) == 1
    assert payload["hints"]


def test_cat_output_payload_keeps_command_and_path_envelope(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("print('hello')", id="code-1")
    nb._cells[cell.id]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "hello\n"}]

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--output", "code-1"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["path"] == "demo.ipynb"
    assert payload["cell_id"] == "code-1"
    assert payload["selected_cell_id"] == "code-1"
    assert payload["summary"]["output_count"] == 1


def test_cat_output_brief_keeps_output_without_summary_or_hints(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("print('hello')", id="code-1")
    nb._cells[cell.id]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": ["hello\n"]}
    ]

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--output", "code-1", "--brief"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["path"] == "demo.ipynb"
    assert payload["cell_id"] == "code-1"
    assert payload["outputs"][0]["text"] == "hello\n"
    assert "summary" not in payload
    assert "hints" not in payload
    assert nb.status_full_args == [False]


def test_cat_full_output_returns_large_ansi_text_without_name_error(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("render_large_template()", id="template-cell")
    raw_text = "\x1b[32m" + ("rendered-line\n" * 100) + "\x1b[0m"
    nb._cells[cell.id]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": raw_text}]

    result = runner.invoke(
        cli,
        ["cat", "demo.ipynb", "--output", "template-cell", "--full-output"],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    output = payload["outputs"][0]
    assert output["text"] == "rendered-line\n" * 100
    assert "truncated" not in output


def test_cat_tail_output_payload_surfaces_tail_truncation_metadata(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    cell = nb.cells.insert_code("print('hello')", id="code-1")
    nb._cells[cell.id]["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "x" * 500}]

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--tail-output", "code-1"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["path"] == "demo.ipynb"
    assert payload["tail_output_truncated"] is True
    assert payload["tail_output_total_chars"] == 500


CLI_PNG_SOURCE_BYTES = b"\x89PNG\r\n\x1a\nfake-image-bytes"
CLI_PNG_BASE64 = base64.b64encode(CLI_PNG_SOURCE_BYTES).decode()


def _insert_fake_plot_cell(nb: FakeNotebook, cell_id: str = "plot-1") -> None:
    nb.cells.insert_code("plt.plot([1, 2, 3])", id=cell_id)
    nb._cells[cell_id]["outputs"] = [
        {
            "output_type": "display_data",
            "data": {
                "image/png": CLI_PNG_BASE64,
                "text/html": "<div>figure</div>",
                "text/plain": "<Figure size 640x480>",
            },
            "metadata": {"image/png": {"width": 640}},
        }
    ]
    nb._cells[cell_id]["execution_count"] = 1


def test_cat_mime_returns_raw_bundles_with_truncation(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--mime", "plot-1", "--max-output", "20"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["path"] == "demo.ipynb"
    assert payload["cell_id"] == "plot-1"
    assert payload["selected_cell_id"] == "plot-1"
    assert payload["output_count"] == 1
    bundle = payload["mime_bundles"][0]
    assert bundle["output_type"] == "display_data"
    assert bundle["data"]["image/png"] == CLI_PNG_BASE64[:20]
    assert bundle["data"]["text/html"] == "<div>figure</div>"
    assert bundle["data_truncated"]["image/png"] == len(CLI_PNG_BASE64)
    assert bundle["metadata"] == {"image/png": {"width": 640}}


def test_cat_mime_full_output_returns_intact_payloads(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--mime", "plot-1", "--full-output"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    bundle = payload["mime_bundles"][0]
    assert bundle["data"]["image/png"] == CLI_PNG_BASE64
    assert "data_truncated" not in bundle


def test_cat_mime_full_flag_alone_does_not_bypass_truncation(runner, fake_notebooks, monkeypatch):
    # --full controls source only; output fullness needs --full-output, the same
    # contract as --output/--tail-output (no special case for --mime).
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(
        cli, ["cat", "demo.ipynb", "--mime", "plot-1", "--full", "--max-output", "20"]
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    bundle = payload["mime_bundles"][0]
    assert bundle["data"]["image/png"] == CLI_PNG_BASE64[:20]
    assert bundle["data_truncated"]["image/png"] == len(CLI_PNG_BASE64)


def test_cat_mime_brief_drops_summary_and_hints(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--mime", "plot-1", "--brief"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["mime_bundles"]
    assert "summary" not in payload
    assert "hints" not in payload


def test_cat_mime_conflicts_with_other_focused_reads(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--mime", "plot-1", "--output", "plot-1"])

    assert result.exit_code != 0
    assert "Choose only one" in result.output


def test_cat_save_images_writes_decoded_files_and_reports_paths(
    runner,
    fake_notebooks,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)
    target = tmp_path / "images"

    result = runner.invoke(
        cli,
        ["cat", "demo.ipynb", "--output", "plot-1", "--save-images", str(target)],
    )

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "cat"
    assert payload["cell_id"] == "plot-1"
    assert payload["saved_images"] == [str(target / "plot-1-out0.png")]
    assert (target / "plot-1-out0.png").read_bytes() == CLI_PNG_SOURCE_BYTES


def test_cat_save_images_without_selector_saves_images_from_all_cells(
    runner,
    fake_notebooks,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb, cell_id="plot-1")
    _insert_fake_plot_cell(nb, cell_id="plot-2")
    target = tmp_path / "images"

    result = runner.invoke(cli, ["cat", "demo.ipynb", "--save-images", str(target)])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["saved_images"] == [
        str(target / "plot-1-out0.png"),
        str(target / "plot-2-out0.png"),
    ]
    assert (target / "plot-2-out0.png").read_bytes() == CLI_PNG_SOURCE_BYTES


def test_cat_hints_point_at_save_images_when_image_outputs_present(
    runner,
    fake_notebooks,
    monkeypatch,
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    _insert_fake_plot_cell(nb)

    result = runner.invoke(cli, ["cat", "demo.ipynb"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert any("--save-images" in hint for hint in payload["hints"])
    assert any("plot-1" in hint for hint in payload["hints"])


def test_job_get_and_stdin_use_sdk_control(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)

    class FakeControl:
        def get_job_payload(self, job_id: str) -> dict:
            return {"job_id": job_id, "status": "running"}

        def send_job_stdin(self, job_id: str, value: str) -> dict:
            return {"job_id": job_id, "sent": True, "value": value}

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    get_result = runner.invoke(cli, ["job", "get", "job-1"])
    stdin_result = runner.invoke(cli, ["job", "stdin", "job-1", "--value", "gilad"])

    assert get_result.exit_code == 0
    assert stdin_result.exit_code == 0
    assert json.loads(get_result.output)["job_id"] == "job-1"
    assert json.loads(stdin_result.output)["sent"] is True


def test_job_await_uses_sdk_control_lookup(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")
    job = nb._create_job(("code-1",))
    job.status = JobStatus.SUCCEEDED

    class FakeControl:
        def get_job(self, job_id: str) -> FakeJob:
            assert job_id == "job-1"
            return job

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["job", "await", "job-1"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["command"] == "job.await"
    assert payload["job"]["status"] == "succeeded"


def test_job_await_exits_nonzero_when_job_fails(runner, fake_notebooks, monkeypatch):
    # job await is the async counterpart to exec/run-all (exec --no-wait, then
    # job await), so a failed job surfaces in its exit code just like a direct run.
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("raise RuntimeError('boom')", id="code-1")
    job = nb._create_job(("code-1",))
    job.status = JobStatus.FAILED

    class FakeControl:
        def get_job(self, job_id: str) -> FakeJob:
            assert job_id == "job-1"
            return job

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["job", "await", "job-1"])

    assert result.exit_code == 1
    payload = json.loads(result.output.strip().splitlines()[-1])
    assert payload["job"]["status"] == "failed"


def test_setup_doctor_uses_sdk_control(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)

    class FakeControl:
        def list_jobs(self) -> dict:
            return {"jobs": []}

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["hypernote_api"] == "ok"
    assert payload["jobs_endpoint"] is True


def test_setup_doctor_reports_default_kernel_launcher(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)

    class FakeControl:
        def list_jobs(self) -> dict:
            return {"jobs": []}

        def get_kernelspec(self, kernel_name: str) -> dict:
            assert kernel_name == "python3"
            return {"name": "python3", "spec": {"argv": ["/repo/.venv/bin/python", "-m"]}}

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["hypernote_api"] == "ok"
    assert payload["default_kernel"] == "/repo/.venv/bin/python"


def test_setup_doctor_reports_jupyterlab_integration_stack(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.setattr(cli_main, "_running_jupyter_servers", lambda: [], raising=False)

    class FakeControl:
        def get_server_diagnostics(self) -> dict:
            return {
                "jupyter_server_nbmodel": "ok",
                "jupyter_server_ydoc": "ok",
            }

        def list_jobs(self) -> dict:
            return {"jobs": []}

        def get_kernelspec(self, kernel_name: str) -> dict:
            assert kernel_name == "python3"
            return {"name": "python3", "spec": {"argv": ["/repo/.venv/bin/python", "-m"]}}

        def get_lab_extensions(self) -> list[dict]:
            return [
                {"name": "@jupyter/collaboration-extension", "enabled": True, "status": "ok"},
                {"name": "@jupyter/docprovider-extension", "enabled": True, "status": "ok"},
            ]

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["hypernote_api"] == "ok"
    assert payload["jupyter_server_nbmodel"] == "ok"
    assert payload["jupyter_server_ydoc"] == "ok"
    assert payload["jupyterlab"] == "ok"
    assert payload["jupyter_collaboration"] == "ok"
    assert payload["jupyter_docprovider"] == "ok"


def test_setup_doctor_warns_about_duplicate_servers_for_same_workspace(
    runner,
    monkeypatch,
    tmp_path,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [
            {
                "url": "http://127.0.0.1:8888/",
                "port": 8888,
                "root_dir": str(tmp_path),
                "pid": 111,
            },
            {
                "url": "http://127.0.0.1:8889/",
                "port": 8889,
                "root_dir": str(tmp_path),
                "pid": 222,
            },
        ],
    )

    class FakeControl:
        def list_jobs(self) -> dict:
            return {"jobs": []}

        def get_kernelspec(self, kernel_name: str) -> dict:
            assert kernel_name == "python3"
            return {"name": "python3", "spec": {"argv": ["/repo/.venv/bin/python", "-m"]}}

        def get_lab_extensions(self) -> list[dict]:
            return []

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["duplicate_servers"][0]["port"] == 8889
    assert any("another Jupyter server" in warning for warning in payload["warnings"])


def test_setup_doctor_does_not_flag_wildcard_bind_as_duplicate(
    runner,
    monkeypatch,
    tmp_path,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [
            {
                "url": "http://0.0.0.0:8888/",
                "port": 8888,
                "root_dir": str(tmp_path),
                "pid": 111,
            },
        ],
    )

    class FakeControl:
        def get_server_diagnostics(self) -> dict:
            return {
                "jupyter_server_nbmodel": "ok",
                "jupyter_server_ydoc": "ok",
            }

        def list_jobs(self) -> dict:
            return {"jobs": []}

        def get_kernelspec(self, kernel_name: str) -> dict:
            assert kernel_name == "python3"
            return {"name": "python3", "spec": {"argv": ["/repo/.venv/bin/python", "-m"]}}

        def get_lab_extensions(self) -> list[dict]:
            return []

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert "duplicate_servers" not in payload


def test_setup_serve_launches_jupyterlab_with_browser_by_default(
    runner,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(cli_main.importlib.util, "find_spec", lambda name: object())
    captured: dict[str, object] = {}

    def fake_run(cmd, cwd, check):  # noqa: ANN001
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["check"] = check
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_main.subprocess, "run", fake_run)

    result = runner.invoke(
        cli,
        [
            "--server",
            "http://127.0.0.1:8899",
            "setup",
            "serve",
            "--root",
            str(tmp_path),
        ],
    )

    assert result.exit_code == 0
    assert "Starting Hypernote JupyterLab server at http://127.0.0.1:8899" in result.output
    cmd = captured["cmd"]
    assert cmd[:3] == [cli_main.sys.executable, "-m", "jupyterlab"]
    assert "--no-browser" not in cmd
    assert "--ServerApp.ip=127.0.0.1" in cmd
    assert "--ServerApp.port=8899" in cmd
    assert f"--ServerApp.root_dir={tmp_path.resolve()}" in cmd
    assert f"--ServerApp.jpserver_extensions={cli_main.HYPERNOTE_EXTENSION_FLAGS}" in cmd
    assert "--YDocExtension.ystore_class=jupyter_server_ydoc.stores.TempFileYStore" in cmd
    assert "--ServerApp.disable_check_xsrf=True" not in cmd
    assert not any(argument.startswith("--IdentityProvider.token=") for argument in cmd)
    assert captured["cwd"] == str(tmp_path.resolve())
    assert captured["check"] is False


def test_setup_serve_rejects_non_loopback_host(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main.importlib.util, "find_spec", lambda name: object())

    def unexpected_run(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("server must not start")

    monkeypatch.setattr(cli_main.subprocess, "run", unexpected_run)

    result = runner.invoke(
        cli,
        [
            "--server",
            "http://0.0.0.0:8899",
            "setup",
            "serve",
            "--root",
            str(tmp_path),
        ],
    )

    assert result.exit_code != 0
    assert "local-only" in result.output
    assert "127.0.0.1" in result.output


@pytest.mark.parametrize("host", ["localhost", "localhost.", "127.0.0.2", "::1"])
def test_setup_serve_accepts_loopback_host_forms(host):
    cli_main._require_loopback_host(host)


def test_setup_serve_formats_ipv6_url():
    assert cli_main._server_url("::1", 8899) == "http://[::1]:8899"


@pytest.mark.parametrize("host", ["example.com", "192.168.1.10", "0.0.0.0", "::"])
def test_setup_serve_rejects_non_loopback_host_forms(host):
    with pytest.raises(cli_main.click.ClickException, match="local-only"):
        cli_main._require_loopback_host(host)


def test_explicit_token_wins_over_running_server_discovery(monkeypatch):
    config = cli_main.CLIConfig(
        server="http://127.0.0.1:8888",
        token="explicit-token",
        actor_id="cli-agent",
        actor_type="agent",
        timeout=30,
        json_output_limit_bytes=None,
    )
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [{"url": config.server, "token": "discovered-token"}],
    )

    assert cli_main._resolved_token(config) == "explicit-token"


def test_token_is_discovered_from_matching_local_jupyter_server(monkeypatch):
    config = cli_main.CLIConfig(
        server="http://127.0.0.1:8888",
        token=None,
        actor_id="cli-agent",
        actor_type="agent",
        timeout=30,
        json_output_limit_bytes=None,
    )
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [
            {"url": "http://127.0.0.1:9999", "token": "wrong-server"},
            {"url": "http://localhost:8888", "token": "local-token"},
        ],
    )

    assert cli_main._resolved_token(config) == "local-token"


@pytest.mark.parametrize(
    "configured_server",
    [
        "http://remote.example:8888",
        "https://localhost:8888",
        "http://localhost:8888/other-base",
    ],
)
def test_generated_token_is_not_discovered_for_a_different_server(
    monkeypatch,
    configured_server,
):
    config = cli_main.CLIConfig(
        server=configured_server,
        token=None,
        actor_id="cli-agent",
        actor_type="agent",
        timeout=30,
        json_output_limit_bytes=None,
    )
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [{"url": "http://0.0.0.0:8888/", "token": "local-token"}],
    )

    assert cli_main._resolved_token(config) is None


def test_generated_token_is_discovered_for_loopback_access_to_a_wildcard_bind(monkeypatch):
    config = cli_main.CLIConfig(
        server="http://localhost:8888/",
        token=None,
        actor_id="cli-agent",
        actor_type="agent",
        timeout=30,
        json_output_limit_bytes=None,
    )
    monkeypatch.setattr(
        cli_main,
        "_running_jupyter_servers",
        lambda: [{"url": "http://0.0.0.0:8888/", "token": "local-token"}],
    )

    assert cli_main._resolved_token(config) == "local-token"


def test_explicit_setup_serve_token_is_passed_to_identity_provider(
    runner,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setattr(cli_main.importlib.util, "find_spec", lambda name: object())
    captured: dict[str, object] = {}

    def fake_run(cmd, cwd, check):  # noqa: ANN001
        captured["cmd"] = cmd
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_main.subprocess, "run", fake_run)

    result = runner.invoke(
        cli,
        ["--token", "chosen-token", "setup", "serve", "--root", str(tmp_path)],
    )

    assert result.exit_code == 0
    assert "--IdentityProvider.token=chosen-token" in captured["cmd"]


def test_setup_serve_no_browser_suppresses_browser_launch(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main.importlib.util, "find_spec", lambda name: object())
    captured: dict[str, object] = {}

    def fake_run(cmd, cwd, check):  # noqa: ANN001
        captured["cmd"] = cmd
        captured["cwd"] = cwd
        captured["check"] = check
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cli_main.subprocess, "run", fake_run)

    result = runner.invoke(cli, ["setup", "serve", "--root", str(tmp_path), "--no-browser"])

    assert result.exit_code == 0
    assert "--no-browser" in captured["cmd"]


def test_setup_serve_fails_cleanly_without_jupyterlab(runner, monkeypatch, tmp_path):
    monkeypatch.setattr(cli_main.importlib.util, "find_spec", lambda name: None)

    result = runner.invoke(cli, ["setup", "serve", "--root", str(tmp_path)])

    assert result.exit_code != 0
    assert "jupyterlab is not installed" in result.output


def test_setup_serve_fails_cleanly_without_collaboration_stack(
    runner,
    monkeypatch,
    tmp_path,
):
    def find_spec(name: str):
        if name == "jupyter_collaboration":
            return None
        return object()

    monkeypatch.setattr(cli_main.importlib.util, "find_spec", find_spec)

    result = runner.invoke(cli, ["setup", "serve", "--root", str(tmp_path)])

    assert result.exit_code != 0
    assert "jupyter-collaboration is not installed" in result.output


def test_setup_doctor_with_path_reports_runtime_and_kernel_details(runner, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)

    class FakeControl:
        def list_jobs(self) -> dict:
            return {"jobs": []}

        def get_notebook_document(self, notebook_id: str, *, content: bool = True) -> dict:
            assert notebook_id == "demo.ipynb"
            assert content is True
            return {
                "path": notebook_id,
                "content": {
                    "metadata": {
                        "kernelspec": {"display_name": "Analytics", "name": "analytics-kernel"}
                    }
                },
            }

        def get_runtime_status(self, notebook_id: str) -> dict:
            assert notebook_id == "demo.ipynb"
            return {"state": "live-detached", "kernel_name": "python3"}

        def get_kernelspec(self, kernel_name: str) -> dict:
            assert kernel_name == "analytics-kernel"
            return {"name": kernel_name, "spec": {"argv": ["/envs/analytics/bin/python", "-m"]}}

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["setup", "doctor", "--path", "demo.ipynb"])

    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["path"] == "demo.ipynb"
    assert payload["notebook_kernelspec"] == "analytics-kernel"
    assert payload["runtime_state"] == "live-detached"
    assert payload["runtime_kernel_name"] == "python3"
    assert payload["kernelspec_launcher"] == "/envs/analytics/bin/python"
    assert payload["warnings"]


def test_job_await_timeout_surfaces_recovery_hint(runner, fake_notebooks, monkeypatch):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("print(1)", id="code-1")
    job = FakeTimeoutJob(nb, ("code-1",))
    job.status = JobStatus.RUNNING

    class FakeControl:
        def get_job(self, job_id: str) -> FakeJob:
            assert job_id == "job-1"
            return job

    monkeypatch.setattr(cli_main, "_sdk_control", lambda ctx: FakeControl())

    result = runner.invoke(cli, ["job", "await", "job-1", "--timeout", "0.01"])

    assert result.exit_code != 0
    assert "last status: running" in result.output
    assert "hypernote job get job-1" in result.output
    assert "hypernote cat demo.ipynb --no-outputs" in result.output


BETA = "if beta:\n    pass"


@pytest.mark.parametrize(
    ("command", "recorded"),
    [
        ("cat", [{"cell-a": "alpha", "cell-b": "if beta: pass"}]),
        ("cat --cell cell-b --full", [{"cell-b": BETA}]),
        ("cat --cell cell-b --full --human", [{"cell-b": BETA}]),
        ("cat --output cell-b", []),
        ("cat --mime cell-b", []),
        ("status", [{"cell-a": "alpha", "cell-b": "if beta: pass"}]),
        ("status --query beta", [{"cell-b": "if beta: pass"}]),
        ("status --query beta --full --human", [{"cell-b": BETA}]),
        ("status --query beta --full-output", [{"cell-a": "alpha", "cell-b": BETA}]),
        ("status --query beta --full-output --human", [{"cell-b": "if beta: pass"}]),
        ("status --brief", []),
        ("diff --snapshot snap-123 --full", [{"cell-a": "alpha", "cell-b": BETA}]),
        ("diff --snapshot snap-123 --human", []),
        ("exec cell-b", []),
    ],
)
def test_only_cells_whose_text_a_command_prints_count_as_read(
    runner, fake_notebooks, monkeypatch, command, recorded
):
    monkeypatch.setattr(cli_main, "_stdout_is_tty", lambda: False)
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("alpha", id="cell-a")
    nb.cells.insert_code(BETA, id="cell-b")
    name, *options = command.split()

    result = runner.invoke(cli, [name, "demo.ipynb", *options])

    assert result.exit_code == 0, result.output
    assert nb.recorded_reads == recorded


@pytest.mark.parametrize("command", ["cat", "status"])
def test_full_human_output_keeps_the_lines_of_a_cell(runner, fake_notebooks, command):
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code(BETA, id="cell-b")

    full = runner.invoke(cli, [command, "demo.ipynb", "--full", "--human"])
    preview = runner.invoke(cli, [command, "demo.ipynb", "--human"])

    assert f"  {BETA}\n" in full.output
    assert "if beta: pass" not in full.output
    assert "  if beta: pass\n" in preview.output


@pytest.mark.parametrize(
    "edit",
    [
        ["replace", "demo.ipynb", "a", "-s", "new"],
        ["move", "demo.ipynb", "a", "--after", "b"],
        ["clear-outputs", "demo.ipynb", "a"],
        ["delete", "demo.ipynb", "a"],
    ],
    ids=lambda edit: edit[0],
)
def test_an_edit_forwards_the_text_it_expects(runner, fake_notebooks, edit):
    nb = fake_notebooks.setdefault("demo.ipynb", FakeNotebook("demo.ipynb"))
    nb.cells.insert_code("1", id="a")
    nb.cells.insert_code("2", id="b")

    for options in (["--expected-source-hash", "abc"], []):
        if "a" in nb._cells:
            result = runner.invoke(cli, ["edit", *edit, *options])
            assert result.exit_code == 0, result.output

    assert nb.expected_source_hashes == (["abc"] if edit[0] == "delete" else ["abc", None])
