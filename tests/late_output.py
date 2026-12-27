"""A kernel manager whose clients start to hear output only after a delay."""

from __future__ import annotations

import asyncio

import zmq
from jupyter_client.asynchronous import AsyncKernelClient
from jupyter_server.services.kernels.kernelmanager import ServerKernelManager
from traitlets import DottedObjectName

OUTPUT_DELAY_SECONDS = 3.0


class LateOutputClient(AsyncKernelClient):
    def connect_iopub(self, identity: bytes | None = None) -> zmq.Socket:  # noqa: ARG002
        socket = self.context.socket(zmq.SUB)
        socket.linger = 0
        socket.setsockopt(zmq.SUBSCRIBE, b"")
        url = self._make_url("iopub")

        def connect() -> None:
            if not socket.closed:
                socket.connect(url)

        asyncio.get_running_loop().call_later(OUTPUT_DELAY_SECONDS, connect)
        return socket


class LateOutputKernelManager(ServerKernelManager):
    client_class = DottedObjectName("tests.late_output.LateOutputClient", config=True)
