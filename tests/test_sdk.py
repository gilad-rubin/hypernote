"""Tests for the synchronous Hypernote SDK."""

from __future__ import annotations

import base64
import hashlib
import json
import urllib.parse
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

import hypernote
from hypernote import (
    CellNotFoundError,
    CellType,
    ChangeKind,
    HypernoteError,
    InputNotExpectedError,
    JobStatus,
    RuntimeStatus,
    StaleCellError,
)
from hypernote.cli import main as cli_main
from hypernote.observation import (
    MAX_READS_PER_REQUEST,
    MAX_SUMMARY_OUTPUT_CHARS,
    hash_text,
    summarize_output,
)


def _make_transport():
    state = {
        "notebooks": {},
        "jobs": {},
        "reads": [],
        "if_match": [],
        "job_counter": 0,
        "runtime": {
            "state": "stopped",
            "room_id": None,
            "session_id": None,
            "kernel_id": None,
            "kernel_name": None,
            "attached_clients": [],
            "active_jobs": [],
            "last_activity": None,
            "recoverable": False,
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        if method != "GET" and "/cells/" in path:
            state["if_match"].append(request.headers.get("If-Match"))

        if path.startswith("/hypernote/api/notebooks/") and path.endswith("/document"):
            notebook_path = urllib.parse.unquote(
                path.removeprefix("/hypernote/api/notebooks/").removesuffix("/document")
            )
            if method == "GET":
                if notebook_path not in state["notebooks"]:
                    return httpx.Response(404, request=request)
                content = request.url.params.get("content", "1")
                notebook = state["notebooks"][notebook_path]
                body = {"path": notebook_path, "type": "notebook"}
                if content != "0":
                    body["content"] = notebook
                return httpx.Response(200, request=request, json=body)
            if method == "PUT":
                payload = json.loads(request.content.decode())
                state["notebooks"][notebook_path] = payload["content"]
                return httpx.Response(
                    200,
                    request=request,
                    json={"path": notebook_path, "type": "notebook", "content": payload["content"]},
                )

        if (
            path.startswith("/hypernote/api/notebooks/")
            and path.endswith("/cells")
            and method == "GET"
        ):
            notebook_path = urllib.parse.unquote(
                path.removeprefix("/hypernote/api/notebooks/").removesuffix("/cells")
            )
            notebook = state["notebooks"][notebook_path]
            max_chars = int(request.url.params.get("max_chars", "400"))
            if not 1 <= max_chars <= MAX_SUMMARY_OUTPUT_CHARS:
                return httpx.Response(400, request=request)
            cells = []
            for index, cell in enumerate(notebook["cells"]):
                source = cell.get("source", "")
                if isinstance(source, list):
                    source = "".join(source)
                outputs = cell.get("outputs", [])
                cells.append(
                    {
                        "id": cell["id"],
                        "type": cell.get("cell_type", "code"),
                        "source": source,
                        "index": index,
                        "execution_count": cell.get("execution_count"),
                        "outputs": [
                            summarize_output(output, max_chars=max_chars) for output in outputs
                        ],
                        "metadata": cell.get("metadata", {}),
                        "source_hash": hashlib.sha256(str(source).encode()).hexdigest(),
                        "outputs_hash": hashlib.sha256(
                            json.dumps(outputs, sort_keys=True, default=str).encode()
                        ).hexdigest(),
                    }
                )
            return httpx.Response(200, request=request, json={"cells": cells})

        if (
            path.startswith("/hypernote/api/notebooks/")
            and path.endswith("/cells")
            and method == "POST"
        ):
            notebook_path = urllib.parse.unquote(
                path.removeprefix("/hypernote/api/notebooks/").removesuffix("/cells")
            )
            payload = json.loads(request.content.decode())
            notebook = state["notebooks"][notebook_path]
            cells = notebook["cells"]
            index = len(cells)
            if payload.get("before"):
                index = next(i for i, cell in enumerate(cells) if cell["id"] == payload["before"])
            elif payload.get("after"):
                index = (
                    next(i for i, cell in enumerate(cells) if cell["id"] == payload["after"]) + 1
                )
            cells.insert(
                index,
                {
                    "id": payload["id"],
                    "cell_type": payload["cell_type"],
                    "execution_count": None,
                    "metadata": {},
                    "outputs": [],
                    "source": payload["source"],
                },
            )
            return httpx.Response(201, request=request, json={"cell": cells[index]})

        if "/cells/" in path:
            notebook_path = urllib.parse.unquote(path.split("/notebooks/")[1].split("/cells/")[0])
            cell_part = path.split("/cells/")[1]
            cell_id = urllib.parse.unquote(cell_part.split("/")[0])
            notebook = state["notebooks"][notebook_path]
            cells = notebook["cells"]
            cell = next((cell for cell in cells if cell["id"] == cell_id), None)
            if cell is None:
                return httpx.Response(404, request=request)
            if method == "GET" and "/" not in cell_part:
                return httpx.Response(200, request=request, json={"cell": cell})
            if method == "PATCH":
                payload = json.loads(request.content.decode())
                cell["source"] = payload["source"]
                return httpx.Response(200, request=request, json={"cell": cell})
            if method == "DELETE":
                cells[:] = [existing for existing in cells if existing["id"] != cell_id]
                return httpx.Response(200, request=request, json={"deleted": True})
            if method == "POST" and cell_part.endswith("/move"):
                payload = json.loads(request.content.decode())
                moving = cell
                cells[:] = [existing for existing in cells if existing["id"] != cell_id]
                index = len(cells)
                if payload.get("before"):
                    index = next(
                        i for i, existing in enumerate(cells) if existing["id"] == payload["before"]
                    )
                elif payload.get("after"):
                    index = (
                        next(
                            i
                            for i, existing in enumerate(cells)
                            if existing["id"] == payload["after"]
                        )
                        + 1
                    )
                cells.insert(index, moving)
                return httpx.Response(200, request=request, json={"cell": moving})
            if method == "POST" and cell_part.endswith("/clear-outputs"):
                cell["outputs"] = []
                cell["execution_count"] = None
                return httpx.Response(200, request=request, json={"cell": cell})

        if path.endswith("/reads") and method == "POST":
            state["reads"].append(json.loads(request.content.decode())["cells"])
            return httpx.Response(200, request=request, json={"recorded": 1})

        if path.endswith("/runtime") and method == "GET":
            return httpx.Response(200, request=request, json=state["runtime"])

        if path.endswith("/runtime/open") and method == "POST":
            payload = json.loads(request.content.decode())
            state["runtime"] = {
                "state": "live-attached",
                "room_id": "room-1",
                "session_id": "session-1",
                "kernel_id": "kernel-1",
                "kernel_name": payload.get("kernel_name", "python3"),
                "attached_clients": [payload.get("client_id", "python-sdk")],
                "active_jobs": [],
                "last_activity": 1.0,
                "recoverable": False,
            }
            return httpx.Response(200, request=request, json=state["runtime"])

        if path.endswith("/runtime/stop") and method == "POST":
            # Mirror the server: no runtime room for the notebook -> 404.
            if state["runtime"]["state"] == "stopped":
                return httpx.Response(
                    404,
                    request=request,
                    json={"message": "No runtime for notebook"},
                )
            state["runtime"]["state"] = "stopped"
            state["runtime"]["kernel_id"] = None
            state["runtime"]["session_id"] = None
            return httpx.Response(
                200,
                request=request,
                json={"room_id": "room-1", "state": "stopped"},
            )

        if path.endswith("/interrupt") and method == "POST":
            return httpx.Response(200, request=request, json={"interrupted": True})

        if path.endswith("/execute") and method == "POST":
            payload = json.loads(request.content.decode())
            notebook_path = urllib.parse.unquote(path.split("/notebooks/")[1].split("/execute")[0])
            state["job_counter"] += 1
            job_id = f"job-{state['job_counter']}"
            state["jobs"][job_id] = {
                "job_id": job_id,
                "status": "succeeded",
                "target_cells": json.dumps(payload["cell_ids"]),
            }
            notebook = state["notebooks"][notebook_path]
            for cell in notebook["cells"]:
                if cell["id"] in payload["cell_ids"]:
                    cell["execution_count"] = 1
                    cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "42\n"}]
            return httpx.Response(
                202,
                request=request,
                json={"job_id": job_id, "status": "succeeded", "request_uids": ["req-1"]},
            )

        if "/jobs/" in path and path.endswith("/stdin") and method == "POST":
            return httpx.Response(200, request=request, json={"sent": True})

        if path.startswith("/hypernote/api/jobs/") and method == "GET":
            job_id = path.rsplit("/", 1)[-1]
            return httpx.Response(200, request=request, json=state["jobs"][job_id])

        raise AssertionError(f"Unhandled request: {method} {path}")

    return state, httpx.MockTransport(handler)


