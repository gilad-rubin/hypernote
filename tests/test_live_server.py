"""Live-server integration tests for the narrow Hypernote Phase 1 surface."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
import uuid
from contextlib import asynccontextmanager

import httpx
import nbformat
import psutil
import pytest
from click.testing import CliRunner
from jupyter_client import AsyncKernelClient, find_connection_file

import hypernote
from hypernote import ChangeKind, HypernoteError
from hypernote.cli.main import cli
from hypernote.observation import MAX_READS_PER_REQUEST, hash_text
from tests.conftest import LiveServer, _running_server
from tests.helpers import (
    auth_headers,
    await_job,
    code_cell,
    collect_stream_text,
    create_notebook,
    hypernote_headers,
    notebook_model,
    open_lab_tab,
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

    cell = await asyncio.to_thread(lambda: notebook.cells["cell-a"])
    await asyncio.to_thread(lambda: cell.source)
    await asyncio.to_thread(cell.move, after="cell-b")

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


async def test_cli_max_output_reads_past_the_default_preview(
    jupyter_api,
    live_server: LiveServer,
):
    notebook = f"hypernote-max-output-{asyncio.get_running_loop().time():.6f}.ipynb"
    cell = code_cell("long", "print('line\\n' * 100_000)")
    cell["execution_count"] = 1
    text = "line\n" * 100_000
    cell["outputs"] = [{"output_type": "stream", "name": "stdout", "text": text}]
    await create_notebook(jupyter_api, notebook, cell)

    async def read_output(*args: str) -> str:
        result = await asyncio.to_thread(
            CliRunner().invoke,
            cli,
            ["--server", live_server.base_url, "cat", notebook, "--output", "long", *args],
        )
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["outputs"][0]["text"]

    assert len(await read_output()) == 400
    assert len(await read_output("--max-output", "3002")) == 3_002
    assert len(await read_output("--max-output", "200002")) == 200_002
    assert await read_output("--full-output") == text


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


async def _start_kernel(api: httpx.AsyncClient) -> str:
    response = await api.post("/api/kernels", json={"name": "python3"})
    response.raise_for_status()
    return response.json()["id"]


async def _run_in_lab(api: httpx.AsyncClient, kernel_id: str, code: str) -> str:
    response = await api.post(f"/api/kernels/{kernel_id}/execute", json={"code": code})
    response.raise_for_status()
    return response.headers["Location"]


async def _lab_result(api: httpx.AsyncClient, request: str, timeout: float) -> httpx.Response:
    deadline = time.monotonic() + timeout
    while (result := await api.get(request)).status_code == 202:
        assert time.monotonic() < deadline, "the Lab cell never got its result"
        await asyncio.sleep(0.25)
    return result


async def _lab_output(api: httpx.AsyncClient, request: str) -> list[str]:
    result = await _lab_result(api, request, timeout=30)
    result.raise_for_status()
    return collect_stream_text(json.loads(result.json()["outputs"])).split()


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
            assert await _final_status(hypernote_api, running, timeout=4) == "interrupted"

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


async def _stop_kernel(server: LiveServer, api: httpx.AsyncClient, ending: str) -> None:
    """Start a kernel, run a cell on it, and end the kernel the given way."""
    path, notebook = await _notebook_with(api, f"stopped-{uuid.uuid4().hex}", quick="print(1)")
    body = {"path": path, "name": path, "type": "notebook", "kernel": {"name": "python3"}}
    session = (await api.post("/api/sessions", json=body)).raise_for_status().json()
    kernel_id = session["kernel"]["id"]
    if ending == "runtime stop":
        async with httpx.AsyncClient(
            base_url=f"{server.base_url}/hypernote/api",
            headers=hypernote_headers(server.token),
            timeout=30,
        ) as hypernote_api:
            job = await _execute(hypernote_api, notebook, "quick")
            assert await _final_status(hypernote_api, job, timeout=30) == "succeeded"
            stopped = await hypernote_api.post(f"{notebook}/runtime/stop", json={})
            stopped.raise_for_status()
        return
    assert await _lab_output(api, await _run_in_lab(api, kernel_id, "print(1)")) == ["1"]
    if ending == "kernel delete":
        (await api.delete(f"/api/kernels/{kernel_id}")).raise_for_status()
    elif ending == "session delete":
        (await api.delete(f"/api/sessions/{session['id']}")).raise_for_status()
    deadline = time.monotonic() + 15
    while (await api.get(f"/api/kernels/{kernel_id}")).status_code != 404:
        assert time.monotonic() < deadline, f"the kernel still runs 15 seconds after: {ending}"
        await asyncio.sleep(0.2)


@pytest.mark.parametrize("ending", ["runtime stop", "kernel delete", "session delete", "idle cull"])
async def test_a_stopped_kernel_leaves_no_threads_in_the_server(tmp_path, ending):
    options = (
        ["--MappingKernelManager.cull_idle_timeout=2", "--MappingKernelManager.cull_interval=1"]
        if ending == "idle cull"
        else []
    )
    with _running_server(tmp_path, *options) as server:
        process = psutil.Process(server.pid)
        async with httpx.AsyncClient(
            base_url=server.base_url, headers=auth_headers(server.token), timeout=30
        ) as api:
            await _stop_kernel(server, api, ending)
            before = process.num_threads()

            await asyncio.gather(*(_stop_kernel(server, api, ending) for _ in range(4)))

            deadline = time.monotonic() + 15
            while (added := process.num_threads() - before) >= 8:
                assert time.monotonic() < deadline, f"4 stopped kernels left {added} threads"
                await asyncio.sleep(0.5)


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


def _write_old_notebook(live_server: LiveServer, name: str, minor: int, *cells: dict) -> str:
    path = f"{name}-{minor}-{time.monotonic_ns()}.ipynb"
    model = notebook_model(*cells)["content"]
    for cell in model["cells"]:
        cell.pop("id", None)
    model["nbformat_minor"] = minor
    (live_server.root_dir / path).write_text(json.dumps(model))
    return path


def _markdown_cell(cell_id: str, source: str) -> dict:
    return {"id": cell_id, "cell_type": "markdown", "metadata": {}, "source": source}


def _connect(live_server: LiveServer, path: str) -> hypernote.Notebook:
    return hypernote.connect(path, server=live_server.base_url, token=live_server.token)


@pytest.mark.parametrize("minor", [0, 4])
def test_notebook_older_than_cell_ids_works_everywhere(live_server: LiveServer, minor):
    path = _write_old_notebook(
        live_server,
        "old-format",
        minor,
        code_cell("", "value = 40\nprint(value)"),
        _markdown_cell("", "# Title"),
        code_cell("", "print(value + 2)"),
        code_cell("", "pass"),
        code_cell("", "pass"),
    )
    file = live_server.root_dir / path
    original = file.read_bytes()
    nb = _connect(live_server, path)

    ids = [cell.id for cell in nb.status().cells]
    assert len(set(ids)) == 5
    assert [cell.id for cell in nb.status(full=True).cells] == ids
    assert [cell.id for cell in nb.cells] == ids
    assert [nb.cells[cell_id].id for cell_id in ids] == ids
    time.sleep(2)
    assert file.read_bytes() == original

    first, title, second, spare, unused = ids
    assert nb.run(first, second).wait(30).status.value == "succeeded"
    assert "42" in collect_stream_text(nb.cells[second].outputs)
    nb.cells[title].replace("# New title")
    nb.cells[title].move(before=first)
    nb.cells.insert_code("print('new')", id="new", after=title)
    nb.cells[second].clear_outputs()
    nb.cells[spare].delete()

    saved = nbformat.reads(file.read_text(), as_version=nbformat.NO_CONVERT)
    nbformat.validate(saved)
    assert saved.nbformat_minor == 5
    assert [cell.id for cell in saved.cells] == [title, "new", first, second, unused]
    assert saved.cells[0].source == "# New title"
    assert "40" in collect_stream_text(saved.cells[2].outputs)
    assert saved.cells[3].outputs == []


def test_cell_ids_of_an_old_notebook_survive_a_change_to_its_file(live_server: LiveServer):
    path = _write_old_notebook(
        live_server, "old-changed", 4, code_cell("", "a = 1"), code_cell("", "b = 2")
    )
    nb = _connect(live_server, path)
    ids = [cell.id for cell in nb.status().cells]
    file = live_server.root_dir / path
    model = json.loads(file.read_text())
    model["cells"].insert(0, {**model["cells"][0], "source": "print('pulled')"})
    file.write_text(json.dumps(model))

    deadline = time.monotonic() + 15
    while len(cells := nb.status().cells) != 3 and time.monotonic() < deadline:
        time.sleep(0.25)

    assert [cell.id for cell in cells[1:]] == ids
    assert cells[0].id not in ids


@pytest.mark.parametrize("planted", [None, "<script>fromTheFile()</script>"])
async def test_a_running_cell_keeps_its_output_when_its_file_changes(
    hypernote_api, jupyter_api, live_server: LiveServer, planted
):
    signal = live_server.root_dir / f"file-changed-{time.monotonic_ns()}"
    path, notebook = await _notebook_with(
        jupyter_api,
        "hypernote-file-changed",
        running=f"""import pathlib, time
