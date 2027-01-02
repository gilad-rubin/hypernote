"""Trust the outputs of a cell that nbmodel runs, as JupyterLab does for one it runs.

What stays untrusted, and why: ``dev/current-architecture.md``."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable, Mapping

from jupyter_server_nbmodel import actions
from jupyter_server_ydoc.rooms import YDOCS
from pycrdt import Map


def trust_executed_cells(has_unfinished_run: Callable[[object, str], bool]) -> None:
    """Trust each cell when nbmodel's worker starts it, until its file says otherwise."""
    get_ycell = _require_method(actions, "_get_ycell", {"ydoc", "metadata"})
    notebook_class = YDOCS["notebook"]
    update_cell = _require_method(
        notebook_class, "_update_cell", {"self", "old_cell", "new_cell", "old_ycell"}
    )
    if not hasattr(get_ycell, "__wrapped__"):
        setattr(actions, "_get_ycell", _clear_and_trust(get_ycell))
    setattr(
        notebook_class,
        "_update_cell",
        _replace_if_trust_is_lost(
            getattr(update_cell, "__wrapped__", update_cell), has_unfinished_run
        ),
    )


def _require_method(owner: object, name: str, parameters: set[str]) -> Callable:
    """Fail at startup when a private method wrapped here is gone or takes other arguments."""
    method = getattr(owner, name, None)
    if not callable(method) or set(inspect.signature(method).parameters) != parameters:
        raise RuntimeError(
            f"Hypernote can't trust executed cells: {owner!r} has no {name} "
            f"that takes {', '.join(sorted(parameters))}"
        )
    return method


def _clear_and_trust(
    get_ycell: Callable[..., Awaitable[Map | None]],
) -> Callable[..., Awaitable[Map | None]]:
    """Drop the old outputs in the same transaction, so that they are never trusted."""

    @functools.wraps(get_ycell)
    async def get_trusted_ycell(ydoc: object, metadata: Mapping[str, object]) -> Map | None:
        ycell = await get_ycell(ydoc, metadata)
        if ycell is not None:
            with ycell.doc.transaction():
                del ycell["outputs"][:]
                if not isinstance(ycell.get("metadata"), Map):
                    ycell["metadata"] = Map()
                ycell["metadata"]["trusted"] = True
        return ycell

    return get_trusted_ycell


def _replace_if_trust_is_lost(
    update_cell: Callable[..., bool], has_unfinished_run: Callable[[object, str], bool]
) -> Callable[..., bool]:
    """Make an open tab build the cell again, because it reads lost trust only then.

    A cell that a run trusted keeps what the run owns, since nbmodel still writes to it."""

    @functools.wraps(update_cell)
    def update_unless_trust_is_lost(
        notebook: object,
        old_cell: dict[str, object],
        new_cell: dict[str, object],
        old_ycell: Map,
    ) -> bool:
        new_metadata = _cell_metadata(new_cell)
        was_trusted = _cell_metadata(old_cell).get("trusted", False)
        is_running = old_ycell.get("execution_state") == "running" and has_unfinished_run(
            notebook, old_ycell["id"]
        )
        if was_trusted and is_running:
            new_cell = {
                **new_cell,
                "cell_type": "code",
                "outputs": old_cell.get("outputs", []),
                "execution_count": old_cell.get("execution_count"),
                "execution_state": "running",
                "metadata": {**new_metadata, "trusted": True},
            }
        elif was_trusted and not new_metadata.get("trusted", False):
            return False
        return update_cell(notebook, old_cell=old_cell, new_cell=new_cell, old_ycell=old_ycell)

    return update_unless_trust_is_lost


def _cell_metadata(cell: Mapping[str, object]) -> Mapping[str, object]:
    """A cell's metadata; a file written by hand may leave it out or set it to null."""
    metadata = cell.get("metadata")
    return metadata if isinstance(metadata, Mapping) else {}
