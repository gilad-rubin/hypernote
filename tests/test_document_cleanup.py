"""Tests for which shared documents Jupyter's cleanup may drop."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from jupyter_server_nbmodel.execution_stack import NO_RESULT

from hypernote.server.document_cleanup import DocumentInUseError, keep_documents_in_use


def _server_with_one_run():
    results: dict[str, dict] = {"kernel": {}}
    kernels = {"kernel"}
    dropped: list[str] = []

    def put(kernel_id: str, snippet: str, metadata: dict | None = None) -> str:  # noqa: ARG001
        results[kernel_id]["run"] = NO_RESULT
        return "run"

    async def delete_room(*, name=None, room=None) -> None:  # noqa: ANN001, ARG001
        dropped.append(room.room_id)

    stack = SimpleNamespace(put=put, _ExecutionStack__execution_results=results)
    server = SimpleNamespace(delete_room=delete_room)
    keep_documents_in_use(stack, server, kernels)
    stack.put("kernel", "1", {"document_id": "running", "cell_id": "a"})
    return server, results, kernels, dropped


def _room(room_id: str, save: asyncio.Task | None = None) -> SimpleNamespace:
    return SimpleNamespace(room_id=room_id, _saving_document=save)


@pytest.mark.parametrize("ending", ["result", "result fetched", "restart", "kernel shut down"])
async def test_a_document_is_kept_until_its_run_ends(ending):
    server, results, kernels, dropped = _server_with_one_run()
    with pytest.raises(DocumentInUseError):
        await server.delete_room(room=_room("running"))
    await server.delete_room(room=_room("other"))
    assert dropped == ["other"]

    if ending == "result":
        results["kernel"]["run"] = {"status": "ok"}
    elif ending == "result fetched":
        del results["kernel"]["run"]
    elif ending == "restart":
        del results["kernel"]
    else:
        kernels.clear()

    await server.delete_room(room=_room("running"))
    assert dropped == ["other", "running"]


async def test_a_document_is_kept_until_its_save_ends():
    server, _, _, dropped = _server_with_one_run()
    written = asyncio.Event()
    save = asyncio.create_task(written.wait())
    with pytest.raises(DocumentInUseError):
        await server.delete_room(room=_room("saving", save))

    written.set()
    await save

    await server.delete_room(room=_room("saving", save))
    assert dropped == ["saving"]