from IPython.display import HTML, display
print("started", flush=True)
while not pathlib.Path({str(signal)!r}).exists():
    time.sleep(0.1)
print("printed", flush=True)
display(HTML("<b>displayed</b>"))
"returned\"""",
        other="1",
    )
    job = await _execute(hypernote_api, notebook, "running")
    await _wait_for_cell_output(hypernote_api, notebook, "running")

    file = live_server.root_dir / path
    model = json.loads(file.read_text())
    running, other = model["cells"]
    other["source"] = "2"
    if planted is not None:
        output = {"output_type": "display_data", "metadata": {}, "data": {"text/html": planted}}
        running.update(outputs=[output], metadata={"trusted": True})
    file.write_text(json.dumps(model))
    for _ in range(100):
        response = await hypernote_api.get(f"{notebook}/cells/other")
        if response.json()["cell"]["source"] == "2":
            break
        await asyncio.sleep(0.1)
    signal.touch()

    assert await _final_status(hypernote_api, job, timeout=15) == "succeeded"
    following = await _execute(hypernote_api, notebook, "other")
    assert await _final_status(hypernote_api, following, timeout=15) == "succeeded"
    response = await hypernote_api.get(f"{notebook}/document")
    running, other = response.json()["content"]["cells"]
    assert running["outputs"][0]["text"] == ["started", "printed"]
    assert [output["data"] for output in running["outputs"][1:]] == [
        {"text/plain": "<IPython.core.display.HTML object>", "text/html": "<b>displayed</b>"},
        {"text/plain": "'returned'"},
    ]
    assert running["metadata"]["trusted"] is True
    assert other["outputs"][0]["data"] == {"text/plain": "2"}


async def test_running_a_text_cell_is_refused_and_frees_the_queue(
    hypernote_api, jupyter_api, live_server: LiveServer
):
    path = f"hypernote-run-text-{time.monotonic_ns()}.ipynb"
    await create_notebook(
        jupyter_api,
        path,
        code_cell("quick", "print(1)"),
        _markdown_cell("title", "# Title"),
        {**_markdown_cell("note", "raw text"), "cell_type": "raw"},
    )
    notebook = f"/notebooks/{urllib.parse.quote(path, safe='')}"
    nb = await asyncio.to_thread(_connect, live_server, path)

    for cell_ids in (["title"], ["note"], ["quick", "title"]):
        response = await hypernote_api.post(f"{notebook}/execute", json={"cell_ids": cell_ids})
        assert response.status_code == 400
        assert "cell, not code" in response.text
    with pytest.raises(HypernoteError, match="'title' is a markdown cell, not code"):
        await asyncio.to_thread(nb.run, "title")

    following = await _execute(hypernote_api, notebook, "quick")
    assert await _final_status(hypernote_api, following, timeout=30) == "succeeded"


async def test_queued_cell_that_becomes_text_fails_instead_of_hanging(hypernote_api, jupyter_api):
    _, notebook = await _notebook_with(
        jupyter_api,
        "hypernote-becomes-text",
        slow="import time\nprint('started', flush=True)\ntime.sleep(2)",
        changes="print(1)",
    )
    slow = await _execute(hypernote_api, notebook, "slow")
    await _wait_for_cell_output(hypernote_api, notebook, "slow")
    queued = await _execute(hypernote_api, notebook, "changes")
    (await hypernote_api.get(f"{notebook}/cells/changes?peek=0")).raise_for_status()
    (await hypernote_api.delete(f"{notebook}/cells/changes")).raise_for_status()
    response = await hypernote_api.post(
        f"{notebook}/cells", json={"id": "changes", "cell_type": "markdown", "source": "text"}
    )
    response.raise_for_status()

    assert await _final_status(hypernote_api, slow, timeout=10) == "succeeded"
    assert await _final_status(hypernote_api, queued, timeout=10) == "failed"