def test_connect_create_and_cell_editing():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)

    cell = nb.cells.insert_code("print(42)", id="hello-cell")
    assert cell.id == "hello-cell"
    assert cell.type == CellType.CODE

    markdown = nb.cells.insert_markdown("# Title", id="title", before="hello-cell")
    assert markdown.id == "title"
    assert [cell.id for cell in nb.cells] == ["title", "hello-cell"]

    cell.replace("print(43)")
    assert nb.cells["hello-cell"].source == "print(43)"

    nb.cells["title"].move(after="hello-cell")
    assert [cell.id for cell in nb.cells] == ["hello-cell", "title"]

    nb.cells["title"].delete()
    assert len(nb.cells) == 1
    assert "title" not in nb.cells


def test_cell_run_runtime_and_restart():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    nb.cells.insert_code("print(42)", id="hello-cell")

    runtime = nb.runtime.ensure()
    assert runtime.status == RuntimeStatus.LIVE_ATTACHED
    assert runtime.kernel_name == "python3"

    job = nb.cells["hello-cell"].run()
    assert job.status == JobStatus.SUCCEEDED
    assert job.wait().status == JobStatus.SUCCEEDED
    assert nb.cells["hello-cell"].execution_count == 1

    restarted = nb.restart()
    assert restarted.status == RuntimeStatus.LIVE_ATTACHED


