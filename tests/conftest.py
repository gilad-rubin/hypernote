"""Pytest fixtures for live Hypernote integration and browser tests."""

from __future__ import annotations

import os
import socket
import subprocess
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from hypernote.cli.main import (
    _running_jupyter_servers,
    _serve_command,
    _server_matches_url,
)
from tests.helpers import auth_headers, hypernote_headers


@dataclass(frozen=True)
class LiveServer:
    base_url: str
    root_dir: Path
    token: str
    pid: int


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _allow_root_options() -> list[str]:
    """Jupyter refuses to start as root, the user of most containers, without this."""
    is_root = hasattr(os, "geteuid") and os.geteuid() == 0
    return ["--ServerApp.allow_root=True"] if is_root else []


@contextmanager
def _running_server(
    root_dir: Path,
    *options: str,
    ready_path: str = "/hypernote/api/jobs",
    port: int | None = None,
    token: str = "",
) -> Iterator[LiveServer]:
    log_path = root_dir / "jupyter.log"
    port = port or _free_port()
    base_url = f"http://127.0.0.1:{port}"

    cmd = _serve_command(
        root=root_dir,
        host="127.0.0.1",
        port=port,
        token=token,
        no_browser=True,
    )
    overridden = {option.partition("=")[0] for option in options}
    cmd = [argument for argument in cmd if argument.partition("=")[0] not in overridden]
    cmd.extend([*_allow_root_options(), *options])
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        filter(None, (str(Path(__file__).parents[1]), env.get("PYTHONPATH")))
    )
    process = subprocess.Popen(
        cmd,
        cwd=str(root_dir),
        env=env,
        stdout=log_path.open("w"),
        stderr=subprocess.STDOUT,
        text=True,
    )

    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(
                    "JupyterLab exited during startup.\n" + log_path.read_text(errors="ignore")
                )
            try:
                matching_server = next(
                    (
                        server
                        for server in _running_jupyter_servers()
                        if _server_matches_url(base_url, server)
                    ),
                    None,
                )
                if matching_server is None:
                    time.sleep(0.1)
                    continue
                candidate = matching_server.get("token")
                if not isinstance(candidate, str) or not candidate:
                    time.sleep(0.1)
                    continue
                token = candidate
                response = httpx.get(
                    f"{base_url}{ready_path}",
                    headers=auth_headers(token),
                    timeout=1,
                )
                if response.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError(
                "Timed out waiting for JupyterLab startup.\n"
                + log_path.read_text(errors="ignore")
            )

        yield LiveServer(base_url=base_url, root_dir=root_dir, token=token, pid=process.pid)
    finally:
        process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=15)


@pytest.fixture(scope="session")
def live_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveServer]:
    with _running_server(tmp_path_factory.mktemp("jupyter-root")) as server:
        yield server


@pytest.fixture(scope="session")
def quick_cleanup_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveServer]:
    """A server that drops a document 2 seconds, not 60, after its last tab closes."""
    with _running_server(
        tmp_path_factory.mktemp("quick-cleanup-root"),
        "--YDocExtension.document_cleanup_delay=2",
    ) as server:
        yield server


@pytest.fixture(scope="session")
def late_output_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LiveServer]:
    """A server whose kernel clients hear output late, and that nobody used Hypernote on."""
    with _running_server(
        tmp_path_factory.mktemp("late-output-root"),
        "--AsyncMappingKernelManager.kernel_manager_class=tests.late_output.LateOutputKernelManager",
        ready_path="/api/status",
    ) as server:
        yield server


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item: pytest.Item):
    report = yield
    funcargs = getattr(item, "funcargs", {})
    server = next(
        (value for value in funcargs.values() if isinstance(value, LiveServer)), None
    )
    if report.failed and server is not None:
        log = (server.root_dir / "jupyter.log").read_text(errors="ignore")
        report.sections.append(("Jupyter server log", log[-6000:]))
    return report


@pytest.fixture
async def jupyter_api(live_server: LiveServer):
    async with httpx.AsyncClient(
        base_url=live_server.base_url,
        headers=auth_headers(live_server.token),
        timeout=30,
    ) as client:
        yield client


@pytest.fixture
async def hypernote_api(live_server: LiveServer):
    async with httpx.AsyncClient(
        base_url=f"{live_server.base_url}/hypernote/api",
        headers=hypernote_headers(live_server.token),
        timeout=30,
    ) as client:
        yield client