async def test_text_cells_are_saved_without_code_cell_fields(hypernote_api, jupyter_api):
    path, notebook = await _notebook_with(jupyter_api, "hypernote-text-cells", a="print(1)")
    for cell_type in ("markdown", "raw"):
        response = await hypernote_api.post(
            f"{notebook}/cells",
            json={"id": cell_type, "cell_type": cell_type, "source": "text"},
        )
        response.raise_for_status()
        cleared = await hypernote_api.post(f"{notebook}/cells/{cell_type}/clear-outputs", json={})
        assert cleared.status_code == 400
        assert f"'{cell_type}' is a {cell_type} cell" in cleared.text
    cleared = await hypernote_api.post(f"{notebook}/cells/missing/clear-outputs", json={})
    assert cleared.status_code == 404

    response = await jupyter_api.get(f"/api/contents/{urllib.parse.quote(path)}")
    nbformat.validate(nbformat.from_dict(response.json()["content"]))


async def test_created_notebook_saves_text_cells_without_code_cell_fields(hypernote_api):
    path = f"hypernote-created-{time.monotonic_ns()}.ipynb"
    markdown = {**code_cell("title", "# Title"), "cell_type": "markdown"}
    response = await hypernote_api.put(
        f"/notebooks/{urllib.parse.quote(path, safe='')}/document",
        json=notebook_model(markdown, code_cell("a", "print(1)")),
    )

    response.raise_for_status()
    nbformat.validate(nbformat.from_dict(response.json()["content"]))


async def test_simultaneous_first_edits_of_a_notebook_are_all_kept(hypernote_api, jupyter_api):
    path, notebook = await _notebook_with(jupyter_api, "hypernote-first-edits", a="print(1)")

    responses = await asyncio.gather(
        *(
            hypernote_api.post(f"{notebook}/cells", json={"id": f"new-{n}", "source": "pass"})
            for n in range(6)
        )
    )

    for response in responses:
        response.raise_for_status()
    response = await jupyter_api.get(f"/api/contents/{urllib.parse.quote(path)}")
    saved = {cell["id"] for cell in response.json()["content"]["cells"]}
    assert saved == {"a", *(f"new-{n}" for n in range(6))}


async def test_simultaneous_first_runs_of_a_notebook_all_succeed(hypernote_api, jupyter_api):
    path, notebook = await _notebook_with(
        jupyter_api, "hypernote-first-runs", a="print(1)", b="print(2)", c="print(3)"
    )

    jobs = await asyncio.gather(*(_execute(hypernote_api, notebook, cell) for cell in "abc"))

    for job in jobs:
        assert await _final_status(hypernote_api, job, timeout=30) == "succeeded"
    sessions = (await jupyter_api.get("/api/sessions")).json()
    assert len([session for session in sessions if session["path"] == path]) == 1


@pytest.mark.parametrize(
    "source",
    [
        TEN_SECOND_LOOP,
        "import asyncio\nprint('started', flush=True)\nawait asyncio.sleep(10)",
        "print('started', flush=True)\ninput('waiting')",
    ],
    ids=["loop", "top-level-await", "awaiting-input"],
)
async def test_interrupted_job_says_so(hypernote_api, jupyter_api, source):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-interrupted", stopped=source, wrong="1 / 0", quick="print(1)"
    )
    job = await _execute(hypernote_api, notebook, "stopped")
    if "input" in source:
        await await_job(hypernote_api, job, statuses={"awaiting_input"})
    else:
        await _wait_for_cell_output(hypernote_api, notebook, "stopped")

    (await hypernote_api.post(f"{notebook}/interrupt", json={})).raise_for_status()

    assert await _final_status(hypernote_api, job, timeout=5) == "interrupted"
    runtime = (await hypernote_api.get(f"{notebook}/runtime")).json()
    assert runtime["jobs"] == []
    assert runtime["active_jobs"] == []
    wrong = await _execute(hypernote_api, notebook, "wrong")
    assert await _final_status(hypernote_api, wrong, timeout=10) == "failed"
    following = await _execute(hypernote_api, notebook, "quick")
    assert await _final_status(hypernote_api, following, timeout=10) == "succeeded"


@pytest.mark.parametrize("hypernote_ran_before", [False, True])
async def test_run_does_not_wait_for_a_persons_long_cell(
    hypernote_api, jupyter_api, hypernote_ran_before
):
    _, notebook = await _notebook_with(jupyter_api, "hypernote-busy-main", quick="print(1)")
    if hypernote_ran_before:
        warm_up = await _execute(hypernote_api, notebook, "quick")
        assert await _final_status(hypernote_api, warm_up, timeout=30) == "succeeded"
    else:
        (await hypernote_api.post(f"{notebook}/runtime/open", json={})).raise_for_status()
    kernel_id = await _kernel_id(hypernote_api, notebook)

    async with _persons_client(kernel_id) as person:
        started = asyncio.Event()
        persons_cell = asyncio.create_task(
            person.execute_interactive(
                "import time\nprint('started', flush=True)\n"
                "for _ in range(900): time.sleep(0.05)",
                allow_stdin=False,
                output_hook=lambda msg: started.set() if msg["msg_type"] == "stream" else None,
            )
        )
        await asyncio.wait_for(started.wait(), timeout=10)

        job = await _execute(hypernote_api, notebook, "quick")

        assert await _final_status(hypernote_api, job, timeout=40) == "succeeded"
        assert not persons_cell.done()
        (await jupyter_api.post(f"/api/kernels/{kernel_id}/interrupt")).raise_for_status()
        await asyncio.wait_for(persons_cell, timeout=5)


async def test_first_runs_that_ask_for_input_all_get_to_ask(hypernote_api, jupyter_api):
    async def first_run(number: int) -> None:
        _, notebook = await _notebook_with(
            jupyter_api, f"hypernote-first-input-{number}", ask="input('Name? ')"
        )
        job = await _execute(hypernote_api, notebook, "ask")
        await await_job(hypernote_api, job, statuses={"awaiting_input"})
        (await hypernote_api.post(f"{notebook}/runtime/stop", json={})).raise_for_status()

    await asyncio.gather(*(first_run(number) for number in range(8)))


