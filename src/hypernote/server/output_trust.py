"""Trust the outputs of a cell that nbmodel runs, as JupyterLab does for one it runs.

What stays untrusted, and why: ``dev/current-architecture.md``."""

from __future__ import annotations

import functools
from collections.abc import Awaitable, Callable
from typing import Any

from jupyter_server_nbmodel import actions


def trust_executed_cells() -> None:
    """Mark each cell trusted when nbmodel's worker starts it, whoever asked for the run."""
    nbmodel_actions: Any = actions
    if not hasattr(nbmodel_actions._get_ycell, "__wrapped__"):
        nbmodel_actions._get_ycell = _clear_and_trust(nbmodel_actions._get_ycell)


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
