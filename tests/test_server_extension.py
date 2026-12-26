"""Tests for Hypernote server extension startup behavior."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hypernote.server import extension as extension_mod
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