async def test_an_answer_reaches_a_run_that_started_during_a_persons_cell(
    hypernote_api, jupyter_api
):
    _, notebook = await _notebook_with(
        jupyter_api, "hypernote-busy-input", ask="print('hello', input('Name? '))"
    )
    (await hypernote_api.post(f"{notebook}/runtime/open", json={})).raise_for_status()
    kernel_id = await _kernel_id(hypernote_api, notebook)

    async with _persons_client(kernel_id) as person:
        persons_cell = person.execute("import time; time.sleep(3)")
        job = await _execute(hypernote_api, notebook, "ask")
        await await_job(hypernote_api, job, statuses={"awaiting_input"})
        while (await person.get_shell_msg(timeout=20))["parent_header"]["msg_id"] != persons_cell:
            pass
        await asyncio.sleep(0.5)

        answer = await hypernote_api.post(f"/jobs/{job}/stdin", json={"value": "maya"})
        answer.raise_for_status()

        assert await _final_status(hypernote_api, job, timeout=10) == "succeeded"


@pytest.mark.parametrize("hypernote_ran_before", [False, True])
async def test_queued_run_leaves_a_lab_cells_replies_alone(
    hypernote_api, jupyter_api, hypernote_ran_before
):
    _, notebook = await _notebook_with(jupyter_api, "hypernote-lab-cell", quick="print(1)")
    if hypernote_ran_before:
        warm_up = await _execute(hypernote_api, notebook, "quick")
        assert await _final_status(hypernote_api, warm_up, timeout=30) == "succeeded"
    else:
        (await hypernote_api.post(f"{notebook}/runtime/open", json={})).raise_for_status()
    kernel_id = await _kernel_id(hypernote_api, notebook)
    request = await _run_in_lab(
        jupyter_api,
        kernel_id,
        "import time\ntime.sleep(0.5)\n"
        "for n in range(40): print(n, flush=True); time.sleep(0.1)",
    )
    await asyncio.sleep(1)

    job = await _execute(hypernote_api, notebook, "quick")

    assert await _lab_output(jupyter_api, request) == [str(n) for n in range(40)]
    assert await _final_status(hypernote_api, job, timeout=15) == "succeeded"


@pytest.fixture
async def late_output_api(late_output_server: LiveServer):
    async with httpx.AsyncClient(
        base_url=late_output_server.base_url,
        headers=auth_headers(late_output_server.token),
        timeout=30,
    ) as client:
        yield client


async def test_first_lab_runs_on_a_new_kernel_keep_their_output(late_output_api):
    kernel_id = await _start_kernel(late_output_api)

    requests = [
        await _run_in_lab(late_output_api, kernel_id, f"print('{name}-1')\nprint('{name}-2')")
        for name in ("first", "queued", "last")
    ]

    printed = [await _lab_output(late_output_api, request) for request in requests]
    assert printed == [[f"{name}-1", f"{name}-2"] for name in ("first", "queued", "last")]


@pytest.mark.parametrize("ending", ["restart", "crash"])
async def test_first_lab_runs_after_a_kernel_is_replaced_keep_their_output(
    late_output_api, ending
):
    kernel_id = await _start_kernel(late_output_api)
    code = "import os; os._exit(1)" if ending == "crash" else TEN_SECOND_LOOP
    ended = await _run_in_lab(late_output_api, kernel_id, code)
    if ending == "restart":
        await asyncio.sleep(5)
        restart = await late_output_api.post(f"/api/kernels/{kernel_id}/restart")
        restart.raise_for_status()
    result = await _lab_result(late_output_api, ended, timeout=20)
    assert result.status_code == 404

    requests = [
        await _run_in_lab(late_output_api, kernel_id, f"print('{name}-1')\nprint('{name}-2')")
        for name in ("recovered", "queued")
    ]

    printed = [await _lab_output(late_output_api, request) for request in requests]
    assert printed == [["recovered-1", "recovered-2"], ["queued-1", "queued-2"]]


async def test_first_lab_and_hypernote_runs_that_start_together_keep_their_output(
    hypernote_api, jupyter_api
):
    async def first_runs(number: int) -> list[str]:
        _, notebook = await _notebook_with(
            jupyter_api, f"hypernote-first-lab-{number}", quick="print(1)"
        )
        (await hypernote_api.post(f"{notebook}/runtime/open", json={})).raise_for_status()
        kernel_id = await _kernel_id(hypernote_api, notebook)
        request, job = await asyncio.gather(
            _run_in_lab(jupyter_api, kernel_id, "print('lab-1')\nprint('lab-2')"),
            _execute(hypernote_api, notebook, "quick"),
        )
        printed = await _lab_output(jupyter_api, request)
        assert await _final_status(hypernote_api, job, timeout=30) == "succeeded"
        (await hypernote_api.post(f"{notebook}/runtime/stop", json={})).raise_for_status()
        return printed

    printed = await asyncio.gather(*(first_runs(number) for number in range(6)))
    assert printed == [["lab-1", "lab-2"]] * 6


WRITES = ["replace", "delete", "move", "clear-outputs"]
LONG_SOURCE = "\n".join(f"value_{line} = {line}" for line in range(30))


def _run_cli(live_server: LiveServer, *arguments: str, actor: str = "cli-agent"):
    server = ["--server", live_server.base_url, "--token", live_server.token]
    return CliRunner().invoke(cli, [*server, "--actor-id", actor, *arguments])


class CliAgent:
    def __init__(self, live_server: LiveServer, path: str, actor: str = "cli-agent"):
        self.run = lambda *arguments: _run_cli(live_server, *arguments, actor=actor)
        self.path = path

    def read(self, cell_id: str) -> str:
        result = self.run("cat", self.path, "--cell", cell_id, "--full", "--brief")
        assert result.exit_code == 0, result.output
        return json.loads(result.output)["cells"][0]["source"]

    def write(
        self, operation: str, cell_id: str, source: str = "print('agent')", *more: str
    ) -> str | None:
        options = {"replace": ["-s", source], "move": ["--after", "other"]}.get(operation, [])
        result = self.run("edit", operation, self.path, cell_id, *options, *more)
        return None if result.exit_code == 0 else result.output


class SdkAgent:
    def __init__(self, live_server: LiveServer, path: str):
        self.cells = _connect(live_server, path).cells

    def read(self, cell_id: str) -> str:
        return self.cells[cell_id].source

    def write(self, operation: str, cell_id: str, source: str = "print('agent')") -> str | None:
        cell = self.cells[cell_id]
        try:
            if operation == "replace":
                cell.replace(source)
            elif operation == "move":
                cell.move(after="other")
            elif operation == "delete":
                cell.delete()
            else:
                cell.clear_outputs()
        except HypernoteError as exc:
            return exc.current_source
        return None


