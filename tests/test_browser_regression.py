"""Browser regression tests for Hypernote's single-truth notebook behavior."""

from __future__ import annotations

import json
import time
import urllib.parse

import httpx
import pytest
from click.testing import CliRunner
from playwright.sync_api import sync_playwright

import hypernote
from hypernote.cli.main import cli
from tests.conftest import LiveServer, _free_port, _running_server
from tests.helpers import (
    assert_markers_in_order,
    auth_headers,
    build_lab_url,
    code_cell,
    collect_stream_text,
    create_notebook_sync,
    notebook_model,
    streaming_cell_source,
    unique_notebook_path,
    unique_workspace,
)


@pytest.fixture
def page():
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1440, "height": 960})
        try:
            yield context.new_page()
        finally:
            context.close()
            browser.close()


def test_open_tab_streaming_regression(page, live_server: LiveServer):
    notebook_path = unique_notebook_path("hypernote-browser-open")
    workspace = unique_workspace("open-tab")
    cell_id = "stream-open-tab"
    cell_label = f"hypernote-open-tab-{cell_id}"
    markers = ["open-stream-one", "open-stream-two", "open-stream-final"]

    with httpx.Client(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        create_notebook_sync(
            client,
            notebook_path,
            code_cell("cell-a", "print(41 + 1)"),
        )

    nb = hypernote.connect(
        notebook_path,
        server=live_server.base_url,
        token=live_server.token or None,
    )
    source = streaming_cell_source(
        cell_label=cell_label,
        markers=markers,
        delay_seconds=2.0,
    )

    page.goto(
        build_lab_url(live_server.base_url, notebook_path, workspace, live_server.token),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", timeout=30000)
    _wait_for_cell(page, "print(41 + 1)")
    page.wait_for_timeout(1000)

    inserted = nb.cells.insert_code(source, id=cell_id, after="cell-a")
    cell = _wait_for_cell(page, cell_label)

    job = inserted.run()
    _wait_for_condition(lambda: _job_status(job) in {"running", "succeeded"}, timeout=10)
    _wait_for_condition(lambda: _cell_shows_running_state(cell), timeout=10)

    _wait_for_condition(lambda: markers[0] in _cell_text(cell), timeout=15)
    first_text = _cell_text(cell)
    assert markers[1] not in first_text

    _wait_for_condition(lambda: markers[1] in _cell_text(cell), timeout=15)
    second_text = _cell_text(cell)
    assert markers[0] in second_text

    job.wait(timeout=30)
    _wait_for_condition(lambda: markers[-1] in _cell_text(cell), timeout=15)

    final_text = collect_stream_text(inserted.outputs)
    assert_markers_in_order(final_text, markers)
    for marker in markers:
        assert final_text.count(marker) == 1


@pytest.mark.filterwarnings("ignore::RuntimeWarning")
def test_late_open_streaming_replays_prior_output_without_restart(page, live_server: LiveServer):
    notebook_path = unique_notebook_path("hypernote-browser-late")
    workspace = unique_workspace("late-open")
    cell_id = "stream-late-open"
    cell_label = f"hypernote-late-open-{cell_id}"
    markers = [
        "late-stream-one",
        "late-stream-two",
        "late-stream-three",
        "late-stream-four",
        "late-stream-five",
        "late-stream-six",
        "late-stream-seven",
        "late-stream-eight",
        "late-stream-nine",
        "late-stream-final",
    ]

    with httpx.Client(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        create_notebook_sync(
            client,
            notebook_path,
            code_cell("cell-a", "print(6 * 7)"),
        )

    nb = hypernote.connect(
        notebook_path,
        server=live_server.base_url,
        token=live_server.token or None,
    )
    source = streaming_cell_source(
        cell_label=cell_label,
        markers=markers,
        delay_seconds=4.0,
    )
    inserted = nb.cells.insert_code(source, id=cell_id, after="cell-a")

    job = inserted.run()
    _wait_for_condition(lambda: _job_status(job) in {"running", "succeeded"}, timeout=10)
    _wait_for_condition(
        lambda: markers[0] in collect_stream_text(inserted.outputs),
        timeout=15,
    )
    assert job.id

    page.goto(
        build_lab_url(live_server.base_url, notebook_path, workspace, live_server.token),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", timeout=30000)
    _wait_for_cell(page, "print(6 * 7)")
    assert _job_status(job) == "running", (
        "Lab finished rendering only after the job completed — late-open did not "
        "actually catch mid-run state. The notebook UI was likely blocked on a "
        "kernel-info handshake against a busy main shell."
    )

    cell = _wait_for_cell(page, cell_label)
    _wait_for_condition(lambda: markers[0] in _cell_text(cell), timeout=2.5)
    assert markers[-1] not in _cell_text(cell), (
        "Final marker already in cell at first render — Lab rendered post-completion, "
        "not mid-run."
    )

    job.wait(timeout=60)
    _wait_for_condition(lambda: markers[-1] in _cell_text(cell), timeout=15)

    final_text = collect_stream_text(inserted.outputs)
    assert_markers_in_order(final_text, markers)
    for marker in markers:
        assert final_text.count(marker) == 1


def test_lab_interrupt_button_stops_subshell_routed_cell(page, live_server: LiveServer):
    """Lab's kernel-interrupt action terminates a Hypernote-driven cell.

    Hypernote routes execute_request through an ipykernel subshell so concurrent
    clients (Lab) can talk to the kernel mid-run. The trade-off is that
    process-wide SIGINT does not reach the subshell thread. The Hypernote
    extension overrides Jupyter Server's /api/kernels/{id}/interrupt route to
    raise KeyboardInterrupt in the subshell thread via PyThreadState_SetAsyncExc.

    This test proves that a JupyterLab kernel-interrupt action (the same backend
    as the Stop button) actually stops the cell. We use the I,I keyboard
    shortcut because it dispatches the same `notebook:interrupt-kernel` command
    the toolbar button does, and is reliable across Lab versions.
    """
    notebook_path = unique_notebook_path("hypernote-browser-interrupt")
    workspace = unique_workspace("interrupt")
    cell_id = "long-interrupt"
    cell_label = f"hypernote-interrupt-{cell_id}"

    with httpx.Client(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        create_notebook_sync(
            client,
            notebook_path,
            code_cell("cell-a", "print(1)"),
        )

    nb = hypernote.connect(
        notebook_path,
        server=live_server.base_url,
        token=live_server.token or None,
    )
    # 60s of streaming; we only need it long enough that the cell is
    # mid-execute when the interrupt arrives.
    source = streaming_cell_source(
        cell_label=cell_label,
        markers=[f"int-tick-{i}" for i in range(60)] + ["int-final"],
        delay_seconds=1.0,
    )
    inserted = nb.cells.insert_code(source, id=cell_id, after="cell-a")

    job = inserted.run()
    _wait_for_condition(lambda: _job_status(job) in {"running", "succeeded"}, timeout=10)

    page.goto(
        build_lab_url(live_server.base_url, notebook_path, workspace, live_server.token),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)
    cell = _wait_for_cell(page, cell_label)
    _wait_for_condition(lambda: "int-tick-2" in _cell_text(cell), timeout=20)
    assert _job_status(job) == "running", (
        "job already finished before interrupt could be tested"
    )

    # Dispatch Lab's kernel-interrupt command via the I,I keyboard shortcut.
    # Equivalent to clicking the Stop button: both call
    # `notebook:interrupt-kernel`, which posts to /api/kernels/{id}/interrupt —
    # the route Hypernote overrides.
    cell.click()
    page.keyboard.press("Escape")
    page.keyboard.press("KeyI")
    page.keyboard.press("KeyI")

    # Job should transition out of "running" within a couple of seconds.
    _wait_for_condition(
        lambda: _job_status(job) in {"interrupted", "failed", "succeeded"},
        timeout=5,
    )
    assert _job_status(job) == "interrupted", "interrupt did not stop the cell"

    # Cell content should reflect KeyboardInterrupt.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        if "KeyboardInterrupt" in _cell_text(cell):
            break
        time.sleep(0.2)
    else:
        raise AssertionError(
            "cell did not show KeyboardInterrupt after job entered 'interrupted'"
        )


def test_lab_interrupt_button_stops_a_persons_cell_after_hypernote_ran(
    page, live_server: LiveServer
):
    notebook_path = unique_notebook_path("hypernote-browser-person-interrupt")
    workspace = unique_workspace("person-interrupt")
    persons_source = streaming_cell_source(
        cell_label="persons-own-cell",
        markers=[f"person-tick-{i}" for i in range(30)],
        delay_seconds=1.0,
    )
    with httpx.Client(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        create_notebook_sync(
            client,
            notebook_path,
            code_cell("cell-a", "print('hypernote-cell')"),
            code_cell("cell-b", persons_source),
        )
    nb = hypernote.connect(
        notebook_path,
        server=live_server.base_url,
        token=live_server.token or None,
    )
    assert nb.cells["cell-a"].run().wait(timeout=30).status.value == "succeeded"

    page.goto(
        build_lab_url(live_server.base_url, notebook_path, workspace, live_server.token),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)
    cell = _wait_for_cell(page, "persons-own-cell")
    cell.locator(".cm-content").click()
    page.keyboard.press("Control+Enter")
    _wait_for_condition(lambda: "person-tick-1" in _cell_text(cell), timeout=20)

    page.keyboard.press("KeyI")
    page.keyboard.press("KeyI")

    _wait_for_condition(lambda: "KeyboardInterrupt" in _cell_text(cell), timeout=5)
    assert nb.cells["cell-a"].run().wait(timeout=15).status.value == "succeeded"


def test_open_tab_on_a_notebook_older_than_cell_ids_follows_hypernote(
    page, live_server: LiveServer
):
    notebook_path = unique_notebook_path("hypernote-browser-old-format")
    model = notebook_model(
        code_cell("", "print('first', 6 * 7)"), code_cell("", "print('second', 6 * 8)")
    )["content"]
    for cell in model["cells"]:
        del cell["id"]
    model["nbformat_minor"] = 4
    (live_server.root_dir / notebook_path).write_text(json.dumps(model))
    page.goto(
        build_lab_url(
            live_server.base_url, notebook_path, unique_workspace("old-format"), live_server.token
        ),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)
    first = _wait_for_cell(page, "print('first'")
    second = _wait_for_cell(page, "print('second'")
    nb = hypernote.connect(notebook_path, server=live_server.base_url, token=live_server.token)

    first_id, _ = [cell.id for cell in nb.status().cells]
    assert nb.run(first_id).wait(timeout=30).status.value == "succeeded"
    _wait_for_condition(lambda: "first 42" in _cell_text(first), timeout=10)

    second.locator(".cm-content").click()
    page.keyboard.press("Control+Enter")
    _wait_for_condition(lambda: "second 48" in _cell_text(second), timeout=20)
    assert "second 48" in collect_stream_text(nb.status(full=True).cells[1].outputs)
    assert page.locator(".jp-Notebook .jp-CodeCell").count() == 2


def test_lab_restart_button_lets_subsequent_cells_run(page, live_server: LiveServer):
    """A POST to /api/kernels/{id}/restart (Lab's Restart button) cleans up
    Hypernote's subshell state and nbmodel's stale kernel client, so the
    next execute succeeds rather than hanging on a dead worker.

    Lab restart bypasses the autorestarter callbacks; without the
    `KernelRestartInterceptHandler` override the test would either time
    out (worker stuck on dead channels) or fail with a stale subshell_id.
    """
    notebook_path = unique_notebook_path("hypernote-browser-restart")
    workspace = unique_workspace("restart")

    with httpx.Client(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        create_notebook_sync(
            client,
            notebook_path,
            code_cell("cell-a", "x = 42; print('first')"),
        )

    nb = hypernote.connect(
        notebook_path,
        server=live_server.base_url,
        token=live_server.token or None,
    )

    # 1. Run a cell so the runtime, kernel, subshell, and nbmodel client are
    #    all warmed up.
    first_job = nb.cells["cell-a"].run()
    first_job.wait(timeout=30)
    assert first_job.refresh().status.value == "succeeded"

    # 2. Open Lab so we have a real client attached to the YDoc — restart
    #    in real life is initiated from a connected Lab tab.
    page.goto(
        build_lab_url(live_server.base_url, notebook_path, workspace, live_server.token),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)
    _wait_for_cell(page, "x = 42")

    # 3. Trigger the same route Lab's Restart button hits. Done over HTTP
    #    rather than the keyboard shortcut so the assertion is precise about
    #    which path is exercised. URL-encode notebook_path so a unique-id
    #    value containing slashes or other reserved characters does not
    #    split the path into segments.
    encoded_notebook = urllib.parse.quote(notebook_path, safe="")
    runtime_status = httpx.get(
        f"{live_server.base_url}/hypernote/api/notebooks/{encoded_notebook}/runtime",
        headers=auth_headers(live_server.token),
    ).json()
    kernel_id = runtime_status["kernel_id"]
    restart_resp = httpx.post(
        f"{live_server.base_url}/api/kernels/{kernel_id}/restart",
        headers=auth_headers(live_server.token),
        timeout=30,
    )
    assert restart_resp.status_code == 200, restart_resp.text

    # 4. The decisive step — insert a NEW cell and run it. If restart
    #    cleanup did not happen, this hangs because nbmodel's worker is
    #    stuck on the previous (now-dead) kernel client.
    second = nb.cells.insert_code("print('after-restart')", id="cell-b", after="cell-a")
    second_job = second.run()
    second_job.wait(timeout=30)
    assert second_job.refresh().status.value == "succeeded"

    chunks = []
    for output in second.outputs:
        if output.get("output_type") != "stream":
            continue
        text = output.get("text", "")
        chunks.append(text if isinstance(text, str) else "".join(text))
    assert "after-restart" in "".join(chunks)


LONG_RUN_MARKERS = ["long-run-1", "long-run-2", "long-run-3", "long-run-4"]


def _open_notebook_with_a_long_cell(page, server: LiveServer, *more_cells: dict) -> str:
    notebook_path = unique_notebook_path("hypernote-browser-closed-tab")
    long_source = streaming_cell_source(
        cell_label="outlives-its-tab", markers=LONG_RUN_MARKERS, delay_seconds=2.0
    )
    with httpx.Client(
        base_url=server.base_url, headers=auth_headers(server.token), timeout=30
    ) as client:
        create_notebook_sync(client, notebook_path, code_cell("long", long_source), *more_cells)
    page.goto(
        build_lab_url(
            server.base_url, notebook_path, unique_workspace("closed-tab"), server.token
        ),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)
    _wait_for_cell(page, "outlives-its-tab")
    return notebook_path


def _exec(server: LiveServer, notebook_path: str, *options: str) -> dict:
    result = CliRunner().invoke(
        cli,
        ["--server", server.base_url, "--token", server.token]
        + ["exec", notebook_path, "long", "--json", *options],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)


def _saved_cell(server: LiveServer, notebook_path: str, index: int) -> dict:
    deadline = time.monotonic() + 5
    while True:
        try:
            return json.loads((server.root_dir / notebook_path).read_text())["cells"][index]
        except json.JSONDecodeError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.05)


def _saved_text(server: LiveServer, notebook_path: str, index: int) -> str:
    outputs = _saved_cell(server, notebook_path, index)["outputs"]
    return "".join("".join(output["text"]) for output in outputs)


def _document_was_dropped(server: LiveServer, notebook_path: str) -> bool:
    log = (server.root_dir / "jupyter.log").read_text(errors="ignore")
    return any("Deleting file" in line and notebook_path in line for line in log.splitlines())


@pytest.mark.parametrize("tab_closes", ["during the run", "before the run"])
def test_exec_keeps_its_output_after_the_last_tab_closes(
    page, quick_cleanup_server: LiveServer, tab_closes
):
    server = quick_cleanup_server
    notebook_path = _open_notebook_with_a_long_cell(page, server)

    if tab_closes == "before the run":
        page.close()
        _exec(server, notebook_path)
    else:
        job_id = _exec(server, notebook_path, "--no-wait")["job"]["id"]
        cell = _wait_for_cell(page, "outlives-its-tab")
        _wait_for_condition(lambda: LONG_RUN_MARKERS[0] in _cell_text(cell), timeout=20)
        page.close()
        with httpx.Client(
            base_url=server.base_url, headers=auth_headers(server.token), timeout=30
        ) as client:
            _wait_for_condition(
                lambda: client.get(f"/hypernote/api/jobs/{job_id}").json()["status"]
                == "succeeded",
                timeout=30,
            )

    assert_markers_in_order(_saved_text(server, notebook_path, 0), LONG_RUN_MARKERS)
    assert _saved_cell(server, notebook_path, 0)["execution_count"] == 1
    _wait_for_condition(lambda: _document_was_dropped(server, notebook_path), timeout=10)


def test_a_persons_cells_keep_their_output_after_the_last_tab_closes(
    page, quick_cleanup_server: LiveServer
):
    server = quick_cleanup_server
    notebook_path = _open_notebook_with_a_long_cell(
        page,
        server,
        code_cell("queued", "print('queued-cell', 6 * 7)"),
        code_cell("warm-up", "1"),
    )
    nb = hypernote.connect(notebook_path, server=server.base_url, token=server.token)
    assert nb.cells["warm-up"].run().wait(timeout=30).status.value == "succeeded"
    cell = _wait_for_cell(page, "outlives-its-tab")
    cell.locator(".cm-content").click()
    page.keyboard.press("Shift+Enter")
    page.keyboard.press("Shift+Enter")
    _wait_for_condition(
        lambda: LONG_RUN_MARKERS[0] in _saved_text(server, notebook_path, 0), timeout=20
    )
    page.close()

    _wait_for_condition(
        lambda: "queued-cell 42" in _saved_text(server, notebook_path, 1), timeout=20
    )
    assert_markers_in_order(_saved_text(server, notebook_path, 0), LONG_RUN_MARKERS)
    _wait_for_condition(lambda: _document_was_dropped(server, notebook_path), timeout=10)


def test_an_unused_document_is_dropped_after_the_last_tab_closes(
    page, quick_cleanup_server: LiveServer
):
    notebook_path = _open_notebook_with_a_long_cell(page, quick_cleanup_server)
    assert not _document_was_dropped(quick_cleanup_server, notebook_path)
    page.close()
    _wait_for_condition(
        lambda: _document_was_dropped(quick_cleanup_server, notebook_path), timeout=10
    )


SAVED_HTML = (
    "<b>saved-output</b><iframe srcdoc='<p>saved</p>'></iframe>"
    "<script>window.savedScriptRan = true</script>"
)
IFRAME_SOURCE = """\
from IPython.display import HTML
runs = globals().get("runs", 0) + 1
HTML(f"<b>graph-output-{runs}</b><iframe srcdoc='<p>graph</p>'></iframe>")"""
SCRIPT_SOURCE = """\
from IPython.display import HTML
HTML(
    "<b id='target'>script-output</b><script>"
    "document.getElementById('target').textContent = 'drawn-by-script'</script>"
)"""


def _cell_with_saved_output(cell_id: str, source: str) -> dict:
    """A cell whose file asks for the trust that only Jupyter's signature gives."""
    output = {"output_type": "display_data", "metadata": {}, "data": {"text/html": SAVED_HTML}}
    return {**code_cell(cell_id, source), "metadata": {"trusted": True}, "outputs": [output]}


def _write_notebook(server: LiveServer, notebook_path: str, *cells: dict) -> None:
    """Write the file past Jupyter, which therefore never signed it."""
    content = notebook_model(*cells)["content"]
    (server.root_dir / notebook_path).write_text(json.dumps(content))


def _open_notebook(page, server: LiveServer, notebook_path: str) -> None:
    page.goto(
        build_lab_url(
            server.base_url, notebook_path, unique_workspace("trust"), server.token
        ),
        wait_until="domcontentloaded",
    )
    page.wait_for_selector(".jp-Notebook", state="visible", timeout=30000)


def _connect(server: LiveServer, notebook_path: str) -> hypernote.Notebook:
    return hypernote.connect(notebook_path, server=server.base_url, token=server.token)


def _reopen_from_its_file(page, server: LiveServer, notebook_path: str):
    """Open the notebook in a new browser, after Jupyter has dropped its document."""
    browser = page.context.browser
    page.close()
    _wait_for_condition(lambda: _document_was_dropped(server, notebook_path), timeout=15)
    reopened = browser.new_context(viewport={"width": 1440, "height": 960}).new_page()
    _open_notebook(reopened, server, notebook_path)
    return reopened


def _wait_for_output(page, text: str):
    output = page.locator(".jp-OutputArea-output").filter(has_text=text).first
    output.wait_for(timeout=30000)
    return output


def _assert_saved_output_is_inert(page) -> None:
    assert _wait_for_output(page, "saved-output").locator("iframe").count() == 0
    assert not page.evaluate("window.savedScriptRan")


@pytest.mark.parametrize("runner", ["agent", "person"])
def test_an_executed_cell_shows_its_interactive_output(
    page, quick_cleanup_server: LiveServer, runner
):
    server = quick_cleanup_server
    notebook_path = unique_notebook_path("hypernote-browser-trust")
    _write_notebook(
        server,
        notebook_path,
        _cell_with_saved_output("graph", IFRAME_SOURCE),
        code_cell("warm-up", "'warmed-up'"),
    )
    _open_notebook(page, server, notebook_path)
    nb = _connect(server, notebook_path)
    nb.cells.insert_code(SCRIPT_SOURCE, id="script", after="graph")
    _wait_for_cell(page, "drawn-by-script")
    nb.cells["warm-up"].run().wait(timeout=30)
    _wait_for_output(page, "warmed-up")
    _assert_saved_output_is_inert(page)

    if runner == "agent":
        nb.cells["graph"].run().wait(timeout=30)
        nb.cells["script"].run().wait(timeout=30)
    else:
        page.locator(".jp-CodeCell").first.locator(".cm-content").click()
        page.keyboard.press("Shift+Enter")
        page.keyboard.press("Shift+Enter")

    assert _wait_for_output(page, "graph-output-1").locator("iframe").count() == 1
    _wait_for_output(page, "drawn-by-script")
    assert not page.evaluate("window.savedScriptRan")

    reopened = _reopen_from_its_file(page, server, notebook_path)
    assert _wait_for_output(reopened, "graph-output-1").locator("iframe").count() == 1
    _wait_for_output(reopened, "drawn-by-script")

    nb.cells["graph"].run().wait(timeout=30)
    assert _wait_for_output(reopened, "graph-output-2").locator("iframe").count() == 1


def test_saved_output_stays_untrusted_when_another_cell_runs(
    page, quick_cleanup_server: LiveServer
):
    server = quick_cleanup_server
    notebook_path = unique_notebook_path("hypernote-browser-untrusted")
    _write_notebook(
        server,
        notebook_path,
        _cell_with_saved_output("saved", "1"),
        code_cell("graph", IFRAME_SOURCE),
    )
    _open_notebook(page, server, notebook_path)
    _assert_saved_output_is_inert(page)

    nb = _connect(server, notebook_path)
    nb.cells["graph"].run().wait(timeout=30)
    _wait_for_output(page, "graph-output-1")
    _assert_saved_output_is_inert(page)

    _assert_saved_output_is_inert(_reopen_from_its_file(page, server, notebook_path))


def test_output_written_to_the_file_outside_jupyter_is_untrusted_in_an_open_tab(
    page, live_server: LiveServer
):
    notebook_path = unique_notebook_path("hypernote-browser-outside")
    _write_notebook(live_server, notebook_path, code_cell("graph", IFRAME_SOURCE))
    _open_notebook(page, live_server, notebook_path)
    nb = _connect(live_server, notebook_path)
    nb.cells["graph"].run().wait(timeout=30)
    _wait_for_output(page, "graph-output-1")

    _write_notebook(live_server, notebook_path, _cell_with_saved_output("graph", IFRAME_SOURCE))

    _assert_saved_output_is_inert(page)
    assert [output["data"]["text/html"] for output in nb.cells["graph"].outputs] == [SAVED_HTML]


def test_trusting_a_notebook_in_one_tab_leaves_its_output_as_it_is(
    page, live_server: LiveServer
):
    notebook_path = unique_notebook_path("hypernote-browser-tabs")
    _write_notebook(live_server, notebook_path, _cell_with_saved_output("saved", "1"))
    other_tabs = [page.context.new_page() for _ in range(2)]
    for tab in (page, *other_tabs):
        _open_notebook(tab, live_server, notebook_path)
        _assert_saved_output_is_inert(tab)

    page.bring_to_front()
    page.keyboard.press("Control+Shift+C")
    page.locator(".lm-CommandPalette-input").fill("Trust Notebook")
    page.keyboard.press("Enter")
    page.locator(".jp-Dialog .jp-mod-accept").click()
    _wait_for_condition(lambda: page.evaluate("window.savedScriptRan"), timeout=10)
    page.wait_for_timeout(2000)

    saved = _connect(live_server, notebook_path).cells["saved"].outputs
    assert [output["data"]["text/html"] for output in saved] == [SAVED_HTML]


def test_an_agent_cannot_overwrite_what_a_person_typed_in_a_tab(page, live_server: LiveServer):
    notebook_path = unique_notebook_path("hypernote-browser-stale-write")
    _write_notebook(live_server, notebook_path, code_cell("other", "'other'"))
    _open_notebook(page, live_server, notebook_path)

    def agent(*arguments: str):
        server = ["--server", live_server.base_url, "--token", live_server.token]
        return CliRunner().invoke(cli, [*server, *arguments])

    inserted = agent("ix", notebook_path, "-s", "step = 1", "--brief")
    (cell_id,) = json.loads(inserted.output)["cell_ids"]
    _wait_for_cell(page, "step = 1")
    cell = page.locator(".jp-CodeCell").nth(1)
    cell.locator(".cm-content").click()
    page.keyboard.press("Control+End")
    page.keyboard.type("  # my note")
    noted = "step = 1  # my note"
    _wait_for_condition(lambda: _saved_source(live_server, notebook_path, 1) == noted, timeout=15)

    refused = agent("edit", "replace", notebook_path, cell_id, "-s", "step = 2")

    page.wait_for_timeout(1500)
    assert noted in _cell_text(cell)
    assert _saved_source(live_server, notebook_path, 1) == noted
    assert refused.exit_code == 1
    assert noted in refused.output

    assert noted in agent("cat", notebook_path, "--cell", cell_id, "--full").output
    merged = agent("edit", "replace", notebook_path, cell_id, "-s", "step = 2  # my note")
    assert merged.exit_code == 0, merged.output
    _wait_for_condition(lambda: "step = 2  # my note" in _cell_text(cell), timeout=10)
    page.keyboard.press("Control+End")
    page.keyboard.type(", kept")
    _wait_for_condition(
        lambda: _saved_source(live_server, notebook_path, 1) == "step = 2  # my note, kept",
        timeout=15,
    )


def test_tabs_open_across_a_server_restart_do_not_double_the_cells(page, tmp_path):
    notebook_path = "restarted.ipynb"
    cell_ids = [f"cell-{number}" for number in range(5)]
    cells = [code_cell(cell_id, f"{number} * 11") for number, cell_id in enumerate(cell_ids)]
    tabs = [page, page.context.new_page()]
    port = _free_port()
    with _running_server(tmp_path, port=port, token="same-address") as server:
        _write_notebook(server, notebook_path, *cells)
        for tab in tabs:
            _open_notebook(tab, server, notebook_path)
            _wait_for_cell(tab, "4 * 11")

    with _running_server(tmp_path, port=port, token="same-address") as server:
        for tab in tabs:
            _wait_for_condition(
                lambda: _asks_to_reload(tab) or _cell_count(tab) != 5, timeout=60
            )
            assert _cell_count(tab) == 5
            tab.locator(".jp-Dialog").get_by_role("button", name="Reload").click()
            _wait_for_cell(tab, "4 * 11")

        cell = tabs[-1].locator(".jp-CodeCell").nth(4)
        cell.locator(".cm-content").click()
        tabs[-1].keyboard.press("Control+End")
        tabs[-1].keyboard.type(" + 1")
        tabs[-1].keyboard.press("Control+Enter")
        _wait_for_condition(
            lambda: _saved_source(server, notebook_path, 4) == "4 * 11 + 1"
            and _saved_cell(server, notebook_path, 4)["outputs"],
            timeout=30,
        )
        for tab in tabs:
            _wait_for_output(tab, "45")
            assert _cell_count(tab) == 5
        saved = json.loads((tmp_path / notebook_path).read_text())["cells"]
        assert [saved_cell["id"] for saved_cell in saved] == cell_ids


def _asks_to_reload(page) -> bool:
    """Look for the question, which waits behind JupyterLab's own connection error."""
    connection_error = page.locator(".jp-Dialog").filter(has_text="Server Connection Error")
    if connection_error.count():
        connection_error.get_by_role("button", name="Close", exact=True).click()
    return page.locator(".jp-Dialog").filter(has_text="Session expired").count() > 0


def _cell_count(page) -> int:
    return page.locator(".jp-Notebook .jp-CodeCell").count()


def _saved_source(server: LiveServer, notebook_path: str, index: int) -> str:
    return "".join(_saved_cell(server, notebook_path, index)["source"])


def _wait_for_cell(page, cell_label: str):
    locator = page.locator(".jp-CodeCell").filter(has_text=cell_label).last
    locator.wait_for(timeout=30000)
    return locator


def _cell_text(cell) -> str:
    return cell.text_content() or ""


def _cell_shows_running_state(cell) -> bool:
    payload = cell.evaluate(
        """
        (node) => {
          const prompt = node.querySelector('.jp-InputPrompt')?.textContent || '';
          return {
            prompt,
            classes: Array.from(node.classList),
            ariaBusy: node.getAttribute('aria-busy') || '',
          };
        }
        """
    )
    prompt = payload["prompt"]
    classes = " ".join(payload["classes"]).lower()
    return (
        "*" in prompt
        or "running" in classes
        or "execut" in classes
        or payload["ariaBusy"].lower() == "true"
    )


def _job_status(job: hypernote.Job) -> str:
    return job.refresh().status.value


def _wait_for_condition(callback, *, timeout: float, interval: float = 0.2) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if callback():
            return
        time.sleep(interval)
    raise TimeoutError("Timed out waiting for browser regression condition")
