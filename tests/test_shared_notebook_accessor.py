"""Tests for Hypernote's shared-document notebook accessor."""

from __future__ import annotations

import contextlib
import hashlib
import json
from types import SimpleNamespace

import nbformat
import pytest
from jupyter_ydoc import YNotebook
from pycrdt import Array, Doc, Map

from hypernote import observation
from hypernote.errors import StaleCellError
from hypernote.execution_orchestrator import SharedNotebookAccessor, WriteGuard
from hypernote.observation import hash_json, hash_text, summarize_output
from tests.helpers import code_cell


class _ContentsWithStaleCell:
    def __init__(self) -> None:
        self.get_calls = 0

    def get(self, notebook_id: str, *, content: bool = True) -> dict:  # noqa: ARG002
        self.get_calls += 1
        return {
            "path": notebook_id,
            "type": "notebook",
            "content": {
                "cells": [
                    {
                        "id": "stale-cell",
                        "cell_type": "code",
                        "source": "print('stale')",
                    }
                ]
            },
        }


@pytest.mark.asyncio
async def test_cell_source_comes_from_shared_document_not_file_fallback(monkeypatch):
    contents = _ContentsWithStaleCell()
    accessor = SharedNotebookAccessor(object(), contents)

    async def ensure_document_room(notebook_id: str) -> str:  # noqa: ARG001
        return "room-id"

    async def get_ycell(notebook_id: str, cell_id: str):  # noqa: ANN202, ARG001
        return None

    monkeypatch.setattr(accessor, "ensure_document_room", ensure_document_room)
    monkeypatch.setattr(accessor, "get_ycell", get_ycell)

    with pytest.raises(ValueError, match="stale-cell"):
        await accessor.get_cell_source("demo.ipynb", "stale-cell")
    assert contents.get_calls == 0


@pytest.mark.asyncio
async def test_move_cell_reorders_shared_cells_without_replacing_document(monkeypatch):
    accessor = SharedNotebookAccessor(object(), object())
    ycells = Doc(
        {
            "cells": Array(
                [
                    Map({"id": "cell-a", "metadata": {}}),
                    Map({"id": "cell-b", "metadata": {}}),
                    Map({"id": "cell-c", "metadata": {}}),
                ]
            )
        }
    )["cells"]

    class FakeDocument:
        def __init__(self) -> None:
            self.ycells = ycells
            self.replaced = False

        def get_cell(self, index: int) -> dict:
            return self.ycells[index].to_py()

        def create_ycell(self, cell: dict) -> Map:
            assert isinstance(cell, dict)
            return Map(cell)

        async def aset(self, model: dict) -> None:  # noqa: ARG002
            self.replaced = True

    document = FakeDocument()
    room = type("Room", (), {"_document": document})()

    async def get_document_room(notebook_id: str):  # noqa: ANN202, ARG001
        return room

    async def save_room(current_room) -> None:  # noqa: ANN001, ARG001
        return None

    async def get_cell(notebook_id: str, cell_id: str) -> dict:  # noqa: ARG001
        return next(cell.to_py() for cell in ycells if cell["id"] == cell_id)

    monkeypatch.setattr(accessor, "get_document_room", get_document_room)
    monkeypatch.setattr(accessor, "_save_room", save_room)
    monkeypatch.setattr(accessor, "get_cell", get_cell)

    moved = await accessor.move_cell("demo.ipynb", "cell-a", after="cell-c")

    assert [cell["id"] for cell in ycells] == ["cell-b", "cell-c", "cell-a"]
    assert [cell["metadata"]["hypernote"]["position_key"] for cell in ycells] == [
        "000000000",
        "000000001",
        "000000002",
    ]
    assert moved["id"] == "cell-a"
    assert document.replaced is False