class HttpAgent:
    def __init__(self, live_server: LiveServer, path: str, actor: str = "http-agent"):
        self.client = httpx.Client(
            base_url=f"{live_server.base_url}/hypernote/api/notebooks/{urllib.parse.quote(path)}",
            headers=hypernote_headers(live_server.token, actor_id=actor),
            timeout=30,
        )
        self.etags: dict[str, str] = {}

    def read(self, cell_id: str) -> str:
        response = self.client.get(f"/cells/{cell_id}").raise_for_status()
        self.etags[cell_id] = response.headers["ETag"]
        return response.json()["cell"]["source"]

    def write(self, operation: str, cell_id: str, source: str = "print('agent')") -> str | None:
        cell = f"/cells/{cell_id}"
        headers = {"If-Match": self.etags[cell_id]} if cell_id in self.etags else {}
        if operation == "replace":
            response = self.client.patch(cell, json={"source": source}, headers=headers)
        elif operation == "delete":
            response = self.client.delete(cell, headers=headers)
        else:
            body = {"after": "other"} if operation == "move" else {}
            response = self.client.post(f"{cell}/{operation}", json=body, headers=headers)
        if response.status_code == 409:
            refusal = response.json()
            assert refusal["current_source_hash"] == hash_text(refusal["current_source"])
            return refusal["current_source"]
        response.raise_for_status()
        if operation != "delete":
            self.etags[cell_id] = response.headers["ETag"]
        return None


def _live_texts(live_server: LiveServer, path: str) -> dict[str, str]:
    onlooker = HttpAgent(live_server, path, actor="onlooker")
    cells = onlooker.client.get("/cells").raise_for_status().json()["cells"]
    return {cell["id"]: cell["source"] for cell in cells}


def _saved_texts(live_server: LiveServer, path: str) -> dict[str, str]:
    deadline = time.monotonic() + 5
    while True:
        try:
            notebook = json.loads((live_server.root_dir / path).read_text())
            return {cell["id"]: "".join(cell["source"]) for cell in notebook["cells"]}
        except json.JSONDecodeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


async def _wait_until_saved(live_server: LiveServer, path: str, texts: dict[str, str]) -> None:
    for _ in range(100):
        if _live_texts(live_server, path) == _saved_texts(live_server, path) == texts:
            return
        await asyncio.sleep(0.1)
    raise TimeoutError(f"{_saved_texts(live_server, path)} was never {texts}")


@pytest.mark.parametrize("operation", WRITES)
@pytest.mark.parametrize("agent_type", [CliAgent, SdkAgent, HttpAgent])
async def test_a_write_to_text_a_person_typed_since_the_last_read_is_refused(
    jupyter_api, live_server: LiveServer, agent_type, operation
):
    path, _ = await _notebook_with(jupyter_api, "stale-write", step="print('step')", other="2")
    agent = agent_type(live_server, path)
    await asyncio.to_thread(agent.read, "step")

    async with open_lab_tab(live_server.base_url, live_server.token, path) as tab:
        typed = await tab.type_at_end("step", "\n# typed by a person")
        texts = {"step": typed, "other": "2"}
        await _wait_until_saved(live_server, path, texts)

        for _ in range(2):
            refusal = await asyncio.to_thread(agent.write, operation, "step")
            assert list(_live_texts(live_server, path).items()) == list(texts.items())
            assert list(_saved_texts(live_server, path).items()) == list(texts.items())
            assert refusal is not None
            assert typed in refusal
        assert str(tab.notebook.ycells[0]["source"]) == typed

        assert await asyncio.to_thread(agent.read, "step") == typed
        assert await asyncio.to_thread(agent.write, operation, "step") is None


@pytest.mark.parametrize("changed_by", ["the file", "another agent"])
@pytest.mark.parametrize("operation", ["replace", "delete"])
async def test_a_write_is_refused_whoever_changed_the_cell(
    jupyter_api, live_server: LiveServer, operation, changed_by
):
    path, _ = await _notebook_with(jupyter_api, "stale-write", step="print('step')", other="2")
    agent = CliAgent(live_server, path)
    await asyncio.to_thread(agent.read, "step")

    if changed_by == "the file":
        file = live_server.root_dir / path
        notebook = json.loads(file.read_text())
        notebook["cells"][0]["source"] = "changed = True"
        file.write_text(json.dumps(notebook))
    else:
        colleague = CliAgent(live_server, path, actor="colleague")
        await asyncio.to_thread(colleague.read, "step")
        assert await asyncio.to_thread(colleague.write, "replace", "step", "changed = True") is None

    refusal = await asyncio.to_thread(agent.write, operation, "step")

    assert _live_texts(live_server, path) == {"step": "changed = True", "other": "2"}
    assert _saved_texts(live_server, path) == {"step": "changed = True", "other": "2"}
    assert refusal is not None
    assert "changed = True" in refusal


async def test_only_seeing_the_whole_text_counts_as_reading_it(
    jupyter_api, live_server: LiveServer
):
    path, _ = await _notebook_with(jupyter_api, "stale-write", step=LONG_SOURCE, other="2")
    agent = CliAgent(live_server, path)
    await asyncio.to_thread(agent.read, "step")

    async with open_lab_tab(live_server.base_url, live_server.token, path) as tab:
        typed = await tab.type_at_end("step", "\n# typed by a person")
        await _wait_until_saved(live_server, path, {"step": typed, "other": "2"})
        for command in (
            ["status", path, "--brief"],
            ["status", path],
            ["cat", path],
            ["cat", path, "--output", "step"],
            ["exec", path, "step", "--brief"],
            ["restart", path],
            ["runtime", "stop", path],
        ):
            shown = await asyncio.to_thread(agent.run, *command)
            assert shown.exit_code == 0, shown.output
            assert "# typed by a person" not in shown.output
            refusal = await asyncio.to_thread(agent.write, "replace", "step")
            assert _live_texts(live_server, path)["step"] == typed, command
            assert refusal is not None, command

        assert (await asyncio.to_thread(agent.run, "cat", path, "--full")).exit_code == 0
        assert await asyncio.to_thread(agent.write, "replace", "step") is None