def test_restart_with_no_live_runtime_brings_up_kernel():
    # Regression: on a notebook whose kernel was never opened, the server
    # returns 404 for POST .../runtime/stop. restart() must treat that as a
    # no-op stop and still ensure a fresh runtime instead of erroring with
    # "Resource not found".
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    nb.cells.insert_code("print(42)", id="hello-cell")

    assert nb.runtime.status == RuntimeStatus.STOPPED

    restarted = nb.restart()
    assert restarted.status == RuntimeStatus.LIVE_ATTACHED


def test_stop_is_idempotent_when_no_runtime():
    # Stopping a runtime that was never opened is a no-op, not an error.
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)

    stopped = nb.runtime.stop()
    assert stopped.status == RuntimeStatus.STOPPED


def test_job_wait_timeout_surfaces_recovery_hint():
    state, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    nb.cells.insert_code("print(42)", id="hello-cell")
    state["jobs"]["job-timeout"] = {
        "job_id": "job-timeout",
        "status": "running",
        "target_cells": json.dumps(["hello-cell"]),
    }

    job = hypernote.Job(
        notebook=nb,
        id="job-timeout",
        status=JobStatus.RUNNING,
        cell_ids=("hello-cell",),
        notebook_path=nb.path,
    )

    with pytest.raises(hypernote.ExecutionTimeoutError, match="job-timeout") as excinfo:
        job.wait(timeout=0)

    message = str(excinfo.value)
    assert "last status: running" in message
    assert "hypernote job get job-timeout" in message
    assert "hypernote cat tmp/sdk.ipynb --no-outputs" in message


def test_status_and_diff():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    nb.cells.insert_code("print(42)", id="hello-cell")
    snap = nb.snapshot()

    status = nb.status()
    assert status.runtime == RuntimeStatus.STOPPED
    assert len(status.cells) == 1
    assert status.cells[0].source == "print(42)"

    nb.cells["hello-cell"].replace("print(43)")
    diff = nb.diff(snapshot=snap)
    assert len(diff.cells) == 1
    assert diff.cells[0].changed is True
    assert diff.cells[0].change_kinds


def test_summary_reads_use_cells_endpoint_and_preserve_exact_output_hashes():
    requests: list[httpx.Request] = []
    state = {"outputs_hash": "hash-before"}
    summary_text = ("first line\nsecond line\n" * 9).rstrip()
    raw_cell = {
        "id": "cell-a",
        "cell_type": "code",
        "source": "display(value)",
        "execution_count": 1,
        "metadata": {"hypernote": {"position_key": "000000000"}},
        "outputs": [
            {
                "output_type": "display_data",
                "data": {"text/plain": "same preview", "text/html": "raw payload"},
                "metadata": {},
            }
        ],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/document"):
            return httpx.Response(
                200,
                request=request,
                json={
                    "path": "tmp/summary.ipynb",
                    "type": "notebook",
                    "content": {"cells": [raw_cell]},
                },
            )
        if request.url.path.endswith("/cells"):
            return httpx.Response(
                200,
                request=request,
                json={
                    "cells": [
                        {
                            "id": "cell-a",
                            "type": "code",
                            "source": "display(value)",
                            "execution_count": 1,
                            "metadata": {"hypernote": {"position_key": "000000000"}},
                            "outputs": [
                                {
                                    "output_type": "display_data",
                                    "text": summary_text,
                                    "summarized": True,
                                    "data_keys": ["text/html", "text/plain"],
                                    "data_sizes": {"text/html": 11, "text/plain": 12},
                                },
                                summarize_output(
                                    {
                                        "output_type": "stream",
                                        "name": "stdout",
                                        "text": "first\nsecond\n",
                                    },
                                    max_chars=400,
                                    preserve_lines=True,
                                ),
                            ],
                            "source_hash": "source-hash",
                            "outputs_hash": state["outputs_hash"],
                        }
                    ]
                },
            )
        if request.url.path.endswith("/runtime"):
            return httpx.Response(200, request=request, json={"state": "stopped"})
        if request.url.path.endswith("/reads"):
            return httpx.Response(200, request=request, json={"recorded": 1})
        raise AssertionError(f"Unhandled request: {request.method} {request.url}")

    nb = hypernote.connect(
        "tmp/summary.ipynb",
        server="http://test",
        transport=httpx.MockTransport(handler),
    )
    requests.clear()

    snapshot = nb.snapshot()
    status = nb.status()

    assert status.cells[0].outputs[0]["data_sizes"]["text/html"] == 11
    assert status.cells[0].outputs[0]["text"] == summary_text
    assert status.cells[0].output_payload()["outputs"][0]["text"] == summary_text
    assert status.cells[0].output_payload()["outputs"][1]["text"] == "first\nsecond\n"
    assert any(
        request.url.path.endswith("/cells") and request.url.params.get("view") == "summary"
        for request in requests
    )
    assert not any(request.url.path.endswith("/document") for request in requests)

    state["outputs_hash"] = "hash-after"
    diff = nb.diff(snapshot=snapshot)

    assert diff.cells[0].change_kinds == (ChangeKind.OUTPUT_CHANGED,)


def test_status_compact_dict_and_cell_helpers():
    _, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-compact-helpers.ipynb",
        create=True,
        server="http://test",
        transport=transport,
    )
    cell = nb.cells.insert_code("print('hello world')", id="hello-cell")

    job = cell.run()
    assert job.wait().status == JobStatus.SUCCEEDED

    status = nb.status(full=True)
    compact = status.compact_dict(include_outputs=True, max_output_chars=20)

    assert compact["cells_total"] == 1
    assert compact["summary"]["cell_count"] == 1
    assert compact["runtime_state"] == status.runtime.value
    assert len(compact["cells"]) == 1

    cell_payload = compact["cells"][0]
    assert cell_payload["id"] == "hello-cell"
    assert cell_payload["output_count"] == 1
    assert cell_payload["outputs"][0]["output_type"] == "stream"

    output_payload = status.cell("hello-cell").output_payload(max_chars=5, tail=True)
    assert output_payload["cell_id"] == "hello-cell"
    assert output_payload["output_count"] == 1
    assert output_payload["tail_output"]