@pytest.mark.asyncio
async def test_list_cells_summary_bounds_outputs_and_reports_exact_sizes(monkeypatch):
    accessor = SharedNotebookAccessor(object(), object())
    raw_output = {
        "output_type": "display_data",
        "data": {"text/plain": "preview", "text/html": "<b>" + "x" * 1000 + "</b>"},
        "metadata": {},
    }
    cell = {
        "id": "rich-cell",
        "cell_type": "code",
        "source": "display(value)",
        "execution_count": 1,
        "outputs": [raw_output],
        "metadata": {},
    }

    class FakeDocument:
        ycells = [object()]

        def get_cell(self, index: int) -> dict:
            assert index == 0
            return cell

    room = type("Room", (), {"_document": FakeDocument()})()

    async def get_document_room(notebook_id: str):  # noqa: ANN202, ARG001
        return room

    monkeypatch.setattr(accessor, "get_document_room", get_document_room)

    cells = await accessor.list_cells("demo.ipynb", summary=True, max_output_chars=20)

    output = cells[0]["outputs"][0]
    assert "data" not in output
    assert output["text"] == "preview"
    assert output["data_keys"] == ["text/html", "text/plain"]
    assert output["data_sizes"] == {"text/html": 1007, "text/plain": 7}
    assert (
        cells[0]["outputs_hash"]
        == hashlib.sha256(
            json.dumps([raw_output], sort_keys=True, default=str).encode()
        ).hexdigest()
    )
    assert hash_json([raw_output]) == cells[0]["outputs_hash"]


def test_hash_json_matches_the_existing_snapshot_contract():
    value = [
        {
            "z": [1, 2],
            "a": {"non_json": object()},
            "escaped": 'line\nquote"snowman ☃',
        }
    ]

    assert (
        hash_json(value)
        == hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()
    )


def test_hash_json_never_serializes_a_large_string_as_one_chunk():
    value = [{"text/html": "x" * 100_000}]

    chunks = observation._json_chunks(value)

    assert max(map(len, chunks)) <= observation.JSON_STRING_CHUNK_CHARS


def test_rich_output_without_plain_text_uses_a_bounded_descriptor():
    summary = summarize_output(
        {
            "output_type": "display_data",
            "data": {"text/html": "x" * 100_000},
            "metadata": {},
        },
        max_chars=40,
    )

    assert summary["text"] == "<rich output: text/html>"
    assert summary["data_sizes"] == {"text/html": 100_000}


class _ContentsWithoutWrites:
    def get(self, notebook_id: str, *, content: bool = True) -> dict:  # noqa: ARG002
        return {"path": notebook_id, "type": "notebook"}


def _open_notebook(monkeypatch, *cell_ids: str, nbformat_minor: int = 5):
    document = YNotebook()
    document.set(
        {
            "cells": [code_cell(cell_id, f"source of {cell_id}") for cell_id in cell_ids],
            "metadata": {},
            "nbformat": 4,
            "nbformat_minor": nbformat_minor,
        }
    )
    accessor = SharedNotebookAccessor(object(), _ContentsWithoutWrites())

    async def get_document_room(notebook_id: str):  # noqa: ANN202, ARG001
        return SimpleNamespace(_document=document)

    async def save_room(room) -> None:  # noqa: ANN001, ARG001
        return None

    monkeypatch.setattr(accessor, "get_document_room", get_document_room)
    monkeypatch.setattr(accessor, "_save_room", save_room)
    return accessor, document


def _cell_sources(document: YNotebook) -> list[tuple[str, str]]:
    return [(cell["id"], str(cell["source"])) for cell in document.ycells]


@pytest.mark.parametrize("position", [{"after": "typo"}, {"before": "typo"}])
async def test_move_to_a_missing_target_keeps_the_cell(monkeypatch, position):
    accessor, document = _open_notebook(monkeypatch, "a", "b", "c")
    before = _cell_sources(document)

    with pytest.raises(ValueError, match="typo"):
        await accessor.move_cell("demo.ipynb", "b", **position)

    assert _cell_sources(document) == before


@pytest.mark.parametrize("position", [{"after": "b"}, {"before": "b"}])
async def test_move_relative_to_itself_leaves_the_order(monkeypatch, position):
    accessor, document = _open_notebook(monkeypatch, "a", "b", "c")
    before = _cell_sources(document)

    moved = await accessor.move_cell("demo.ipynb", "b", **position)

    assert moved["id"] == "b"
    assert _cell_sources(document) == before


async def test_move_keeps_every_cell_when_the_format_hides_cell_ids(monkeypatch):
    accessor, document = _open_notebook(monkeypatch, "a", "b", "c", nbformat_minor=4)

    with contextlib.suppress(ValueError):
        await accessor.move_cell("demo.ipynb", "a", after="b")

    assert sorted(_cell_sources(document)) == [
        ("a", "source of a"),
        ("b", "source of b"),
        ("c", "source of c"),
    ]