async def test_a_clipped_read_after_a_restart_does_not_allow_a_write(tmp_path):
    path = "restart.ipynb"
    content = notebook_model(code_cell("step", LONG_SOURCE))["content"]
    (tmp_path / path).write_text(json.dumps(content))
    with _running_server(tmp_path) as server:
        await asyncio.to_thread(CliAgent(server, path).read, "step")

    with _running_server(tmp_path) as server:
        agent = CliAgent(server, path)
        async with open_lab_tab(server.base_url, server.token, path) as tab:
            typed = await tab.type_at_end("step", "\n# typed by a person")
            await _wait_until_saved(server, path, {"step": typed})

            for _ in range(2):
                refusal = await asyncio.to_thread(agent.write, "replace", "step")
                assert _live_texts(server, path) == _saved_texts(server, path) == {"step": typed}
                assert refusal is not None
                assert typed in refusal
                clipped = await asyncio.to_thread(agent.run, "cat", path)
                assert clipped.exit_code == 0, clipped.output
                assert "# typed by a person" not in clipped.output

            assert await asyncio.to_thread(agent.read, "step") == typed
            assert await asyncio.to_thread(agent.write, "replace", "step") is None
            assert _live_texts(server, path) == {"step": "print('agent')"}


@pytest.mark.parametrize("operation", ["replace", "delete"])
@pytest.mark.parametrize("command", ["cat", "status"])
async def test_a_new_actor_that_saw_a_clipped_cell_has_not_read_it(
    jupyter_api, live_server: LiveServer, command, operation
):
    source = f"{LONG_SOURCE}\n# typed by a person"
    path, _ = await _notebook_with(jupyter_api, "clipped-read", step=source, other="2")
    agent = CliAgent(live_server, path, actor="newcomer")
    clipped = await asyncio.to_thread(agent.run, command, path)
    assert clipped.exit_code == 0, clipped.output
    assert "# typed by a person" not in clipped.output

    refusal = await asyncio.to_thread(agent.write, operation, "step")

    assert _live_texts(live_server, path) == {"step": source, "other": "2"}
    assert refusal is not None
    assert source in refusal
    assert await asyncio.to_thread(agent.write, operation, "other") is None
    await asyncio.to_thread(agent.read, "step")
    assert await asyncio.to_thread(agent.write, operation, "step") is None


@pytest.mark.parametrize("cell_id", ["reads", "document", "cells"])
async def test_a_cell_may_be_named_like_a_notebook_route(
    jupyter_api, live_server: LiveServer, cell_id
):
    path, _ = await _notebook_with(jupyter_api, "route-names", **{cell_id: "1", "other": "2"})
    agent = HttpAgent(live_server, path)
    shown = {"id": "other", "source_hash": hash_text("2"), "complete": True}
    recorded = agent.client.post("/reads", json={"cells": [shown]})
    assert recorded.raise_for_status().json() == {"recorded": 1}
    assert agent.write("replace", "other", "3") is None

    assert agent.read(cell_id) == "1"
    assert agent.write("replace", cell_id, "4") is None
    assert _live_texts(live_server, path) == {cell_id: "4", "other": "3"}
    assert agent.write("delete", cell_id) is None
    assert _live_texts(live_server, path) == {"other": "3"}


@pytest.mark.parametrize(
    "malformed",
    [
        {"id": ["step"]},
        {"id": {}},
        {"source_hash": ["hash"]},
        {"source_hash": "a" * 129},
        {"complete": "no"},
        None,
    ],
)
async def test_malformed_reads_are_refused_and_record_nothing(
    jupyter_api, live_server: LiveServer, malformed
):
    path, _ = await _notebook_with(jupyter_api, "malformed-reads", step="1", other="2")
    agent = HttpAgent(live_server, path)
    read = {"id": "step", "source_hash": hash_text("1"), "complete": True}
    cells = {} if malformed is None else [read, {**read, **malformed}]

    assert agent.client.post("/reads", json={"cells": cells}).status_code == 400
    assert agent.write("replace", "step") == "1"


async def test_replacing_a_cell_nobody_read_is_refused_with_its_text(
    jupyter_api, live_server: LiveServer
):
    path, _ = await _notebook_with(jupyter_api, "unread-write", step="print('step')", empty="")
    await asyncio.to_thread(CliAgent(live_server, path).read, "step")
    script = SdkAgent(live_server, path)

    for operation in ("replace", "delete"):
        assert await asyncio.to_thread(script.write, operation, "step") == "print('step')"
    assert _live_texts(live_server, path) == {"step": "print('step')", "empty": ""}

    assert await asyncio.to_thread(script.write, "replace", "empty") is None
    await asyncio.to_thread(script.read, "step")
    assert await asyncio.to_thread(script.write, "replace", "step") is None


@pytest.mark.parametrize("agent_type", [CliAgent, SdkAgent, HttpAgent])
async def test_an_agent_goes_on_editing_what_nobody_else_changed(
    jupyter_api, live_server: LiveServer, agent_type
):
    path, _ = await _notebook_with(jupyter_api, "own-writes", step="print('step')", other="2")
    agent = agent_type(live_server, path)
    await asyncio.to_thread(agent.read, "step")

    async with open_lab_tab(live_server.base_url, live_server.token, path) as tab:
        typed = await tab.type_at_end("other", "\n# typed by a person")
        await _wait_until_saved(live_server, path, {"step": "print('step')", "other": typed})
        for source in ("print('one')", "print('two')"):
            assert await asyncio.to_thread(agent.write, "replace", "step", source) is None
            assert _live_texts(live_server, path) == {"step": source, "other": typed}
            assert _saved_texts(live_server, path) == {"step": source, "other": typed}
        for operation in ("clear-outputs", "move", "delete"):
            assert await asyncio.to_thread(agent.write, operation, "step") is None
    assert _saved_texts(live_server, path) == {"other": typed}


async def test_a_cell_an_agent_inserted_needs_no_read_before_it_is_fixed(
    live_server: LiveServer,
):
    path = f"own-insert-{time.monotonic_ns()}.ipynb"
    agent = CliAgent(live_server, path)
    assert (await asyncio.to_thread(agent.run, "create", path, "--empty")).exit_code == 0
    inserted = await asyncio.to_thread(agent.run, "ix", path, "-s", "1 / 0", "--brief")
    (cell_id,) = json.loads(inserted.output)["cell_ids"]
    assert (await asyncio.to_thread(agent.run, "restart", path)).exit_code == 0

    assert await asyncio.to_thread(agent.write, "replace", cell_id, "print('fixed')") is None
    fixed = await asyncio.to_thread(agent.run, "exec", path, cell_id, "--brief")
    assert json.loads(fixed.output)["cells"][0]["output_preview"] == "fixed"


