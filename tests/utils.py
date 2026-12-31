"""Helpers shared by the tests."""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

CURRENT_DIRECTORY = Path(__file__).parent.resolve()
ROOT_DIRECTORY = CURRENT_DIRECTORY.parent.resolve()

INFRAHUB_ID = "17f0a3c2-0000-4000-8000-000000000001"
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}


def initialize_request(*, valid: bool = True) -> dict[str, Any]:
    """Return the JSON-RPC message that opens an MCP session, or one that the server refuses."""
    params: dict[str, Any] = {"protocolVersion": "2025-06-18", "capabilities": {}}
    if valid:
        params["clientInfo"] = {"name": "test", "version": "1"}
    return {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": params}


@dataclass
class ReceivedRequest:
    path: str
    headers: dict[str, str]
    body: str


@dataclass
class LocalServer:
    """HTTP server on 127.0.0.1 that records each request and answers with ``status`` and ``content``.

    It does not answer while ``answering`` is cleared.
    """

    status: int = 200
    content: dict[str, Any] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    requests: list[ReceivedRequest] = field(default_factory=list)
    answering: threading.Event = field(default_factory=threading.Event)
    port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def reports(self) -> list[dict[str, Any]]:
        """The ``data`` of each received report."""
        return [json.loads(request.body)["data"] for request in self.requests]


def _handler(local: LocalServer) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            local.requests.append(ReceivedRequest(self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            local.answering.wait()
            content = json.dumps(local.content).encode()
            try:
                self.send_response(local.status)
                for name, value in local.headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)
            except OSError:
                pass  # The client stopped waiting.

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature set by http.server
            pass

    return Handler


@contextmanager
def run_local_server(**options: Any) -> Generator[LocalServer]:
    """Run a ``LocalServer`` with these field values."""
    local = LocalServer(**options)
    local.answering.set()
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(local))
    http_server.daemon_threads = True
    local.port = http_server.server_address[1]
    threading.Thread(target=http_server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
    try:
        yield local
    finally:
        local.answering.set()
        http_server.shutdown()
        http_server.server_close()


def infrahub_information(deployment_id: str = INFRAHUB_ID, version: str = "1.12.7") -> dict[str, Any]:
    """Return the answer of Infrahub to the version and deployment ID query of the SDK."""
    return {"data": {"InfrahubInfo": {"version": version, "deployment_id": deployment_id}}}


async def eventually(condition: Callable[[], object]) -> None:
    """Wait until ``condition`` returns a true value."""
    async with asyncio.timeout(20):
        while True:
            if condition():
                return
            await asyncio.sleep(0.01)
