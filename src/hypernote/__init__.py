"""Hypernote: server-owned notebook execution with actor attribution."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("hypernote")
except PackageNotFoundError:  # pragma: no cover - only an unpackaged source tree
    __version__ = "0+unknown"

from hypernote.errors import (
    CellNotFoundError,
    ExecutionTimeoutError,
    HypernoteError,
    InputNotExpectedError,
    NotebookNotFoundError,
    RuntimeUnavailableError,
    StaleCellError,
)
from hypernote.sdk import (
    CellCollection,
    CellHandle,
    CellStatus,
    CellType,
    ChangeKind,
    Job,
    JobStatus,
    Notebook,
    NotebookStatus,
    Runtime,
    RuntimeStatus,
    Snapshot,
    connect,
)
from hypernote.server.extension import HypernoteExtension


def _jupyter_server_extension_points():
    return [{"module": "hypernote", "app": HypernoteExtension}]


load_jupyter_server_extension = HypernoteExtension.load_classic_server_extension
_load_jupyter_server_extension = HypernoteExtension.load_classic_server_extension

__all__ = [
    "connect",
    "Notebook",
    "CellCollection",
    "CellHandle",
    "Runtime",
    "Job",
    "Snapshot",
    "NotebookStatus",
    "CellStatus",
    "CellType",
    "RuntimeStatus",
    "JobStatus",
    "ChangeKind",
    "HypernoteError",
    "NotebookNotFoundError",
    "CellNotFoundError",
    "StaleCellError",
    "RuntimeUnavailableError",
    "ExecutionTimeoutError",
    "InputNotExpectedError",
]