@pytest.mark.parametrize("bare_get", ["/cells/step", "/cells", "/document"])
async def test_a_bare_get_does_not_authorize_an_overwrite(
    jupyter_api, live_server: LiveServer, bare_get
):
    """Clients up to 0.7.0 look a cell up with a bare GET right before they write to it."""
    path, _ = await _notebook_with(jupyter_api, "bare-get", step="print('step')", other="2")
    client = HttpAgent(live_server, path, actor="old-client").client
    colleague = HttpAgent(live_server, path, actor="colleague")
    client.get("/cells/step").raise_for_status()
    colleague.read("step")
    assert colleague.write("replace", "step", "changed = True") is None

    client.get(bare_get).raise_for_status()
    refused = client.patch("/cells/step", json={"source": "draft"})

    assert refused.status_code == 409
    assert refused.json()["current_source"] == "changed = True"
    assert refused.json()["current_source_hash"] == hash_text("changed = True")
    assert _live_texts(live_server, path)["step"] == "changed = True"
    etag = client.get("/cells/step").headers["ETag"]
    assert etag == f'"{refused.json()["current_source_hash"]}"'
    written = client.patch("/cells/step", json={"source": "draft"}, headers={"If-Match": etag})
    assert written.status_code == 200
    assert written.headers["ETag"] == f'"{hash_text("draft")}"'


async def test_a_cells_etag_never_hides_a_change_to_its_outputs(hypernote_api, jupyter_api):
    _, notebook = await _notebook_with(jupyter_api, "etag-outputs", step="print('ran')")
    before = await hypernote_api.get(f"{notebook}/cells/step")
    job_id = await _execute(hypernote_api, notebook, "step")
    assert await _final_status(hypernote_api, job_id, timeout=30) == "succeeded"

    etag = {"If-None-Match": before.headers["ETag"]}
    after = await hypernote_api.get(f"{notebook}/cells/step", headers=etag)

    assert after.headers["ETag"] == before.headers["ETag"]
    assert after.status_code == 200
    assert after.json()["cell"]["outputs"]


def _cli_source_hash(agent: CliAgent, cell_id: str) -> str:
    shown = agent.run("cat", agent.path, "--cell", cell_id, "--full", "--brief")
    return json.loads(shown.output)["cells"][0]["source_hash"]


@pytest.mark.parametrize("operation", WRITES)
@pytest.mark.parametrize("agent_type", [CliAgent, SdkAgent])
async def test_parallel_agents_with_one_actor_id_cannot_overwrite_each_other(
    jupyter_api, live_server: LiveServer, agent_type, operation
):
    path, _ = await _notebook_with(jupyter_api, "one-actor", step="print('step')", other="2")
    first, second = agent_type(live_server, path), agent_type(live_server, path)

    def race() -> str | None:
        first.read("step")
        second.read("step")
        known = []
        if agent_type is CliAgent:
            known = ["--expected-source-hash", _cli_source_hash(first, "step")]
        assert second.write("replace", "step", "theirs = True") is None
        return first.write(operation, "step", "mine = True", *known)

    refusal = await asyncio.to_thread(race)

    assert refusal is not None
    assert "theirs = True" in refusal
    assert list(_live_texts(live_server, path).items()) == [
        ("step", "theirs = True"),
        ("other", "2"),
    ]


async def test_an_expected_source_hash_outlives_the_server(tmp_path):
    path = "restart.ipynb"
    content = notebook_model(code_cell("step", "1"), code_cell("edited", "2"))["content"]
    (tmp_path / path).write_text(json.dumps(content))
    with _running_server(tmp_path) as server:
        agent = CliAgent(server, path)
        hashes = {
            cell_id: await asyncio.to_thread(_cli_source_hash, agent, cell_id)
            for cell_id in ("step", "edited")
        }

    with _running_server(tmp_path) as server:
        agent = CliAgent(server, path)
        colleague = CliAgent(server, path, actor="colleague")
        await asyncio.to_thread(colleague.read, "edited")
        edit = ("replace", "edited", "changed = True")
        assert await asyncio.to_thread(colleague.write, *edit) is None

        for cell_id, refused in (("step", False), ("edited", True)):
            expected = ["--expected-source-hash", hashes[cell_id]]
            refusal = await asyncio.to_thread(agent.write, "replace", cell_id, "mine", *expected)
            assert (refusal is not None) is refused
        assert _live_texts(server, path) == {"step": "mine", "edited": "changed = True"}


@pytest.mark.parametrize("operation", WRITES)
async def test_a_write_by_an_agent_that_read_nothing_passes_only_on_an_empty_cell(
    jupyter_api, live_server: LiveServer, operation
):
    path, _ = await _notebook_with(jupyter_api, "unread", step="1", empty="", other="2")
    texts = {"step": "1", "empty": "", "other": "2"}
    agent = HttpAgent(live_server, path, actor="newcomer")

    assert agent.write(operation, "step") == "1"
    assert list(_live_texts(live_server, path).items()) == list(texts.items())
    assert agent.write(operation, "empty") is None


async def test_reads_are_recorded_only_for_cells_that_exist(jupyter_api, live_server: LiveServer):
    path, _ = await _notebook_with(jupyter_api, "unknown-reads", step="1")
    read = {"id": "step", "source_hash": hash_text("1"), "complete": True}
    cells = [read, {**read, "id": "missing"}]
    agent = HttpAgent(live_server, path)

    assert agent.client.post("/reads", json={"cells": cells}).json() == {"recorded": 1}
    clipped = agent.client.post("/reads", json={"cells": [{**read, "complete": False}]})
    assert clipped.json() == {"recorded": 0}
    too_many = agent.client.post("/reads", json={"cells": [read] * (MAX_READS_PER_REQUEST + 1)})
    assert too_many.status_code == 400
    unknown = HttpAgent(live_server, f"no-such-{path}")
    assert unknown.client.post("/reads", json={"cells": cells}).status_code == 404
    assert not (live_server.root_dir / f"no-such-{path}").exists()