LONG_OUTPUT = "o" * (MAX_SUMMARY_OUTPUT_CHARS + 500)
LONG_SOURCE = "value = '" + "s" * 300 + "'"


def _notebook_with_long_cell():
    state, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-long.ipynb", create=True, server="http://test", transport=transport
    )
    empty = nb.snapshot()
    nb.cells.insert_code(LONG_SOURCE, id="long")
    state["notebooks"]["tmp/sdk-long.ipynb"]["cells"][0]["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": LONG_OUTPUT}
    ]
    return nb, empty


@pytest.mark.parametrize(
    ("limit", "expected_chars"),
    [
        (50, 50),
        (400, 400),
        (1_500, 1_500),
        (MAX_SUMMARY_OUTPUT_CHARS, MAX_SUMMARY_OUTPUT_CHARS),
        (MAX_SUMMARY_OUTPUT_CHARS + 1, MAX_SUMMARY_OUTPUT_CHARS + 1),
        (0, len(LONG_OUTPUT)),
    ],
)
@pytest.mark.parametrize(
    ("args", "read_text"),
    [
        (["status"], lambda payload: payload["cells"][0]["output_preview"]),
        (["cat"], lambda payload: payload["cells"][0]["outputs"][0]["text"]),
        (["cat", "--cell", "long"], lambda payload: payload["cells"][0]["outputs"][0]["text"]),
        (["cat", "--output", "long"], lambda payload: payload["outputs"][0]["text"]),
        (["cat", "--tail-output", "long"], lambda payload: payload["tail_output"]),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, list) else None,
)
def test_cli_max_output_sets_how_much_output_is_read(
    monkeypatch, args, read_text, limit, expected_chars
):
    nb, _ = _notebook_with_long_cell()
    monkeypatch.setattr(cli_main, "connect", lambda *_args, **_kwargs: nb)

    result = CliRunner().invoke(
        cli_main.cli, [args[0], nb.path, *args[1:], "--max-output", str(limit), "--json"]
    )

    assert result.exit_code == 0, result.output
    assert len(read_text(json.loads(result.output))) == expected_chars


def test_cli_read_defaults_and_full_output_are_independent_of_max_output(monkeypatch):
    nb, _ = _notebook_with_long_cell()
    monkeypatch.setattr(cli_main, "connect", lambda *_args, **_kwargs: nb)

    def read(*args):
        result = CliRunner().invoke(cli_main.cli, ["cat", nb.path, "--json", *args])
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["cells"][0]

    default = read()
    assert len(default["outputs"][0]["text"]) == 400
    assert default["output_total_chars"] == len(LONG_OUTPUT)
    assert "source" not in default
    assert read("--full-output", "--max-output", "50")["outputs"][0]["text"] == LONG_OUTPUT


def test_cat_full_returns_the_complete_source(monkeypatch):
    nb, _ = _notebook_with_long_cell()
    monkeypatch.setattr(cli_main, "connect", lambda *_args, **_kwargs: nb)

    result = CliRunner().invoke(cli_main.cli, ["cat", nb.path, "--full", "--json"])

    cell = json.loads(result.output)["cells"][0]
    assert cell["source"] == LONG_SOURCE
    assert len(cell["outputs"][0]["text"]) == 400


def test_sdk_status_and_diff_read_as_much_as_asked():
    nb, empty = _notebook_with_long_cell()

    for read in (nb.status, lambda **sizes: nb.diff(snapshot=empty, **sizes)):
        sized = read(max_output_chars=1_500, full_source=True).cells[0]
        assert len(sized.output_payload(max_chars=1_500)["outputs"][0]["text"]) == 1_500
        assert sized.source == LONG_SOURCE

        default = read().cells[0]
        assert len(default.outputs[0]["text"]) == 400
        assert len(default.source) == 120


