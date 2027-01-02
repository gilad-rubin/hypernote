"""Tests for Hypernote server extension startup behavior."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from jupyter_server_ydoc import utils as ydoc_utils
from jupyter_server_ydoc.app import YDocExtension
from jupyter_server_ydoc.stores import SQLiteYStore
from traitlets.config import Config

from hypernote.actor_ledger import MemoryLedger
from hypernote.server import extension as extension_mod
from hypernote.server.collaboration_sessions import reject_tabs_whose_history_is_gone
from hypernote.server.extension import (
    NBMODEL_EXTENSION_NAME,
    HypernoteExtension,
)
from hypernote.server.subshell import NBMODEL_PRIVATE_ATTRS


class _FakeLedger:
    async def initialize(self) -> None:
        return None

    async def evict_notebook(self, notebook_id: str) -> None:  # noqa: ARG002
        return None


class _FakeRuntimeManager:
    def __init__(self, *args, **kwargs):  # noqa: ANN002, ANN003
        return None

    async def start_gc_loop(self) -> None:
        return None


class _FakeNbmodelExtension:
    pass


def _complete_execution_stack() -> SimpleNamespace:
    stack = SimpleNamespace()
    for attribute in NBMODEL_PRIVATE_ATTRS:
        setattr(stack, attribute, {})
    return stack


@pytest.mark.asyncio
async def test_extension_start_hook_eagerly_validates_nbmodel_contract():
    fake_nbmodel = _FakeNbmodelExtension()
    fake_nbmodel._Extension__execution_stack = SimpleNamespace()
    ext = HypernoteExtension.__new__(HypernoteExtension)
    ext.serverapp = SimpleNamespace(
        extension_manager=SimpleNamespace(
            extension_apps={NBMODEL_EXTENSION_NAME: {fake_nbmodel}},
        )
    )

    with pytest.raises(RuntimeError, match="incompatible jupyter-server-nbmodel"):
        await ext._start_jupyter_server_extension(ext.serverapp)


@pytest.mark.asyncio
async def test_extension_startup_requires_shared_document_extension(monkeypatch):
    fake_nbmodel = _FakeNbmodelExtension()
    fake_nbmodel._Extension__execution_stack = _complete_execution_stack()
    ext = HypernoteExtension.__new__(HypernoteExtension)
    ext._ledger = _FakeLedger()
    ext._init_event = None
    ext.settings = {"session_manager": object(), "kernel_manager": object()}
    ext.serverapp = SimpleNamespace(
        extension_manager=SimpleNamespace(
            extension_apps={NBMODEL_EXTENSION_NAME: {fake_nbmodel}},
        ),
        contents_manager=object(),
    )

    monkeypatch.setattr(extension_mod, "RuntimeManager", _FakeRuntimeManager)
    monkeypatch.setattr(HypernoteExtension, "_install_interrupt_intercept", lambda self: None)

    with pytest.raises(RuntimeError, match="jupyter_server_ydoc"):
        await ext._ensure_initialized()


@pytest.mark.asyncio
async def test_extension_startup_failure_is_replayed(monkeypatch):
    fake_nbmodel = _FakeNbmodelExtension()
    fake_nbmodel._Extension__execution_stack = _complete_execution_stack()
    ext = HypernoteExtension.__new__(HypernoteExtension)
    ext._ledger = _FakeLedger()
    ext._init_event = None
    ext._init_error = None
    ext.settings = {"session_manager": object(), "kernel_manager": object()}
    ext.serverapp = SimpleNamespace(
        extension_manager=SimpleNamespace(
            extension_apps={NBMODEL_EXTENSION_NAME: {fake_nbmodel}},
        ),
        contents_manager=object(),
    )

    monkeypatch.setattr(extension_mod, "RuntimeManager", _FakeRuntimeManager)
    monkeypatch.setattr(HypernoteExtension, "_install_interrupt_intercept", lambda self: None)

    with pytest.raises(RuntimeError, match="jupyter_server_ydoc") as first_error:
        await ext._ensure_initialized()
    with pytest.raises(RuntimeError, match="jupyter_server_ydoc") as second_error:
        await ext._ensure_initialized()

    assert second_error.value is first_error.value
    assert not hasattr(ext, "_orchestrator")


def test_settings_initialize_without_a_server():
    ext = HypernoteExtension(serverapp=None)

    ext.initialize_settings()

    assert isinstance(ext._ledger, MemoryLedger)


@pytest.mark.parametrize(
    ("store_settings", "keeps_sessions"),
    [({}, True), ({"db_path": "journal.db"}, True), ({"db_path": ":memory:"}, False)],
    ids=["default file", "configured file", "in memory"],
)
def test_checking_the_journal_creates_no_file(
    monkeypatch, tmp_path, store_settings, keeps_sessions
):
    find_session_store = ydoc_utils._get_jupyter_session_store
    monkeypatch.setattr(ydoc_utils, "_get_jupyter_session_store", find_session_store)
    monkeypatch.chdir(tmp_path)
    config = Config({"SQLiteYStore": store_settings})
    ydoc_extension = YDocExtension(serverapp=None, ystore_class=SQLiteYStore, config=config)

    for _ in range(2):
        reject_tabs_whose_history_is_gone(ydoc_extension)

    assert list(tmp_path.iterdir()) == []
    if keeps_sessions:
        assert ydoc_utils._get_jupyter_session_store is find_session_store
    else:
        assert ydoc_utils._get_jupyter_session_store(str(tmp_path)) == Path(os.devnull)
        assert list(tmp_path.iterdir()) == []
