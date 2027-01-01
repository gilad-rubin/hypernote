"""Public SDK error types."""

from __future__ import annotations


class HypernoteError(Exception):
    """Base class for Hypernote SDK failures."""


class NotebookNotFoundError(HypernoteError, FileNotFoundError):
    """Raised when a notebook path does not exist."""


class CellNotFoundError(HypernoteError, KeyError):
    """Raised when a requested cell id is missing."""


class StaleCellError(HypernoteError):
    """Raised when a write is refused because its writer has not read the cell's current text."""

    def __init__(self, message: str, *, cell_id: str, current_source: str) -> None:
        super().__init__(message)
        self.cell_id = cell_id
        self.current_source = current_source


class RuntimeUnavailableError(HypernoteError):
    """Raised when runtime operations cannot be completed."""


class ExecutionTimeoutError(HypernoteError, TimeoutError):
    """Raised when waiting on a job exceeds the caller timeout."""


class InputNotExpectedError(HypernoteError):
    """Raised when stdin is sent to a job that is not awaiting input."""