@pytest.mark.parametrize(
    ("cell_id", "position", "expected"),
    [
        ("a", {"after": "c"}, "bcad"),
        ("a", {"before": "c"}, "bacd"),
        ("d", {"after": "a"}, "adbc"),
        ("d", {"before": "a"}, "dabc"),
        ("b", {"after": "a"}, "abcd"),
        ("b", {}, "acdb"),
    ],
)
async def test_move_puts_the_cell_next_to_its_target(monkeypatch, cell_id, position, expected):
    accessor, document = _open_notebook(monkeypatch, "a", "b", "c", "d")

    await accessor.move_cell("demo.ipynb", cell_id, **position)

    assert _cell_sources(document) == [(name, f"source of {name}") for name in expected]


@pytest.mark.parametrize(
    "edit",
    [
        lambda accessor: accessor.replace_cell_source("demo.ipynb", "typo", "new"),
        lambda accessor: accessor.delete_cell("demo.ipynb", "typo"),
        lambda accessor: accessor.clear_outputs("demo.ipynb", "typo"),
        lambda accessor: accessor.insert_cell("demo.ipynb", code_cell("new", ""), after="typo"),
    ],
    ids=["replace", "delete", "clear-outputs", "insert"],
)
async def test_other_edits_with_a_missing_cell_change_nothing(monkeypatch, edit):
    accessor, document = _open_notebook(monkeypatch, "a", "b")
    before = _cell_sources(document)

    with pytest.raises(ValueError, match="typo"):
        await edit(accessor)

    assert _cell_sources(document) == before


@pytest.mark.parametrize("cell_type", ["code", "markdown"])
async def test_insert_refuses_a_cell_id_already_in_use(monkeypatch, cell_type):
    accessor, document = _open_notebook(monkeypatch, "a", "b")
    before = _cell_sources(document)

    with pytest.raises(ValueError, match="'a' already exists"):
        await accessor.insert_cell(
            "demo.ipynb", {**code_cell("a", "new source"), "cell_type": cell_type}
        )

    assert _cell_sources(document) == before


async def test_create_refuses_a_notebook_that_repeats_a_cell_id(monkeypatch):
    accessor, _ = _open_notebook(monkeypatch)
    model = {"content": {"cells": [code_cell("a", "first"), code_cell("a", "second")]}}

    with pytest.raises(ValueError, match="'a' already exists"):
        await accessor.create_notebook("new.ipynb", model)


NON_CODE_TYPES = ["markdown", "raw"]


def _text_cell(cell_id: str, cell_type: str) -> dict:
    return {"id": cell_id, "cell_type": cell_type, "metadata": {}, "source": f"text of {cell_id}"}


def _with_code_fields(cell: dict) -> dict:
    return {**cell, "outputs": [], "execution_count": None}


@pytest.mark.parametrize("cell_type", NON_CODE_TYPES)
async def test_inserted_text_cell_has_no_code_cell_fields(monkeypatch, cell_type):
    accessor, document = _open_notebook(monkeypatch, "code")

    await accessor.insert_cell("demo.ipynb", _with_code_fields(_text_cell("text", cell_type)))

    nbformat.validate(document.get())
    assert [cell["id"] for cell in document.get()["cells"]] == ["code", "text"]


@pytest.mark.parametrize("cell_type", NON_CODE_TYPES)
@pytest.mark.parametrize(
    "edit",
    [
        lambda accessor: accessor.replace_cell_source("demo.ipynb", "text", "new"),
        lambda accessor: accessor.move_cell("demo.ipynb", "text", before="code"),
    ],
    ids=["replace", "move"],
)
async def test_rewriting_a_text_cell_drops_code_cell_fields(monkeypatch, cell_type, edit):
    accessor, document = _open_notebook(monkeypatch, "code")
    document.append_cell(_with_code_fields(_text_cell("text", cell_type)))

    await edit(accessor)

    nbformat.validate(document.get())