def test_stream_output_lists_are_normalized_for_previews():
    state, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-list-stream.ipynb",
        create=True,
        server="http://test",
        transport=transport,
    )
    cell = nb.cells.insert_code("print('hello')", id="list-stream-cell")
    stored_cell = state["notebooks"]["tmp/sdk-list-stream.ipynb"]["cells"][0]
    stored_cell["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": ["hello", " world\n"]}
    ]

    status = nb.status(full=True)
    preview = status.cell(cell.id).output_preview(full_output=True)
    payload = status.cell(cell.id).output_payload(full_output=True)

    assert preview["text"] == "hello world"
    assert payload["outputs"][0]["text"] == "hello world\n"


def test_output_previews_strip_ansi_escape_sequences():
    state, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-ansi-output.ipynb",
        create=True,
        server="http://test",
        transport=transport,
    )
    cell = nb.cells.insert_code("1 / 0", id="ansi-error-cell")
    stored_cell = state["notebooks"]["tmp/sdk-ansi-output.ipynb"]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "error",
            "ename": "ZeroDivisionError",
            "evalue": "division by zero",
            "traceback": ["\x1b[31mZeroDivisionError\x1b[0m: division by zero"],
        }
    ]

    status = nb.status(full=True)
    preview = status.cell(cell.id).output_preview(full_output=True)

    assert preview["text"] == "ZeroDivisionError: division by zero"


def test_diff_reports_added_source_edit_and_execution_changes():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)

    baseline = nb.snapshot()
    inserted = nb.cells.insert_code("value = 1\nprint(value)", id="delta-cell")
    added = nb.diff(snapshot=baseline, full=True)
    assert len(added.cells) == 1
    assert added.cells[0].id == "delta-cell"
    assert added.cells[0].change_kinds == (ChangeKind.ADDED,)

    edit_baseline = nb.snapshot()
    inserted.replace("value = 2\nprint(value)")
    edited = nb.diff(snapshot=edit_baseline, full=True)
    assert len(edited.cells) == 1
    assert edited.cells[0].id == "delta-cell"
    assert edited.cells[0].change_kinds == (ChangeKind.SOURCE_EDITED,)

    run_baseline = nb.snapshot()
    job = inserted.run()
    assert job.wait().status == JobStatus.SUCCEEDED
    executed = nb.diff(snapshot=run_baseline, full=True)
    assert len(executed.cells) == 1
    assert executed.cells[0].id == "delta-cell"
    assert set(executed.cells[0].change_kinds) == {
        ChangeKind.OUTPUT_CHANGED,
        ChangeKind.EXECUTION_COUNT,
    }


def test_diff_reports_deleted_cells():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    doomed = nb.cells.insert_code("print('bye')", id="doomed-cell")
    baseline = nb.snapshot()

    doomed.delete()

    diff = nb.diff(snapshot=baseline, full=True)
    assert len(diff.cells) == 1
    assert diff.cells[0].id == "doomed-cell"
    assert diff.cells[0].change_kinds == (ChangeKind.DELETED,)


def test_job_send_stdin_maps_bad_request_to_input_not_expected():
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/document"):
            return httpx.Response(
                200,
                request=request,
                json={"path": "tmp/sdk.ipynb", "type": "notebook", "content": {"cells": []}},
            )
        if path.endswith("/execute"):
            return httpx.Response(
                202,
                request=request,
                json={"job_id": "job-1", "status": "awaiting_input", "request_uids": ["req-1"]},
            )
        if path.endswith("/stdin"):
            return httpx.Response(400, request=request, text="stdin not expected")
        if path.endswith("/jobs/job-1"):
            return httpx.Response(
                200,
                request=request,
                json={"job_id": "job-1", "status": "awaiting_input", "target_cells": '["cell-a"]'},
            )
        raise AssertionError(f"Unhandled request: {request.method} {path}")

    transport = httpx.MockTransport(handler)
    nb = hypernote.connect("tmp/sdk.ipynb", create=False, server="http://test", transport=transport)
    job = hypernote.Job(
        notebook=nb,
        id="job-1",
        status=JobStatus.AWAITING_INPUT,
        cell_ids=("cell-a",),
        notebook_path=nb.path,
    )

    try:
        job.send_stdin("hello")
    except InputNotExpectedError as exc:
        assert "stdin not expected" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("Expected InputNotExpectedError")


def test_invalid_snapshot_token_raises_hypernote_error():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)

    try:
        nb.diff(snapshot=hypernote.Snapshot(token="not-base64", timestamp=0.0, cell_count=0))
    except HypernoteError as exc:
        assert "Invalid snapshot token" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("Expected HypernoteError")


def test_missing_cell_raises_key_error():
    _, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    try:
        nb.cells["missing"]
    except CellNotFoundError:
        pass
    else:  # pragma: no cover
        raise AssertionError("Expected CellNotFoundError")


