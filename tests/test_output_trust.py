"""Tests for which outputs a run on the server makes trusted."""

from __future__ import annotations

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
NEW_OUTPUT = _html_output("<iframe srcdoc='from the kernel'></iframe>")


class _KernelClient:
    allow_stdin = False

    async def execute_interactive(self, code, output_hook, stdin_hook):  # noqa: ANN001, ARG002
        output_hook({"header": {"msg_type": "display_data"}, "content": NEW_OUTPUT})
        return {"content": {"status": "ok", "execution_count": 1}}


@pytest.fixture
def notebook(monkeypatch) -> YNotebook:
    """An untrusted notebook, open on a server where Hypernote has started."""
    monkeypatch.setattr(actions, "_get_ycell", actions._get_ycell)
    monkeypatch.setattr(YNotebook, "_update_cell", YNotebook._update_cell)
    trust_executed_cells()
    cells = [
        {**code_cell(cell_id, "1"), "metadata": {"trusted": False}, "outputs": [SAVED_OUTPUT]}
        for cell_id in ("first", "second")
    ]
    document = YNotebook()
    document.set(notebook_model(*cells)["content"])
    return document


async def _run(notebook: YNotebook, cell_id: str) -> None:
    async def get_document(*, room_id: str, copy: bool) -> YNotebook:  # noqa: ARG001
        return notebook

    await actions._execute_snippet(
        _KernelClient(),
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
