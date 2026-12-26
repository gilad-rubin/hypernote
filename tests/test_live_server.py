"""Live-server integration tests for the narrow Hypernote Phase 1 surface."""

from __future__ import annotations

import asyncio
import json
import urllib.parse
from contextlib import asynccontextmanager

import pytest
from click.testing import CliRunner
from jupyter_client import AsyncKernelClient, find_connection_file

import hypernote
from hypernote import ChangeKind, HypernoteError
from hypernote.cli.main import cli
from tests.conftest import LiveServer
from tests.helpers import (
    await_job,
    code_cell,
    collect_stream_text,
    create_notebook,
    notebook_model,
    wait_for_sdk_output,
)


async def _create_live_notebook(jupyter_api, prefix: str) -> str:
    path = f"{prefix}-{asyncio.get_running_loop().time():.6f}.ipynb"
    await create_notebook(
        jupyter_api,
        path,
        code_cell("cell-a", "x = 41\nprint(x + 1)"),
        code_cell("cell-b", "name = input('Name? ')\nprint(f'hello {name}')"),
    )
    return path


def test_cli_discovers_generated_local_server_token(live_server: LiveServer):
    path = "cli-token-discovery.ipynb"

    result = CliRunner().invoke(
        cli,
        ["--server", live_server.base_url, "create", path, "--empty", "--brief"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["path"] == path
    assert (live_server.root_dir / path).exists()


async def test_sdk_move_preserves_nested_cell_state(jupyter_api, live_server: LiveServer):
    path = "move-preserves-state.ipynb"
    moving = code_cell("cell-a", "print('kept')")
    moving["execution_count"] = 7
    moving["metadata"] = {"custom": {"nested": ["value"]}}
    moving["outputs"] = [
        {"output_type": "stream", "name": "stdout", "text": ["kept\n"]}
    ]
    await create_notebook(jupyter_api, path, moving, code_cell("cell-b", "pass"))
    baseline_response = await jupyter_api.get(f"/api/contents/{urllib.parse.quote(path)}")
    baseline_response.raise_for_status()
    baseline = baseline_response.json()["content"]["cells"][0]
    notebook = await asyncio.to_thread(
        hypernote.connect,
        path,
        False,
        server=live_server.base_url,
        token=live_server.token,
    )

    await asyncio.to_thread(notebook.cells["cell-a"].move, after="cell-b")

    response = await jupyter_api.get(f"/api/contents/{urllib.parse.quote(path)}")
    response.raise_for_status()
    cells = response.json()["content"]["cells"]
    assert [cell["id"] for cell in cells] == ["cell-b", "cell-a"]
    assert cells[1]["source"] == baseline["source"]
    assert cells[1]["execution_count"] == baseline["execution_count"]
    assert cells[1]["outputs"] == baseline["outputs"]
    assert cells[1]["metadata"]["custom"] == baseline["metadata"]["custom"]


async def test_execute_persists_output(
    hypernote_api,
    jupyter_api,
):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    quoted = urllib.parse.quote(notebook, safe="")
    resp = await hypernote_api.post(f"/notebooks/{quoted}/execute", json={"cell_ids": ["cell-a"]})
    assert resp.status_code == 202
    job_id = resp.json()["job_id"]

    job = await await_job(hypernote_api, job_id)
    assert job["status"] == "succeeded"
    assert job["request_uids"]

    model = await jupyter_api.get(f"/api/contents/{urllib.parse.quote(notebook)}")
    model.raise_for_status()
    cells = model.json()["content"]["cells"]
    outputs = cells[0]["outputs"]
    assert outputs, "Expected outputs to be persisted into the notebook"


async def test_execute_does_not_create_project_collaboration_database(
    hypernote_api,
    jupyter_api,
    live_server: LiveServer,
):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live-temp-journal")
    quoted = urllib.parse.quote(notebook, safe="")
    resp = await hypernote_api.post(f"/notebooks/{quoted}/execute", json={"cell_ids": ["cell-a"]})
    resp.raise_for_status()

    job = await await_job(hypernote_api, resp.json()["job_id"])
    assert job["status"] == "succeeded"
    assert not (live_server.root_dir / ".jupyter_ystore.db").exists()


async def test_execute_honors_notebook_kernelspec_instead_of_defaulting(
    hypernote_api,
    jupyter_api,
):
    notebook = f"hypernote-live-missing-kernel-{asyncio.get_running_loop().time():.6f}.ipynb"
    model = notebook_model(code_cell("cell-a", "print('should not run')"))
    model["content"]["metadata"]["kernelspec"] = {
        "display_name": "Missing Kernel",
        "name": "missing-kernel",
    }
    response = await jupyter_api.put(f"/api/contents/{urllib.parse.quote(notebook)}", json=model)
    response.raise_for_status()

    quoted = urllib.parse.quote(notebook, safe="")
    execute = await hypernote_api.post(
        f"/notebooks/{quoted}/execute",
        json={"cell_ids": ["cell-a"]},
    )

    assert execute.status_code >= 400
    assert "missing-kernel" in execute.text


async def test_stdin_roundtrip(hypernote_api, jupyter_api):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    quoted = urllib.parse.quote(notebook, safe="")
    resp = await hypernote_api.post(f"/notebooks/{quoted}/execute", json={"cell_ids": ["cell-b"]})
    resp.raise_for_status()
    job_id = resp.json()["job_id"]

    waiting = await await_job(hypernote_api, job_id)
    assert waiting["status"] == "awaiting_input"

    send = await hypernote_api.post(f"/jobs/{job_id}/stdin", json={"value": "gilad"})
    send.raise_for_status()

    final = await await_job(
        hypernote_api,
        job_id,
        timeout=60.0,
        statuses={"running", "succeeded", "failed", "interrupted", "awaiting_input"},
    )
    assert final["status"] in {"running", "succeeded", "failed", "interrupted"}


async def test_runtime_open_and_stop(hypernote_api, jupyter_api):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    quoted = urllib.parse.quote(notebook, safe="")
    opened = await hypernote_api.post(
        f"/notebooks/{quoted}/runtime/open",
        json={"client_id": "integration-cli"},
    )
    opened.raise_for_status()
    assert opened.json()["state"] == "live-attached"

    status = await hypernote_api.get(f"/notebooks/{quoted}/runtime")
    status.raise_for_status()
    assert status.json()["kernel_id"] is not None

    stopped = await hypernote_api.post(f"/notebooks/{quoted}/runtime/stop", json={})
    stopped.raise_for_status()
    assert stopped.json()["state"] == "stopped"


async def test_document_insert_execute_roundtrip(
    hypernote_api,
    jupyter_api,
):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    quoted = urllib.parse.quote(notebook, safe="")
    inserted = await hypernote_api.post(
        f"/notebooks/{quoted}/cells",
        json={
            "id": "cell-inserted",
            "cell_type": "code",
            "source": "y = 20 + 22\nprint(y)",
            "after": "cell-a",
        },
    )
    inserted.raise_for_status()
    assert inserted.json()["cell"]["id"] == "cell-inserted"

    resp = await hypernote_api.post(
        f"/notebooks/{quoted}/execute",
        json={"cell_ids": ["cell-inserted"]},
    )
    resp.raise_for_status()
    job_id = resp.json()["job_id"]

    job = await await_job(hypernote_api, job_id)
    assert job["status"] == "succeeded"

    model = await hypernote_api.get(f"/notebooks/{quoted}/document")
    model.raise_for_status()
    cells = model.json()["content"]["cells"]
    inserted_cell = next(cell for cell in cells if cell["id"] == "cell-inserted")
    assert inserted_cell["execution_count"] is not None
    assert inserted_cell["outputs"], "Expected inserted cell outputs to persist"


async def test_cells_summary_bounds_rich_outputs_before_http_transport(
    hypernote_api,
    jupyter_api,
):
    notebook = f"hypernote-summary-{asyncio.get_running_loop().time():.6f}.ipynb"
    cell = code_cell("rich-cell", "display(value)")
    cell["execution_count"] = 1
    cell["outputs"] = [
        {
            "output_type": "display_data",
            "data": {
                "text/plain": "short preview",
                "text/html": "<div>" + ("x" * 100_000) + "</div>",
            },
            "metadata": {},
        }
    ]
    await create_notebook(jupyter_api, notebook, cell)
    quoted = urllib.parse.quote(notebook, safe="")

    response = await hypernote_api.get(
        f"/notebooks/{quoted}/cells",
        params={"view": "summary", "max_chars": 32},
    )

    response.raise_for_status()
    assert len(response.content) < 5_000
    summarized = response.json()["cells"][0]
    output = summarized["outputs"][0]
    assert "data" not in output
    assert output["text"] == "short preview"
    assert output["data_sizes"]["text/html"] == 100_011
    assert len(summarized["outputs_hash"]) == 64


async def test_sdk_diff_reports_add_edit_and_execution_changes(
    jupyter_api,
    live_server: LiveServer,
):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    nb = await asyncio.to_thread(
        hypernote.connect,
        notebook,
        False,
        server=live_server.base_url,
        token=live_server.token or None,
    )

    baseline = await asyncio.to_thread(nb.snapshot)

    inserted = await asyncio.to_thread(
        nb.cells.insert_code,
        "value = 1\nprint(value)",
        id="cell-added",
        after="cell-a",
    )
    added = await asyncio.to_thread(nb.diff, snapshot=baseline, full=True)
    added_by_id = {cell.id: cell for cell in added.cells}
    assert "cell-added" in added_by_id
    assert added_by_id["cell-added"].change_kinds == (ChangeKind.ADDED,)

    edit_baseline = await asyncio.to_thread(nb.snapshot)
    await asyncio.to_thread(inserted.replace, "value = 2\nprint(value)")
    edited = await asyncio.to_thread(nb.diff, snapshot=edit_baseline, full=True)
    assert len(edited.cells) == 1
    assert edited.cells[0].id == "cell-added"
    assert ChangeKind.SOURCE_EDITED in edited.cells[0].change_kinds

    run_baseline = await asyncio.to_thread(nb.snapshot)
    job = await asyncio.to_thread(inserted.run)
    await asyncio.to_thread(job.wait, 30)
    executed = await asyncio.to_thread(nb.diff, snapshot=run_baseline, full=True)
    assert len(executed.cells) == 1
    assert executed.cells[0].id == "cell-added"
    assert set(executed.cells[0].change_kinds) & {
        ChangeKind.OUTPUT_CHANGED,
        ChangeKind.EXECUTION_COUNT,
    }


async def test_inserted_cell_runs_immediately_with_live_runtime(
    jupyter_api,
    live_server: LiveServer,
):
    notebook = await _create_live_notebook(jupyter_api, "hypernote-live")
    nb = await asyncio.to_thread(
        hypernote.connect,
        notebook,
        False,
        server=live_server.base_url,
        token=live_server.token or None,
    )

    runtime = await asyncio.to_thread(nb.runtime.ensure)
    assert runtime.status.value == "live-attached"

    source = "\n".join(
        [
            "parts = [[108, 105, 118, 101], [45], [114, 117, 110]]",
            "print(''.join(chr(code) for group in parts for code in group))",
        ]
    )
    inserted = await asyncio.to_thread(
        nb.cells.insert_code,
        source,
        id="cell-live-runtime",
        after="cell-a",
    )

    job = await asyncio.to_thread(inserted.run)
    await asyncio.to_thread(job.wait, 30)
    await wait_for_sdk_output(inserted, "live-run", timeout=10)

    stream_text = collect_stream_text(inserted.outputs)
    assert "live-run" in stream_text
    assert inserted.execution_count is not None


TEN_SECOND_LOOP = "\n".join(
    [
        "import time",
        "print('started', flush=True)",
        "for _ in range(200):",
        "    time.sleep(0.05)",
    ]
)
FINISHED = {"succeeded", "failed", "interrupted"}


async def _notebook_with(jupyter_api, prefix: str, **sources: str) -> tuple[str, str]:
    path = f"{prefix}-{asyncio.get_running_loop().time():.6f}.ipynb"
    await create_notebook(
        jupyter_api, path, *(code_cell(cell_id, source) for cell_id, source in sources.items())
    )
    return path, f"/notebooks/{urllib.parse.quote(path, safe='')}"


async def _execute(hypernote_api, notebook: str, cell_id: str) -> str:
    response = await hypernote_api.post(f"{notebook}/execute", json={"cell_ids": [cell_id]})
    response.raise_for_status()
    return response.json()["job_id"]


async def _final_status(hypernote_api, job_id: str, timeout: float) -> str:
    job = await await_job(hypernote_api, job_id, timeout=timeout, statuses=FINISHED)
    return job["status"]


async def _kernel_id(hypernote_api, notebook: str) -> str:
    response = await hypernote_api.get(f"{notebook}/runtime")
    response.raise_for_status()
    return response.json()["kernel_id"]


async def _wait_for_cell_output(hypernote_api, notebook: str, cell_id: str) -> None:
    for _ in range(50):
        response = await hypernote_api.get(f"{notebook}/cells/{cell_id}")
        if response.json()["cell"]["outputs"]:
            return
        await asyncio.sleep(0.1)
    raise TimeoutError(f"{cell_id} produced no output")


@asynccontextmanager
async def _persons_client(kernel_id: str):
    client = AsyncKernelClient(connection_file=find_connection_file(f"kernel-{kernel_id}.json"))
    client.load_connection_file()
    client.start_channels()
    try:
        await client.wait_for_ready(timeout=20)
        yield client
    finally:
        client.stop_channels()


@pytest.mark.parametrize(
    ("route", "hypernote_is_running"),
    [("lab", False), ("lab", True), ("hypernote", False)],
)
async def test_stop_ends_a_persons_cell_on_a_kernel_hypernote_used(
    hypernote_api, jupyter_api, route, hypernote_is_running
):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-stop", quick="print(1)", loop=TEN_SECOND_LOOP
    )
    warm_up = await _execute(hypernote_api, notebook, "quick")
    assert await _final_status(hypernote_api, warm_up, timeout=30) == "succeeded"
    kernel_id = await _kernel_id(hypernote_api, notebook)

    async def stop() -> None:
        if route == "lab":
            response = await jupyter_api.post(f"/api/kernels/{kernel_id}/interrupt")
        else:
            response = await hypernote_api.post(f"{notebook}/interrupt", json={})
        response.raise_for_status()

    async with _persons_client(kernel_id) as person:
        if hypernote_is_running:
            running = await _execute(hypernote_api, notebook, "loop")
            await _wait_for_cell_output(hypernote_api, notebook, "loop")
        started = asyncio.Event()
        persons_cell = asyncio.create_task(
            person.execute_interactive(
                TEN_SECOND_LOOP,
                allow_stdin=False,
                output_hook=lambda msg: started.set() if msg["msg_type"] == "stream" else None,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=10)

        await stop()

        reply = await asyncio.wait_for(persons_cell, timeout=4)
        assert reply["content"].get("ename") == "KeyboardInterrupt"
        if hypernote_is_running:
            assert await _final_status(hypernote_api, running, timeout=4) == "failed"

    await stop()
    following = await _execute(hypernote_api, notebook, "quick")
    assert await _final_status(hypernote_api, following, timeout=10) == "succeeded"


SLOW_TO_INTERRUPT = """
import threading, time
_enumerate = threading.enumerate
def _enumerate_late():
    time.sleep(1)
    return _enumerate()
threading.enumerate = _enumerate_late
"""


async def test_stop_never_reaches_a_run_sent_after_it(hypernote_api, jupyter_api):
    _, notebook = await _notebook_with(
        jupyter_api,
        "hypernote-stop-then-run",
        setup=SLOW_TO_INTERRUPT,
        loop="import time\nfor _ in range(40): time.sleep(0.05)",
    )
    setup = await _execute(hypernote_api, notebook, "setup")
    assert await _final_status(hypernote_api, setup, timeout=30) == "succeeded"

    (await hypernote_api.post(f"{notebook}/interrupt", json={})).raise_for_status()
    following = await _execute(hypernote_api, notebook, "loop")

    assert await _final_status(hypernote_api, following, timeout=10) == "succeeded"


@pytest.mark.parametrize(
    "fatal",
    [
        "import os\nos._exit(1)",
        "import os, threading\nthreading.Timer(2, os._exit, (1,)).start()\ninput('waiting')",
    ],
    ids=["running", "awaiting-input"],
)
async def test_kernel_crash_fails_its_job_and_frees_the_queue(hypernote_api, jupyter_api, fatal):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-crash", fatal=fatal, quick="print('recovered')"
    )
    crashed = await _execute(hypernote_api, notebook, "fatal")
    queued = await _execute(hypernote_api, notebook, "quick")

    assert await _final_status(hypernote_api, crashed, timeout=20) == "failed"
    assert await _final_status(hypernote_api, queued, timeout=20) == "succeeded"
    response = await hypernote_api.get(f"{notebook}/cells/fatal")
    assert response.json()["cell"]["outputs"][-1]["ename"] == "KernelDied"


async def test_kernel_shutdown_fails_its_job_and_the_next_run_gets_a_new_kernel(
    hypernote_api, jupyter_api
):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-shutdown", loop=TEN_SECOND_LOOP, quick="print('recovered')"
    )
    running = await _execute(hypernote_api, notebook, "loop")
    await _wait_for_cell_output(hypernote_api, notebook, "loop")
    kernel_id = await _kernel_id(hypernote_api, notebook)

    response = await jupyter_api.delete(f"/api/kernels/{kernel_id}")
    response.raise_for_status()

    assert await _final_status(hypernote_api, running, timeout=10) == "failed"
    following = await _execute(hypernote_api, notebook, "quick")
    assert await _final_status(hypernote_api, following, timeout=20) == "succeeded"
    assert await _kernel_id(hypernote_api, notebook) != kernel_id