PNG_SOURCE_BYTES = b"\x89PNG\r\n\x1a\nfake-image-bytes"
PNG_BASE64 = base64.b64encode(PNG_SOURCE_BYTES).decode()
JPEG_SOURCE_BYTES = b"\xff\xd8\xff\xe0fake-jpeg-bytes"
JPEG_BASE64 = base64.b64encode(JPEG_SOURCE_BYTES).decode()
SVG_TEXT = '<svg xmlns="http://www.w3.org/2000/svg"><rect width="4" height="4"/></svg>'


def _connect_with_rich_outputs(path: str):
    state, transport = _make_transport()
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("plot()", id="plot-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "display_data",
            "data": {
                "image/png": PNG_BASE64,
                "text/html": ["<div>", "figure</div>"],
                "text/plain": "<Figure size 640x480>",
            },
            "metadata": {"image/png": {"width": 640}},
        },
        {"output_type": "stream", "name": "stdout", "text": ["saved", " figure\n"]},
    ]
    stored_cell["execution_count"] = 1
    return nb, cell


def test_output_mime_bundles_return_raw_data_intact():
    nb, cell = _connect_with_rich_outputs("tmp/sdk-mime-intact.ipynb")

    status = nb.status(full=True)
    bundles = status.cell(cell.id).output_mime_bundles()

    assert bundles[0] == {
        "output_type": "display_data",
        "data": {
            "image/png": PNG_BASE64,
            "text/html": "<div>figure</div>",
            "text/plain": "<Figure size 640x480>",
        },
        "metadata": {"image/png": {"width": 640}},
    }
    assert bundles[1]["output_type"] == "stream"
    assert bundles[1]["data"]["text/plain"] == "saved figure\n"
    assert bundles[1]["metadata"]["stream_name"] == "stdout"


def test_output_mime_bundles_truncate_large_payloads_when_limited():
    nb, cell = _connect_with_rich_outputs("tmp/sdk-mime-truncate.ipynb")

    status = nb.status(full=True)
    bundles = status.cell(cell.id).output_mime_bundles(max_content_chars=10)

    assert bundles[0]["data"]["image/png"] == PNG_BASE64[:10]
    assert bundles[0]["data_truncated"]["image/png"] == len(PNG_BASE64)
    assert "intact payloads" in bundles[0]["hint"]


def test_output_mime_bundles_reject_summarized_outputs():
    nb, cell = _connect_with_rich_outputs("tmp/sdk-mime-summarized.ipynb")

    status = nb.status()

    with pytest.raises(HypernoteError, match="full=True"):
        status.cell(cell.id).output_mime_bundles()


def test_error_output_mime_bundle_carries_traceback_and_metadata():
    state, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-mime-error.ipynb",
        create=True,
        server="http://test",
        transport=transport,
    )
    cell = nb.cells.insert_code("1 / 0", id="boom-cell")
    stored_cell = state["notebooks"]["tmp/sdk-mime-error.ipynb"]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "error",
            "ename": "ZeroDivisionError",
            "evalue": "division by zero",
            "traceback": ["Traceback", "ZeroDivisionError: division by zero"],
        }
    ]

    bundles = nb.status(full=True).cell(cell.id).output_mime_bundles()

    assert bundles[0]["data"]["text/plain"] == ("Traceback\nZeroDivisionError: division by zero")
    assert bundles[0]["metadata"]["ename"] == "ZeroDivisionError"
    assert bundles[0]["metadata"]["evalue"] == "division by zero"


def test_save_image_outputs_decodes_and_writes_files(tmp_path):
    state, transport = _make_transport()
    path = "tmp/sdk-save-images.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("plot()", id="plot-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "display_data",
            "data": {
                # nbformat may store base64 as list parts with trailing newlines
                "image/png": [PNG_BASE64[:12] + "\n", PNG_BASE64[12:] + "\n"],
                "image/svg+xml": SVG_TEXT,
                "text/plain": "<Figure size 640x480>",
            },
            "metadata": {},
        },
        {
            "output_type": "execute_result",
            "data": {"image/jpeg": JPEG_BASE64},
            "metadata": {},
            "execution_count": 1,
        },
        {"output_type": "stream", "name": "stdout", "text": "no image here\n"},
    ]

    status = nb.status(full=True)
    saved = status.cell(cell.id).save_image_outputs(tmp_path / "images")

    assert saved == [
        str(tmp_path / "images" / "plot-cell-out0.png"),
        str(tmp_path / "images" / "plot-cell-out0.svg"),
        str(tmp_path / "images" / "plot-cell-out1.jpg"),
    ]
    assert (tmp_path / "images" / "plot-cell-out0.png").read_bytes() == PNG_SOURCE_BYTES
    assert (tmp_path / "images" / "plot-cell-out0.svg").read_text() == SVG_TEXT
    assert (tmp_path / "images" / "plot-cell-out1.jpg").read_bytes() == JPEG_SOURCE_BYTES


def test_notebook_status_save_image_outputs_covers_all_cells(tmp_path):
    nb, _ = _connect_with_rich_outputs("tmp/sdk-save-all.ipynb")

    status = nb.status(full=True)
    saved = status.save_image_outputs(tmp_path / "all-images")

    assert saved == [str(tmp_path / "all-images" / "plot-cell-out0.png")]
    assert (tmp_path / "all-images" / "plot-cell-out0.png").read_bytes() == PNG_SOURCE_BYTES


