"""Keep Jupyter from dropping a shared document that a run still writes to.

Why the check sits where it does: ``dev/current-architecture.md``."""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Awaitable, Callable
from typing import Any

from jupyter_server_nbmodel.execution_stack import NO_RESULT
from jupyter_server_ydoc.handlers import YDocWebSocketHandler

RETRY_SECONDS = 1.0


class DocumentInUseError(RuntimeError):
    """Raised instead of dropping a document that a run or a save still needs."""


def keep_documents_in_use(
    execution_stack: Any, websocket_server: Any, kernel_manager: Any
) -> Callable[[Any, str], bool]:
    """Refuse to drop a document while it has an unfinished run or an unfinished save.

    Returns the check for whether a notebook's cell has an unfinished run."""
    put = execution_stack.put
    delete_room = websocket_server.delete_room
    requests: dict[str, tuple[str, str, str | None]] = {}

    def forget_finished_requests() -> None:
        results = execution_stack._ExecutionStack__execution_results
        for uid, (kernel_id, _, _) in list(requests.items()):
            pending = results.get(kernel_id, {}).get(uid) is NO_RESULT
            if not pending or kernel_id not in kernel_manager:
                del requests[uid]

    def put_and_track(kernel_id: str, snippet: str, metadata: dict | None = None) -> str:
        uid = put(kernel_id, snippet, metadata)
        forget_finished_requests()
        metadata = metadata or {}
        document_id = metadata.get("document_id")
        if document_id is not None:
            requests[uid] = (kernel_id, document_id, metadata.get("cell_id"))
        return uid

    def has_unfinished_run(notebook: Any, cell_id: str) -> bool:
        forget_finished_requests()
        return any(
            run_cell_id == cell_id
            and getattr(websocket_server.rooms.get(document_id), "_document", None) is notebook
            for _, document_id, run_cell_id in requests.values()
        )

    async def delete_unused_room(*, name: str | None = None, room: Any = None) -> None:
        if room is not None:
            forget_finished_requests()
            save = room._saving_document
            has_run = any(document_id == room.room_id for _, document_id, _ in requests.values())
            if has_run or (save is not None and not save.done()):
                raise DocumentInUseError(room.room_id)
        await delete_room(name=name, room=room)

    execution_stack.put = put_and_track
    websocket_server.delete_room = delete_unused_room
    handler_class: Any = YDocWebSocketHandler
    if not hasattr(handler_class._clean_room, "__wrapped__"):
        handler_class._clean_room = _retry_while_in_use(handler_class._clean_room)
    return has_unfinished_run


def _retry_while_in_use(
    clean_room: Callable[[Any], Awaitable[None]],
) -> Callable[[Any], Awaitable[None]]:
    """Wait the cleanup delay again each time; a tab that reopens cancels the wait."""

    @functools.wraps(clean_room)
    async def clean_unused_room(handler: Any) -> None:
        while True:
            try:
                return await clean_room(handler)
            except DocumentInUseError:
                await asyncio.sleep(RETRY_SECONDS)

    return clean_unused_room
