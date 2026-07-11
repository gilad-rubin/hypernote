"""Tests for Hypernote's shared-document notebook accessor."""

from __future__ import annotations

import hashlib
import json

import pytest
from pycrdt import Array, Doc, Map

from hypernote import observation
from hypernote.execution_orchestrator import SharedNotebookAccessor
from hypernote.observation import hash_json, summarize_output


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