def test_save_image_outputs_returns_empty_for_text_only_cells(tmp_path):
    _, transport = _make_transport()
    nb = hypernote.connect(
        "tmp/sdk-save-empty.ipynb",
        create=True,
        server="http://test",
        transport=transport,
    )
    cell = nb.cells.insert_code("print('hello')", id="text-cell")

    job = cell.run()
    assert job.wait().status == JobStatus.SUCCEEDED

    saved = nb.status(full=True).cell(cell.id).save_image_outputs(tmp_path / "none")
    assert saved == []


def test_save_image_outputs_wraps_malformed_base64_in_hypernote_error(tmp_path):
    state, transport = _make_transport()
    path = "tmp/sdk-save-bad-b64.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("plot()", id="bad-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "display_data",
            "data": {"image/png": "not%valid%base64"},
            "metadata": {},
        }
    ]

    status = nb.status(full=True)
    with pytest.raises(HypernoteError, match="Could not decode image/png"):
        status.cell(cell.id).save_image_outputs(tmp_path / "bad")


def test_save_image_outputs_writes_svg_as_utf8(tmp_path):
    state, transport = _make_transport()
    path = "tmp/sdk-save-svg-utf8.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("plot()", id="svg-cell")
    svg = '<svg xmlns="http://www.w3.org/2000/svg"><text>café — 数据</text></svg>'
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {"output_type": "display_data", "data": {"image/svg+xml": svg}, "metadata": {}}
    ]

    saved = nb.status(full=True).cell(cell.id).save_image_outputs(tmp_path / "svg")

    assert saved == [str(tmp_path / "svg" / "svg-cell-out0.svg")]
    # Round-trips via UTF-8 regardless of the platform's locale encoding.
    assert (tmp_path / "svg" / "svg-cell-out0.svg").read_text(encoding="utf-8") == svg


def test_output_mime_bundles_reject_summarized_stream_outputs():
    state, transport = _make_transport()
    path = "tmp/sdk-mime-summarized-stream.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("print('x' * 500)", id="stream-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": "x" * 500}]

    # Default (summarized) status truncates the stream preview; exporting it as a
    # MIME bundle would hand back the clipped text as if it were intact data.
    status = nb.status()

    with pytest.raises(HypernoteError, match="full=True"):
        status.cell(cell.id).output_mime_bundles()


def test_output_mime_bundles_reject_summarized_error_outputs():
    state, transport = _make_transport()
    path = "tmp/sdk-mime-summarized-error.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("1 / 0", id="boom-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {
            "output_type": "error",
            "ename": "ZeroDivisionError",
            "evalue": "division by zero",
            "traceback": ["Traceback", "ZeroDivisionError: division by zero"],
        }
    ]

    # Summarized errors drop the raw traceback for a preview, so they must be
    # rejected just like summarized rich outputs.
    status = nb.status()

    with pytest.raises(HypernoteError, match="full=True"):
        status.cell(cell.id).output_mime_bundles()


def test_save_image_outputs_disambiguates_colliding_cell_ids(tmp_path):
    state, transport = _make_transport()
    path = "tmp/sdk-save-collide.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    # "fig/1" and "fig:1" both sanitize to "fig-1"; the stem hash keeps them apart.
    nb.cells.insert_code("plot()", id="fig/1")
    nb.cells.insert_code("plot()", id="fig:1")
    for stored_cell in state["notebooks"][path]["cells"]:
        stored_cell["outputs"] = [
            {"output_type": "display_data", "data": {"image/png": PNG_BASE64}, "metadata": {}}
        ]

    saved = nb.status(full=True).save_image_outputs(tmp_path / "imgs")

    assert len(saved) == 2
    assert len(set(saved)) == 2  # no collision -> two distinct files
    for written in saved:
        assert (tmp_path / "imgs" / Path(written).name).read_bytes() == PNG_SOURCE_BYTES


def test_save_image_outputs_skips_empty_payloads(tmp_path):
    state, transport = _make_transport()
    path = "tmp/sdk-save-empty-payload.ipynb"
    nb = hypernote.connect(path, create=True, server="http://test", transport=transport)
    cell = nb.cells.insert_code("plot()", id="blank-cell")
    stored_cell = state["notebooks"][path]["cells"][0]
    stored_cell["outputs"] = [
        {"output_type": "display_data", "data": {"image/png": "   \n  "}, "metadata": {}}
    ]

    saved = nb.status(full=True).cell(cell.id).save_image_outputs(tmp_path / "blank")

    # Whitespace-only payload writes no 0-byte file.
    assert saved == []
    assert list((tmp_path / "blank").iterdir()) == []


