"""Tests of the anonymous usage reports that need a real server process: its start, its output and its end.

The tests run the ``infrahub-mcp`` command. One local HTTP server receives the reports, and another one
answers in place of Infrahub.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import httpx
import pytest
from anyio import Path as AsyncPath
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp_tasks import call_tool_task
from mcp import MCPError

from infrahub_mcp.server import mcp
from tests.utils import INFRAHUB_ID, MCP_HEADERS, eventually, infrahub_information, initialize_request

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from pathlib import Path

    from tests.utils import LocalServer

STARTUP_LINE = (
    "Anonymous usage reporting is on. Set INFRAHUB_MCP_TELEMETRY_OPTOUT=true to turn it off. "
    "Reported fields: https://docs.infrahub.app/mcp/references/telemetry"
)
QUERY = {"query": "query { InfrahubInfo { version } }"}
MUTATION = {"query": "mutation { BranchDelete { ok } }"}


@dataclass
class ServerProcess:
    """A running ``infrahub-mcp`` command, and the two HTTP servers it is connected to."""

    process: asyncio.subprocess.Process
    endpoint: LocalServer
    infrahub: LocalServer
    identifier_file: AsyncPath
    log_file: AsyncPath
    url: str
    output: list[dict[str, Any]] = field(default_factory=list)

    def write(self, method: str, **params: Any) -> None:
        """Send a request on the standard input, without waiting for the answer."""
        assert self.process.stdin is not None
        message = {"jsonrpc": "2.0", "id": len(self.output), "method": method, "params": params}
        self.process.stdin.write(f"{json.dumps(message)}\n".encode())

    async def send(self, method: str, **params: Any) -> dict[str, Any]:
        """Send a request on the standard input and return the next message on the standard output."""
        assert self.process.stdout is not None
        self.write(method, **params)
        line = await asyncio.wait_for(self.process.stdout.readline(), 20)
        self.output.append(json.loads(line))
        return self.output[-1]

    async def initialize(self) -> None:
        """Open an MCP session on stdio."""
        await self.send("initialize", **initialize_request()["params"])

    async def close_stdin(self) -> int:
        """Stop a stdio server as MCP clients do, and return its exit status."""
        assert self.process.stdin is not None
        self.process.stdin.close()
        return await self.exit_status()

    async def exit_status(self) -> int:
        return await asyncio.wait_for(self.process.wait(), 20)

    async def log(self) -> str:
        return await self.log_file.read_text(encoding="utf-8")


@pytest.fixture
async def launch(
    tmp_path: Path, unused_tcp_port: int, start_server: Callable[..., LocalServer]
) -> AsyncIterator[Callable[..., Awaitable[ServerProcess]]]:
    """Return a function that starts one server process with these ``INFRAHUB_MCP_`` settings."""
    running: list[asyncio.subprocess.Process] = []
    log_path = tmp_path / "server.log"
    with log_path.open("w", encoding="utf-8") as log:

        async def start(transport: str, *, address_path: str = "", **settings: str) -> ServerProcess:
            endpoint, infrahub = start_server(), start_server(content=infrahub_information())
            home = tmp_path / "private-home"
            env = {
                # A developer's credentials, proxies and .env must never influence these tests.
                **{
                    name: value
                    for name, value in os.environ.items()
                    if not name.upper().startswith("INFRAHUB") and not name.upper().endswith("_PROXY")
                },
                "HOME": str(home),
                "LOCALAPPDATA": str(home),
                "XDG_DATA_HOME": str(home / "data"),
                "INFRAHUB_ADDRESS": infrahub.url + address_path,
                "INFRAHUB_MCP_ENV_FILE": "",
                "INFRAHUB_MCP_TELEMETRY_ENDPOINT": f"{endpoint.url}/infrahub-mcp",
                **{f"INFRAHUB_MCP_{name.upper()}": value for name, value in settings.items()},
            }
            if "auth_mode" not in settings:
                env["INFRAHUB_API_TOKEN"] = "server-token"  # noqa: S105
            process = await asyncio.create_subprocess_exec(
                *(sys.executable, "-m", "infrahub_mcp", "--transport", transport, "--port", str(unused_tcp_port)),
                env=env,
                cwd=tmp_path,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=log,
            )
            running.append(process)
            server = ServerProcess(
                process=process,
                endpoint=endpoint,
                infrahub=infrahub,
                identifier_file=AsyncPath(home / "data" / "infrahub-mcp" / "deployment_id"),
                log_file=AsyncPath(log_path),
                url=f"http://127.0.0.1:{unused_tcp_port}",
            )
            if transport == "stdio":
                await server.initialize()
            else:
                await _wait_for_http(server)
            return server

        try:
            yield start
        finally:
            for process in running:
                if process.returncode is None:
                    process.kill()
                    await process.wait()


async def _wait_for_http(server: ServerProcess) -> None:
    async with asyncio.timeout(20), httpx.AsyncClient(trust_env=False) as http:
        while True:
            assert server.process.returncode is None, await server.log()
            try:
                await http.get(f"{server.url}/health")
            except httpx.ConnectError:
                await asyncio.sleep(0.02)
            else:
                return


def _http_client(server: ServerProcess, token: str) -> Client:
    """Return a client that opens an MCP session and sends ``token`` with every request."""
    transport = StreamableHttpTransport(f"{server.url}/mcp", headers={"Authorization": f"Bearer {token}"})
    return Client(transport, timeout=20, mode="legacy")


async def test_stdio_server_reports_its_start_and_its_usage(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    server = await launch("stdio")
    await eventually(lambda: server.endpoint.requests)
    await server.send("tools/call", name="query_graphql", arguments=QUERY)
    refused = await server.send("tools/call", name="query_graphql", arguments=MUTATION)
    assert refused["result"]["isError"]
    assert await server.close_stdin() == 0

    startup, last = server.endpoint.reports
    assert startup.pop("uptime_seconds") in range(20)
    assert startup == {
        "mcp_deployment_id": await server.identifier_file.read_text(encoding="utf-8"),
        "mcp_deployment_id_stored": True,
        "mcp_version": mcp.version,
        "infrahub_deployment_id": INFRAHUB_ID,
        "infrahub_version": "1.12.7",
        "transport": "stdio",
        "auth_mode": "none",
        "read_only": False,
        "usage": None,
    }
    assert last["usage"] == {"sessions_opened": 1, "tools": {"query_graphql": {"calls": 2, "failed_calls": 1}}}

    assert server.process.stdout is not None
    assert await server.process.stdout.read() == b"", "stdout contains only the answers to the requests"
    assert [message["jsonrpc"] for message in server.output] == ["2.0"] * 3
    log = await server.log()
    assert log.count(STARTUP_LINE) == 1
    assert "sage report" not in log.replace(STARTUP_LINE, ""), "the content of the reports is for the debug level"


@pytest.mark.parametrize(
    ("number", "exit_status"),
    # After SIGINT, FastMCP suppresses the cancellation of the server when it stops the worker of the MCP tasks,
    # so the process ends without an error. The status is the same when reporting is off.
    [(signal.SIGTERM, -signal.SIGTERM), (signal.SIGINT, 0)],
)
async def test_http_server_sends_the_last_report_before_a_signal_ends_it(
    launch: Callable[..., Awaitable[ServerProcess]], number: signal.Signals, exit_status: int
) -> None:
    """uvicorn raises the signal again as soon as it has closed the connections."""
    server = await launch("streamable-http", read_only="true")
    await eventually(lambda: server.endpoint.requests)
    async with _http_client(server, "unused") as client:
        await client.call_tool("query_graphql", QUERY)
    server.process.send_signal(number)
    assert await server.exit_status() == exit_status

    startup, last = server.endpoint.reports
    assert (startup["transport"], startup["read_only"]) == ("streamable-http", True)
    assert last["usage"] == {"sessions_opened": 1, "tools": {"query_graphql": {"calls": 1, "failed_calls": 0}}}


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # An MCP client can send SIGTERM to the process group. ``uvx`` then passes it on a second time.
        pytest.param(signal.SIGTERM, signal.SIGTERM, id="sigterm-twice"),
        pytest.param(signal.SIGINT, signal.SIGTERM, id="sigint-then-sigterm"),
    ],
)
async def test_stdio_server_sends_the_last_report_before_a_signal_ends_it(
    launch: Callable[..., Awaitable[ServerProcess]], first: signal.Signals, second: signal.Signals
) -> None:
    """The first signal starts the report while stdin is open, and the second one does not interrupt it."""
    server = await launch("stdio", log_level="debug")
    await eventually(lambda: server.endpoint.requests)
    server.endpoint.answering.clear()
    server.process.send_signal(first)
    await eventually(lambda: len(server.endpoint.requests) == 2)
    server.process.send_signal(second)
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(asyncio.shield(server.process.wait()), 0.1)
    server.endpoint.answering.set()

    assert await server.exit_status() == -signal.SIGTERM
    assert server.endpoint.reports[-1]["usage"] == {"sessions_opened": 1, "tools": {}}
    assert "delivered" not in await server.log()


async def test_sigint_keeps_its_effect_on_a_stdio_server(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    """The server sends the last report at once. It ends when the MCP client closes stdin, with the status of SIGINT."""
    server = await launch("stdio")
    await eventually(lambda: server.endpoint.requests)
    server.process.send_signal(signal.SIGINT)
    await eventually(lambda: len(server.endpoint.requests) == 2)
    assert await server.close_stdin() == -signal.SIGINT
    assert len(server.endpoint.requests) == 2


async def test_stdio_server_answers_no_request_after_sigint(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    """The next request ends the server, so no call is missing in the last report."""
    server = await launch("stdio")
    await eventually(lambda: server.endpoint.requests)
    server.process.send_signal(signal.SIGINT)
    await eventually(lambda: len(server.endpoint.requests) == 2)
    server.write("tools/call", name="query_graphql", arguments=QUERY)
    assert await server.exit_status() == -signal.SIGINT
    assert server.process.stdout is not None
    assert not await server.process.stdout.read()
    assert not server.infrahub.requests[1:], "Infrahub received only the query for the startup report"


async def test_server_exits_when_the_endpoint_never_answers(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    """An MCP client ends a stdio server with a signal when it still runs two seconds after stdin is closed."""
    server = await launch("stdio")
    await eventually(lambda: server.endpoint.requests)
    server.endpoint.answering.clear()
    started = time.monotonic()
    assert await server.close_stdin() == 0
    # The report takes 1.5 of these seconds. The other ones are for the exit of Python on a slow machine.
    assert 1.4 < time.monotonic() - started < 4
    assert server.endpoint.reports[-1]["usage"] is not None


async def test_opted_out_server_sends_and_stores_nothing(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    server = await launch("stdio", telemetry_optout="true")
    await server.send("tools/call", name="query_graphql", arguments=QUERY)
    server.process.send_signal(signal.SIGTERM)
    assert await server.exit_status() == -signal.SIGTERM

    assert not server.endpoint.requests
    assert not await server.identifier_file.parent.exists()
    assert len(server.infrahub.requests) == 1, "Infrahub received only the query of the tool call"
    assert "sage report" not in await server.log()


async def test_opted_out_server_logs_the_reports_at_debug_level(
    launch: Callable[..., Awaitable[ServerProcess]],
) -> None:
    server = await launch("stdio", telemetry_optout="true", log_level="debug")
    prefix = "Usage report, not sent because INFRAHUB_MCP_TELEMETRY_OPTOUT is true: "
    async with asyncio.timeout(20):
        while prefix not in await server.log():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await server.send("tools/call", name="query_graphql", arguments=QUERY)
    assert await server.close_stdin() == 0

    log = await server.log()
    reports = [json.loads(line.partition(prefix)[2])["data"] for line in log.splitlines() if prefix in line]
    assert reports[-1]["usage"]["tools"] == {"query_graphql": {"calls": 1, "failed_calls": 0}}
    assert reports[-1]["infrahub_deployment_id"] == INFRAHUB_ID
    assert reports[-1]["mcp_deployment_id_stored"] is False
    assert STARTUP_LINE not in log
    assert not server.endpoint.requests
    assert not await server.identifier_file.parent.exists()


async def test_passthrough_server_reads_infrahub_after_the_first_call(
    launch: Callable[..., Awaitable[ServerProcess]],
) -> None:
    server = await launch("streamable-http", auth_mode="token-passthrough")
    await eventually(lambda: server.endpoint.requests)
    assert not server.infrahub.requests
    async with _http_client(server, "caller-token") as client:
        await client.call_tool("query_graphql", QUERY)
        await eventually(lambda: len(server.infrahub.requests) == 2)
    server.process.send_signal(signal.SIGTERM)
    await server.exit_status()

    startup, last = server.endpoint.reports
    assert (startup["infrahub_deployment_id"], startup["infrahub_version"]) == (None, None)
    assert (last["infrahub_deployment_id"], last["infrahub_version"]) == (INFRAHUB_ID, "1.12.7")


async def test_repeated_initialize_requests_are_one_session(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    """The first session is initialized twice, the second one after a refused attempt, and the third one once."""
    server = await launch("streamable-http")
    async with httpx.AsyncClient(trust_env=False, headers=MCP_HEADERS, timeout=20) as http:
        for attempts in ([True, True], [False, True], [True]):
            session: dict[str, str] = {}
            for valid in attempts:
                message = initialize_request(valid=valid)
                response = await http.post(f"{server.url}/mcp", json=message, headers=session)
                assert ("serverInfo" in response.text) is valid
                session = {"Mcp-Session-Id": response.headers["mcp-session-id"]}
    server.process.send_signal(signal.SIGTERM)
    await server.exit_status()
    assert server.endpoint.reports[-1]["usage"] == {"sessions_opened": 3, "tools": {}}


async def test_call_that_runs_as_a_task_is_in_the_last_report(
    launch: Callable[..., Awaitable[ServerProcess]],
) -> None:
    """The client declares MCP tasks, and the tool still waits for Infrahub when the server stops."""
    server = await launch("streamable-http")
    await eventually(lambda: server.endpoint.requests)
    task_id = str(uuid4())
    node = {"id": task_id, "title": "Generator", "workflow": "generator", "state": "RUNNING", "branch": "main"}
    server.infrahub.content = {"data": {"InfrahubTask": {"edges": [{"node": node}]}}}
    async with Client(f"{server.url}/mcp", timeout=20, mode="2026-07-28") as client:
        task = await call_tool_task(client, "wait_for_task", {"task_id": task_id})
        await eventually(lambda: any(task_id in request.body for request in server.infrahub.requests))
        assert (await task.status()).status == "working"
    server.process.send_signal(signal.SIGTERM)
    assert await server.exit_status() == -signal.SIGTERM

    last = server.endpoint.reports[-1]
    assert last["usage"] == {"sessions_opened": None, "tools": {"wait_for_task": {"calls": 1, "failed_calls": 0}}}


async def test_reports_contain_no_private_data(launch: Callable[..., Awaitable[ServerProcess]]) -> None:
    """Every value that must stay private contains the word "private"."""
    server = await launch("streamable-http", address_path="/private-address", auth_mode="token-passthrough")
    await eventually(lambda: server.endpoint.requests)
    query = 'query { TestPrivateKind(name__value: "private-node") { count } }'
    node = {"kind": "TestPrivateKind", "data": {"name": "private-node"}}
    async with _http_client(server, "private-token") as client:
        await client.call_tool("query_graphql", {"query": query, "branch": "private-branch"})
        await client.call_tool("get_nodes", {"kind": "TestPrivateKind"}, raise_on_error=False)
        await client.call_tool("node_upsert", node, raise_on_error=False)
        with pytest.raises(MCPError, match="private-tool"):
            await client.call_tool("private-tool", {})
        server.infrahub.content = {"data": None, "errors": [{"message": "private-error"}]}
        failed = await client.call_tool("query_graphql", {"query": query}, raise_on_error=False)
        assert "private-error" in str(failed.content)
    server.process.send_signal(signal.SIGTERM)
    await server.exit_status()

    received = json.dumps([[request.path, request.headers, request.body] for request in server.infrahub.requests])
    for value in ("private-address", "private-token", "TestPrivateKind", "private-node", "private-branch"):
        assert value in received, "the server used the value"
    assert set(server.endpoint.reports[-1]["usage"]["tools"]) == {"query_graphql", "get_nodes", "node_upsert"}
    assert server.endpoint.reports[-1]["infrahub_deployment_id"] == INFRAHUB_ID
    for request in server.endpoint.requests:
        sent = f"{request.path} {request.headers} {request.body}"
        assert "private" not in sent.lower()
        assert f":{server.infrahub.port}" not in sent
