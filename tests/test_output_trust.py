"""Tests for which outputs a run on the server makes trusted."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace

import pytest
from jupyter_server.services.contents.filemanager import AsyncFileContentsManager
from jupyter_server_nbmodel import actions
from jupyter_ydoc import YNotebook
from nbformat.sign import NotebookNotary

from hypernote.server.output_trust import trust_executed_cells
from tests.helpers import code_cell, notebook_model


def _html_output(html: str) -> dict:
    return {"output_type": "display_data", "metadata": {}, "data": {"text/html": html}}


SAVED_OUTPUT = _html_output("<script>fromTheFile()</script>")
SAVED_TEXT = {"output_type": "stream", "name": "stdout", "text": "from the file"}
NEW_OUTPUT = _html_output("<iframe srcdoc='from the kernel'></iframe>")


class _KernelClient:
    allow_stdin = False

    def __init__(self, between_outputs: Callable[[], None] | None = None) -> None:
        self._between_outputs = between_outputs

    async def execute_interactive(self, code, output_hook, stdin_hook):  # noqa: ANN001, ARG002
        message = {"header": {"msg_type": "display_data"}, "content": NEW_OUTPUT}
        output_hook(message)
        if self._between_outputs is not None:
            self._between_outputs()
            output_hook(message)
        return {"content": {"status": "ok", "execution_count": 1}}


@pytest.fixture
def unfinished_runs() -> set[str]:
    """The ids of the cells that the server has an unfinished run for."""
    return set()


@pytest.fixture
def notebook(monkeypatch, unfinished_runs) -> YNotebook:
    """An untrusted notebook, open on a server where Hypernote has started."""
    monkeypatch.setattr(actions, "_get_ycell", actions._get_ycell)
    monkeypatch.setattr(YNotebook, "_update_cell", YNotebook._update_cell)
    trust_executed_cells(lambda _, cell_id: cell_id in unfinished_runs)
    cells = [
        {**code_cell(cell_id, "1"), "metadata": {"trusted": False}, "outputs": [SAVED_OUTPUT]}
        for cell_id in ("first", "second")
    ]
    document = YNotebook()
    document.set(notebook_model(*cells)["content"])
    return document


async def _run(
    notebook: YNotebook, cell_id: str, between_outputs: Callable[[], None] | None = None
) -> None:
    async def get_document(*, room_id: str, copy: bool) -> YNotebook:  # noqa: ARG001
        return notebook

    await actions._execute_snippet(
        _KernelClient(between_outputs),
        SimpleNamespace(get_document=get_document),
        "1",
        {"document_id": "document", "cell_id": cell_id},
        None,
    )


async def test_a_run_trusts_its_own_cell_and_no_other(notebook):
    await _run(notebook, "second")

    first, second = notebook.get()["cells"]
    assert (first["metadata"]["trusted"], first["outputs"]) == (False, [SAVED_OUTPUT])
    assert (second["metadata"]["trusted"], second["outputs"]) == (True, [NEW_OUTPUT])


async def test_an_open_tab_never_sees_a_saved_output_as_trusted(notebook):
    tab = YNotebook()
    tab.ydoc.apply_update(notebook.ydoc.get_update())
    seen = []

    def receive(event) -> None:  # noqa: ANN001
        tab.ydoc.apply_update(event.update)
        cell = tab.get_cell(0)
        seen.append((cell["metadata"]["trusted"], cell["outputs"]))

    subscription = notebook.ydoc.observe(receive)
    await _run(notebook, "first")
    notebook.ydoc.unobserve(subscription)

    assert (True, [SAVED_OUTPUT]) not in seen
    assert (True, [NEW_OUTPUT]) in seen


async def test_a_reopened_notebook_is_trusted_once_every_saved_output_was_replaced(
    notebook, tmp_path
):
    contents = AsyncFileContentsManager(root_dir=str(tmp_path))
    contents.notary = NotebookNotary(db_file=":memory:", secret=b"secret")

    async def trust_after_reopening() -> list[bool]:
        model = {"type": "notebook", "format": "json", "content": notebook.get()}
        await contents.save(model, "notebook.ipynb")
        reopened = await contents.get("notebook.ipynb")
        return [cell["metadata"]["trusted"] for cell in reopened["content"]["cells"]]

    await _run(notebook, "first")
    assert await trust_after_reopening() == [False, False]

    await _run(notebook, "second")
    assert await trust_after_reopening() == [True, True]


@pytest.mark.parametrize(("trusted", "rebuilt"), [(False, True), (True, False)])
async def test_an_open_tab_rebuilds_a_cell_whose_file_lost_its_trust(notebook, trusted, rebuilt):
    await _run(notebook, "first")
    content = notebook.get()
    content["cells"][0].update(outputs=[SAVED_OUTPUT], metadata={"trusted": trusted})
    changes = []
    subscription = notebook.ycells.observe(lambda event: changes.extend(event.delta))

    notebook.set(content)
    notebook.ycells.unobserve(subscription)

    assert any("insert" in change for change in changes) is rebuilt
    assert notebook.get()["cells"] == content["cells"]


@pytest.mark.parametrize(
    "running_cell_in_file",
    [
        {},
        {"outputs": []},
        {"outputs": [SAVED_OUTPUT]},
        {"outputs": [SAVED_TEXT]},
        {"outputs": [SAVED_OUTPUT], "metadata": {"trusted": True}},
        {"execution_count": 7, "execution_state": "idle"},
        {"cell_type": "markdown"},
    ],
    ids=["other-cell", "cleared", "html", "stream", "signed", "idle", "markdown"],
)
async def test_a_run_keeps_its_cell_when_the_file_changes(
    notebook, unfinished_runs, running_cell_in_file
):
    unfinished_runs.add("first")

    def change_file_twice() -> None:
        for source in ("2", "3"):
            content = notebook.get()
            for cell in content["cells"]:
                cell.update(source=source, metadata={"trusted": False, "tags": [source]})
            content["cells"][0].update(running_cell_in_file)
            notebook.set(content)

    await _run(notebook, "first", change_file_twice)

    first, second = notebook.get()["cells"]
    assert first["cell_type"] == "code"
    assert first["outputs"] == [NEW_OUTPUT, NEW_OUTPUT]
    assert first["execution_count"] == 1
    assert first["metadata"]["trusted"] is True
    assert (first["source"], second["source"]) == ("3", "3")
    assert (second["metadata"]["trusted"], second["outputs"]) == (False, [SAVED_OUTPUT])


async def test_a_file_that_claims_a_queued_cell_runs_gains_no_trust(notebook, unfinished_runs):
    unfinished_runs.update(["first", "second"])
    for source in ("2", "3"):
        content = notebook.get()
        for cell in content["cells"]:
            cell.update(source=source, execution_state="running")
        notebook.set(content)

    assert notebook.ycells[0]["execution_state"] == "running"
    for cell in notebook.get()["cells"]:
        assert (cell["metadata"]["trusted"], cell["outputs"]) == (False, [SAVED_OUTPUT])


@pytest.mark.parametrize(
    ("execution_state", "unfinished"),
    [("running", []), ("idle", ["first"])],
    ids=["kernel-died", "queued-again"],
)
async def test_a_cell_that_no_run_writes_to_takes_the_outputs_of_its_file(
    notebook, unfinished_runs, execution_state, unfinished
):
    await _run(notebook, "first")
    notebook.ycells[0]["execution_state"] = execution_state
    unfinished_runs.update(unfinished)
    content = notebook.get()
    content["cells"][0].update(outputs=[SAVED_OUTPUT], metadata={"trusted": False})

    notebook.set(content)

    assert notebook.get()["cells"] == content["cells"]


@pytest.mark.parametrize("metadata", [{}, {"metadata": None}], ids=["missing", "null"])
async def test_a_file_whose_cell_has_no_metadata_still_loads_and_runs(notebook, metadata):
    await _run(notebook, "first")
    for source in ("2", "3"):
        content = notebook.get()
        for cell in content["cells"]:
            cell.pop("metadata", None)
            cell.update(metadata, source=source)
        notebook.set(content)

    await _run(notebook, "second")

    first, second = notebook.get()["cells"]
    assert (first["source"], second["source"]) == ("3", "3")
    assert not (first.get("metadata") or {}).get("trusted", False)
    assert (second["metadata"]["trusted"], second["outputs"]) == (True, [NEW_OUTPUT])


@pytest.mark.parametrize(
    ("owner", "name"), [(YNotebook, "_update_cell"), (actions, "_get_ycell")]
)
@pytest.mark.parametrize("changed", [lambda before, after: True, None], ids=["changed", "gone"])
def test_a_changed_private_method_is_refused_at_startup(
    notebook, monkeypatch, owner, name, changed
):
    monkeypatch.setattr(owner, name, changed)

    with pytest.raises(RuntimeError, match=name):
        trust_executed_cells(lambda *_: False)