async def test_restart_during_a_job_fails_it_and_frees_the_queue(hypernote_api, jupyter_api):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-restart", loop=TEN_SECOND_LOOP, quick="print('recovered')"
    )
    running = await _execute(hypernote_api, notebook, "loop")
    await _wait_for_cell_output(hypernote_api, notebook, "loop")
    queued = await _execute(hypernote_api, notebook, "quick")

    kernel_id = await _kernel_id(hypernote_api, notebook)
    response = await jupyter_api.post(f"/api/kernels/{kernel_id}/restart")
    response.raise_for_status()

    assert await _final_status(hypernote_api, running, timeout=10) == "failed"
    assert await _final_status(hypernote_api, queued, timeout=20) == "succeeded"


async def test_insert_refuses_an_id_in_use_and_generates_a_missing_one(
    hypernote_api, jupyter_api, live_server: LiveServer
):
    path, notebook = await _notebook_with(jupyter_api, "hypernote-ids", a="print('old')")
    nb = await asyncio.to_thread(
        hypernote.connect, path, False, server=live_server.base_url, token=live_server.token
    )

    for insert in (nb.cells.insert_code, nb.cells.insert_markdown):
        with pytest.raises(HypernoteError, match="'a' already exists"):
            await asyncio.to_thread(insert, "print('new')", id="a")
    response = await hypernote_api.post(f"{notebook}/cells", json={"id": "a", "source": "x"})
    assert response.status_code == 409

    generated = []
    for _ in range(2):
        response = await hypernote_api.post(f"{notebook}/cells", json={"source": "pass"})
        response.raise_for_status()
        generated.append(response.json()["cell"]["id"])

    response = await hypernote_api.get(f"{notebook}/document")
    cells = response.json()["content"]["cells"]
    assert [cell["id"] for cell in cells] == ["a", *generated]
    assert all(generated) and len(set(generated)) == 2
    assert cells[0]["source"] == "print('old')"
