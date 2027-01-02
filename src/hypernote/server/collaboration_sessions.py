"""Turn away a tab that outlived the collaboration history it was opened with.

Why the tab may not reconnect: ``dev/current-architecture.md``."""

from __future__ import annotations

import os
from pathlib import Path

from jupyter_server_ydoc import utils as ydoc_utils
from jupyter_server_ydoc.app import YDocExtension
from jupyter_server_ydoc.stores import SQLiteYStore, _TempFileYStore


def reject_tabs_whose_history_is_gone(ydoc_extension: YDocExtension) -> None:
    """Keep no list of earlier sessions when their history ends with this server.

    A tab from an earlier server is then unknown, and JupyterLab asks to reload it."""
    accepts_earlier_sessions = hasattr(ydoc_utils, "check_session_compatibility")
    if not accepts_earlier_sessions or not _history_ends_with_server(ydoc_extension):
        return
    if not hasattr(ydoc_utils, "_get_jupyter_session_store"):
        raise RuntimeError(
            "incompatible jupyter-server-ydoc: utils._get_jupyter_session_store is missing; "
            "reinstall Hypernote's pinned dependencies"
        )
    setattr(ydoc_utils, "_get_jupyter_session_store", _no_session_store)


def _no_session_store(root_dir: str) -> Path:
    """What ydoc itself uses when it cannot keep the list. It is set for the whole process,
    once or many times alike, because ydoc has no setting for the list and its session id
    is one per process as well."""
    return Path(os.devnull)


def _history_ends_with_server(ydoc_extension: YDocExtension) -> bool:
    store_class = ydoc_extension.ystore_class
    if issubclass(store_class, _TempFileYStore):
        return True
    if not issubclass(store_class, SQLiteYStore):
        return False
    return store_class(path="", config=ydoc_extension.config).db_path == ":memory:"