@pytest.mark.parametrize(
    ("options", "read_whole"),
    [
        ({}, {"short": True, "long": False}),
        ({"full_source": True}, {"short": True, "long": True}),
        ({"full": True}, {"short": True, "long": True}),
    ],
    ids=["preview", "full-source", "full"],
)
def test_status_reports_which_cells_it_returned_whole(options, read_whole):
    state, transport = _make_transport()
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    nb.cells.insert_code("x = 1", id="short")
    nb.cells.insert_code(LONG_SOURCE, id="long")

    nb.status(**options)

    (reads,) = state["reads"]
    assert {read["id"]: read["complete"] for read in reads} == read_whole
    assert reads[1]["source_hash"] == hashlib.sha256(LONG_SOURCE.encode()).hexdigest()


MULTILINE_SOURCE = "if x:\n    y = 1"


def _connect_with_cells(transport: httpx.MockTransport, **sources: str) -> hypernote.Notebook:
    nb = hypernote.connect("tmp/sdk.ipynb", create=True, server="http://test", transport=transport)
    for cell_id, source in sources.items():
        nb.cells.insert_code(source, id=cell_id)
    return hypernote.connect("tmp/sdk.ipynb", server="http://test", transport=transport)


def test_a_source_hash_is_given_only_with_the_exact_source():
    _, transport = _make_transport()
    sources = {"short": "x = 1", "multiline": MULTILINE_SOURCE, "long": LONG_SOURCE}
    nb = _connect_with_cells(transport, **sources)
    hashes = {cell_id: hash_text(source) for cell_id, source in sources.items()}

    preview = {cell["id"]: cell.get("source_hash") for cell in nb.status().compact_cells()}
    assert preview == {"short": hashes["short"], "multiline": None, "long": None}

    whole = nb.status(full_source=True)
    assert {cell.id: cell.source_hash for cell in whole.cells} == hashes
    shown = {cell["id"]: cell["source_hash"] for cell in whole.compact_cells(full_source=True)}
    assert shown == hashes
    clipped = nb.status().cell("long")
    assert clipped.source_hash is None
    assert "source_hash" not in clipped.compact_dict(full_source=True)


def test_a_cell_counts_as_read_only_when_its_exact_source_was_displayed():
    state, transport = _make_transport()
    nb = _connect_with_cells(transport, multiline=MULTILINE_SOURCE)
    status = nb.status(full_source=True)
    state["reads"].clear()

    nb._record_reads(status, {"multiline": "if x: y = 1"})
    nb._record_reads(status, {"multiline": MULTILINE_SOURCE})
    nb._record_reads(status, {})

    assert [[read["complete"] for read in reads] for reads in state["reads"]] == [[False], [True]]


def test_reads_past_the_servers_limit_are_sent_in_parts():
    state, transport = _make_transport()
    nb = _connect_with_cells(transport, first="0")
    cells = state["notebooks"]["tmp/sdk.ipynb"]["cells"]
    cells.extend({**cells[0], "id": f"cell-{number}"} for number in range(MAX_READS_PER_REQUEST))

    nb.status()

    assert [len(reads) for reads in state["reads"]] == [MAX_READS_PER_REQUEST, 1]


def test_a_write_names_the_text_its_own_handle_last_read_or_wrote():
    state, transport = _make_transport()
    nb = _connect_with_cells(transport, a="1", other="2")
    other = hypernote.connect("tmp/sdk.ipynb", server="http://test", transport=transport)
    cell = nb.cells["a"]

    cell.clear_outputs()
    assert cell.source == "1"
    other.cells["a"].replace("theirs")
    cell.clear_outputs()
    cell.move(after="other")
    cell.replace("mine")
    cell.replace("mine again")
    cell.delete(expected_source_hash="given")
    nb.cells.insert_code("3", id="a").delete()

    assert state["if_match"] == [
        None,
        None,
        f'"{hash_text("1")}"',
        f'"{hash_text("1")}"',
        f'"{hash_text("1")}"',
        f'"{hash_text("mine")}"',
        '"given"',
        f'"{hash_text("3")}"',
    ]


@pytest.mark.parametrize("options", [{}, {"full": True}], ids=["clipped", "full"])
def test_a_status_lets_a_handle_write_only_what_it_returned_whole(options):
    state, transport = _make_transport()
    nb = _connect_with_cells(transport, long=LONG_SOURCE)

    nb.status(**options)
    nb.cells["long"].clear_outputs()

    assert state["if_match"] == [f'"{hash_text(LONG_SOURCE)}"' if options else None]


@pytest.mark.parametrize(
    "body",
    [
        'conflict at the proxy: "current_source" is locked',
        '{"current_source": "1"}',
        '["current_source"]',
    ],
    ids=["text", "other-object", "list"],
)
def test_a_conflict_that_is_no_stale_cell_is_a_plain_error(body):
    _, transport = _make_transport()
    _connect_with_cells(transport, a="1")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            return httpx.Response(409, request=request, text=body)
        return transport.handle_request(request)

    nb = hypernote.connect(
        "tmp/sdk.ipynb", server="http://test", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(HypernoteError, match="409: ") as conflict:
        nb.cells["a"].replace("2")
    assert not isinstance(conflict.value, StaleCellError)
