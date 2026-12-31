"""Trust the outputs of a cell that nbmodel runs, as JupyterLab does for one it runs.

What stays untrusted, and why: ``dev/current-architecture.md``."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from jupyter_server_nbmodel import actions
from jupyter_server_ydoc.rooms import YDOCS


def trust_executed_cells() -> None:
    """Trust each cell when nbmodel's worker starts it, until its file says otherwise."""
    nbmodel_actions: Any = actions
    if not hasattr(nbmodel_actions._get_ycell, "__wrapped__"):
        nbmodel_actions._get_ycell = _clear_and_trust(nbmodel_actions._get_ycell)
    notebook_class: Any = YDOCS["notebook"]
    if not hasattr(notebook_class._update_cell, "__wrapped__"):
        notebook_class._update_cell = _replace_if_trust_is_lost(notebook_class._update_cell)


def _clear_and_trust(
    get_ycell: Callable[..., Awaitable[Any]],
) -> Callable[..., Awaitable[Any]]:
    """Drop the old outputs in the same transaction, so that they are never trusted."""

    @functools.wraps(get_ycell)
    async def get_trusted_ycell(ydoc: Any, metadata: dict[str, Any]) -> Any:
        ycell = await get_ycell(ydoc, metadata)
        if ycell is not None:
            with ycell.doc.transaction():
                del ycell["outputs"][:]
                ycell["metadata"]["trusted"] = True
        return ycell

    return get_trusted_ycell


def _replace_if_trust_is_lost(update_cell: Callable[..., bool]) -> Callable[..., bool]:
    """Make an open tab build the cell again, because it reads lost trust only then."""

    @functools.wraps(update_cell)
    def update_unless_trust_is_lost(
        notebook: Any, old_cell: dict[str, Any], new_cell: dict[str, Any], old_ycell: Any
    ) -> bool:
        was_trusted = old_cell["metadata"].get("trusted", False)
        if was_trusted and not new_cell["metadata"].get("trusted", False):
            return False
        return update_cell(notebook, old_cell=old_cell, new_cell=new_cell, old_ycell=old_ycell)

    return update_unless_trust_is_lost