@pytest.mark.parametrize("operation", WRITES)
async def test_an_unclear_expected_text_is_refused(jupyter_api, live_server: LiveServer, operation):
    path, _ = await _notebook_with(jupyter_api, "if-match", step="1", other="2")
    agent = HttpAgent(live_server, path)
    method, route, body = {
        "replace": ("PATCH", "", {"source": "3"}),
        "delete": ("DELETE", "", {}),
        "move": ("POST", "/move", {"after": "other"}),
        "clear-outputs": ("POST", "/clear-outputs", {}),
    }[operation]
    current = hash_text("1")
    agent.client.get("/cells/step?peek=0").raise_for_status()

    def write(headers: dict[str, str], body: object) -> int:
        url = f"/cells/step{route}"
        return agent.client.request(method, url, json=body, headers=headers).status_code

    tags = ["*", '"*"', "", '""', f'W/"{current}"', f'"{current}", "{current}"', f'"{current}']
    for tag in [*tags, f'" {current}"', "a" * 129]:
        assert write({"If-Match": tag}, body) == 400, tag
    for expected in ("", "*", None, 1, [current]):
        assert write({}, {**body, "expected_source_hash": expected}) == 400, expected
    different = {**body, "expected_source_hash": hash_text("2")}
    assert write({"If-Match": f'"{current}"'}, different) == 400
    assert write({}, [body]) == 400
    assert write({}, different) == 409
    assert _live_texts(live_server, path) == {"step": "1", "other": "2"}

    agreeing = {**body, "expected_source_hash": current}
    assert write({"If-Match": current}, agreeing) == 200


NOT_JSON_OBJECTS = {
    "malformed": b'{"expected_source_hash": "bad"',
    "invalid utf-8": b"\xff",
    "list": b"[]",
    "null": b"null",
}


def _status_and_reason(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.reason_phrase


@pytest.mark.parametrize("body", NOT_JSON_OBJECTS.values(), ids=NOT_JSON_OBJECTS.keys())
@pytest.mark.parametrize("operation", WRITES)
async def test_a_write_whose_body_is_no_json_object_changes_nothing(
    jupyter_api, live_server: LiveServer, operation, body
):
    path = f"bad-body-{uuid.uuid4().hex}.ipynb"
    output = {"output_type": "stream", "name": "stdout", "text": "ran"}
    ran = {**code_cell("step", "print('ran')"), "execution_count": 1, "outputs": [output]}
    await create_notebook(jupyter_api, path, ran, code_cell("other", "2"))
    client = HttpAgent(live_server, path).client
    method, route, unnamed_status = {
        "replace": ("PATCH", "", 400),
        "delete": ("DELETE", "", 200),
        "move": ("POST", "/move", 200),
        "clear-outputs": ("POST", "/clear-outputs", 200),
    }[operation]
    url = f"/cells/step{route}"
    before = client.get("/cells?peek=0").raise_for_status().json()
    assert before["cells"][0]["outputs"]

    refused = client.request(method, url, content=body)

    assert client.get("/cells").json() == before
    assert _status_and_reason(refused) == (400, "the body must be a JSON object")
    assert client.request(method, url, content=b"").status_code == unnamed_status
    assert (client.get("/cells").json() == before) is (operation == "replace")


@pytest.mark.parametrize("body", NOT_JSON_OBJECTS.values(), ids=NOT_JSON_OBJECTS.keys())
async def test_a_body_that_is_no_json_object_creates_nothing(
    jupyter_api, live_server: LiveServer, body
):
    path, _ = await _notebook_with(jupyter_api, "bad-create", step="1")
    agent = HttpAgent(live_server, path)
    absent = HttpAgent(live_server, f"absent-{path}")

    inserted = agent.client.post("/cells", content=body)
    created = absent.client.put("/document", content=body)

    assert _live_texts(live_server, path) == {"step": "1"}
    assert not (live_server.root_dir / f"absent-{path}").exists()
    for refused in (inserted, created):
        assert _status_and_reason(refused) == (400, "the body must be a JSON object")
    assert agent.client.post("/cells", content=b" \n").status_code == 201


@pytest.mark.parametrize("command", ["cat", "status"])
async def test_a_short_cell_shown_on_one_line_has_not_been_read(
    jupyter_api, live_server: LiveServer, command
):
    source = "if True:\n    value = 1\nprint(value)"
    path, _ = await _notebook_with(jupyter_api, "one-line", step=source, other="2")
    agent = CliAgent(live_server, path, actor="newcomer")
    shown = await asyncio.to_thread(agent.run, command, path)
    assert "if True: value = 1 print(value)" in shown.output

    refusal = await asyncio.to_thread(agent.write, "replace", "step")

    assert refusal is not None
    assert source in refusal
    assert _live_texts(live_server, path)["step"] == source
    assert (await asyncio.to_thread(agent.run, command, path, "--full")).exit_code == 0
    assert await asyncio.to_thread(agent.write, "replace", "step") is None


TEMPORARY_STORE = ["--YDocExtension.ystore_class=jupyter_server_ydoc.stores.TempFileYStore"]
PROJECT_STORE = ["--YDocExtension.ystore_class=jupyter_server_ydoc.stores.SQLiteYStore"]
IN_MEMORY_STORE = [*PROJECT_STORE, "--SQLiteYStore.db_path=:memory:"]


@pytest.mark.parametrize(
    ("path", "store_before", "store_after", "history_survives"),
    [
        ("restarted.ipynb", TEMPORARY_STORE, TEMPORARY_STORE, False),
        ("folder/restarted.ipynb", TEMPORARY_STORE, PROJECT_STORE, False),
        ("restarted.ipynb", IN_MEMORY_STORE, IN_MEMORY_STORE, False),
        ("restarted.ipynb", PROJECT_STORE, PROJECT_STORE, True),
    ],
    ids=["temporary", "temporary then project", "in memory", "project"],
)
async def test_a_tab_open_across_a_server_restart_does_not_double_the_cells(
    tmp_path, path, store_before, store_after, history_survives
):
    cell_ids = [f"cell-{number}" for number in range(5)]
    content = notebook_model(*(code_cell(cell_id, "1") for cell_id in cell_ids))["content"]
    (tmp_path / path).parent.mkdir(exist_ok=True)
    (tmp_path / path).write_text(json.dumps(content))
    with _running_server(tmp_path, *store_before) as server:
        async with open_lab_tab(server.base_url, server.token, path) as before:
            assert [cell["id"] for cell in before.notebook.ycells] == cell_ids

    with _running_server(tmp_path, *store_after) as server:
        async with (
            open_lab_tab(server.base_url, server.token, path, earlier=before) as reconnected,
            open_lab_tab(server.base_url, server.token, path) as reloaded,
        ):
            assert [str(cell["source"]) for cell in reloaded.notebook.ycells] == ["1"] * 5
            await reloaded.type_at_end("cell-4", " + 1")
            texts = {**dict.fromkeys(cell_ids, "1"), "cell-4": "1 + 1"}
            await _wait_until_saved(server, path, texts)
            saved = json.loads((tmp_path / path).read_text())["cells"]
            assert [cell["id"] for cell in saved] == cell_ids
            assert reconnected.was_rejected is not history_survives