async def test_inserted_code_cell_keeps_its_outputs_and_gets_missing_fields(monkeypatch):
    accessor, document = _open_notebook(monkeypatch, "code")
    ran = {
        **code_cell("ran", "1"),
        "execution_count": 3,
        "outputs": [{"output_type": "stream", "name": "stdout", "text": "kept"}],
    }

    await accessor.insert_cell("demo.ipynb", ran)
    await accessor.insert_cell("demo.ipynb", _text_cell("bare", "code"))

    nbformat.validate(document.get())
    cells = {cell["id"]: cell for cell in document.get()["cells"]}
    assert cells["ran"]["outputs"][0]["text"] == "kept"
    assert cells["ran"]["execution_count"] == 3
    assert cells["bare"]["outputs"] == []


@pytest.mark.parametrize("cell_type", NON_CODE_TYPES)
async def test_clear_outputs_refuses_a_text_cell_and_leaves_it_valid(monkeypatch, cell_type):
    accessor, document = _open_notebook(monkeypatch, "code")
    document.append_cell(_text_cell("text", cell_type))
    before = document.get()

    with pytest.raises(ValueError, match=f"'text' is a {cell_type} cell"):
        await accessor.clear_outputs("demo.ipynb", "text")

    assert document.get() == before
    nbformat.validate(document.get())


@pytest.mark.parametrize(
    "edit",
    [
        lambda accessor: accessor.replace_cell_source("demo.ipynb", "a", "print('agent')"),
        lambda accessor: accessor.clear_outputs("demo.ipynb", "a"),
    ],
    ids=["replace", "clear-outputs"],
)
async def test_an_edit_keeps_what_a_person_types_at_the_same_moment(monkeypatch, edit):
    accessor, document = _open_notebook(monkeypatch, "a")
    tab = YNotebook()
    tab.ydoc.apply_update(document.ydoc.get_update())
    before = tab.ydoc.get_state()
    source = tab.ycells[0]["source"]
    source += "# typed"
    keystrokes_on_their_way = tab.ydoc.get_update(before)

    await edit(accessor)
    document.ydoc.apply_update(keystrokes_on_their_way)

    assert "# typed" in str(document.ycells[0]["source"])


GUARDED_WRITES = {
    "replace": lambda accessor, cell_id, guard: accessor.replace_cell_source(
        "demo.ipynb", cell_id, "new", guard=guard
    ),
    "delete": lambda accessor, cell_id, guard: accessor.delete_cell(
        "demo.ipynb", cell_id, guard=guard
    ),
    "move": lambda accessor, cell_id, guard: accessor.move_cell(
        "demo.ipynb", cell_id, after="last", guard=guard
    ),
    "clear-outputs": lambda accessor, cell_id, guard: accessor.clear_outputs(
        "demo.ipynb", cell_id, guard=guard
    ),
}


@pytest.mark.parametrize("write", GUARDED_WRITES.values(), ids=GUARDED_WRITES)
async def test_a_write_by_an_actor_that_read_nothing_passes_only_on_an_empty_cell(
    monkeypatch, write
):
    accessor, document = _open_notebook(monkeypatch, "full", "empty", "last")
    document.ycells[1]["source"].clear()
    before = document.get()

    with pytest.raises(StaleCellError) as refusal:
        await write(accessor, "full", WriteGuard("demo.ipynb", "agent", "full", None))

    assert refusal.value.current_source == "source of full"
    assert document.get() == before
    await write(accessor, "empty", WriteGuard("demo.ipynb", "agent", "empty", None))


@pytest.mark.parametrize("write", GUARDED_WRITES.values(), ids=GUARDED_WRITES)
async def test_the_text_a_write_expects_wins_over_the_last_read_of_its_actor(monkeypatch, write):
    accessor, document = _open_notebook(monkeypatch, "a", "last")
    before = document.get()
    current, outdated = hash_text("source of a"), hash_text("what the agent read")

    for expected in (outdated, ""):
        with pytest.raises(StaleCellError):
            await write(accessor, "a", WriteGuard("demo.ipynb", "agent", "a", current, expected))

    assert document.get() == before
    await write(accessor, "a", WriteGuard("demo.ipynb", "agent", "a", None, current))


async def test_an_emptied_cell_is_refused_to_an_actor_that_read_its_text(monkeypatch):
    accessor, document = _open_notebook(monkeypatch, "a")
    document.ycells[0]["source"].clear()
    guard = WriteGuard("demo.ipynb", "agent", "a", hash_text("source of a"))

    with pytest.raises(StaleCellError):
        await accessor.delete_cell("demo.ipynb", "a", guard=guard)
