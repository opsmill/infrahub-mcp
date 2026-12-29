"""Exercise protocol round trips, concurrency and cancellation over pipes/TCP."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

import httpx
import pytest
import toon
from anyio import Path as AsyncPath
from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from fastmcp_events import EventsClientExtension, list_events, poll_events_mcp
from fastmcp_tasks import ToolTask, call_tool_task
from mcp import MCPError
from mcp.types import INVALID_PARAMS, TextContent, TextResourceContents

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, AsyncIterator

ROOT = Path(__file__).resolve().parents[2]
Connection = tuple[Client, Path]


def _text(content: object) -> str:
    """Return the text of a content block, failing the test on any other content type."""
    assert isinstance(content, TextContent | TextResourceContents)
    return content.text


async def _wait_for_event(events: Path, expected: str) -> None:
    async with asyncio.timeout(10):
        while True:
            try:
                recorded = await AsyncPath(events).read_text(encoding="utf-8")
            except FileNotFoundError:
                recorded = ""
            if expected in recorded.splitlines():
                return
            await asyncio.sleep(0.02)


async def _wait_for_http(process: asyncio.subprocess.Process, port: int, logs: Path) -> None:
    async with asyncio.timeout(20), httpx.AsyncClient(trust_env=False) as http:
        while True:
            assert process.returncode is None, await AsyncPath(logs).read_text(encoding="utf-8")
            try:
                response = await http.get(f"http://127.0.0.1:{port}/health", timeout=1)
            except httpx.ConnectError:
                await asyncio.sleep(0.05)
            else:
                assert response.status_code == 200, response.text
                assert response.json()["status"] == "healthy"
                return


async def _stop_http(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    process.send_signal(signal.SIGINT)
    try:
        async with asyncio.timeout(10):
            await process.wait()
    except TimeoutError:
        process.kill()
        async with asyncio.timeout(5):
            await process.wait()
        pytest.fail("HTTP server failed to shut down within 10 seconds")


@pytest.fixture(autouse=True)
def _without_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Connect the client, and the servers that inherit this environment, without the proxies of a developer."""
    for key in tuple(os.environ):
        if key.upper() in {"HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"}:
            monkeypatch.delenv(key)


@contextlib.asynccontextmanager
async def _serve(transport_name: str, mode: str, events: Path, port: int) -> AsyncGenerator[Client]:
    """Start a read-only server and connect a client to it, then verify that the server exits.

    ``events`` is a new file, to which the server writes what it does.
    """
    logs = events.with_suffix(".log")
    # A developer's credentials and .env must never influence these tests.
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith(("INFRAHUB", "OTEL_"))}
    env.update(
        {
            "INFRAHUB_MCP_ENV_FILE": "",
            "INFRAHUB_MCP_AUTH_MODE": "none",
            "INFRAHUB_MCP_READ_ONLY": "true",
            "INFRAHUB_MCP_OTEL_ENABLED": "true",
            "FASTMCP_TELEMETRY_MODE": "native",
            "INFRAHUB_ADDRESS": "http://127.0.0.1:9",
            "INFRAHUB_API_TOKEN": "transport-test-placeholder",
            "MCP_TEST_EVENTS": str(events),
        }
    )
    args = ["-m", "tests.transport._server", "--transport", transport_name]
    process: asyncio.subprocess.Process | None = None
    with logs.open("w", encoding="utf-8") as output:
        transport: StdioTransport | StreamableHttpTransport
        if transport_name == "stdio":
            transport = StdioTransport(
                command=sys.executable, args=args, env=env, cwd=str(ROOT), keep_alive=False, log_file=output
            )
        else:
            args.extend(["--host", "127.0.0.1", "--port", str(port)])
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                *args,
                env=env,
                cwd=ROOT,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=output,
                stderr=output,
            )
            transport = StreamableHttpTransport(f"http://127.0.0.1:{port}/mcp")
        try:
            if process is not None:
                await _wait_for_http(process, port, logs)
            async with Client(
                transport, timeout=5, init_timeout=15, mode=mode, extensions=[EventsClientExtension()]
            ) as client:
                yield client
        finally:
            if process is not None:
                await _stop_http(process)
            try:
                await _wait_for_event(events, "server-exited")
            except TimeoutError:
                pytest.fail(f"Server did not exit cleanly. Logs:\n{await AsyncPath(logs).read_text(encoding='utf-8')}")
            pid = int((await AsyncPath(events).read_text(encoding="utf-8")).splitlines()[0].split(":")[1])
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            log_text = await AsyncPath(logs).read_text(encoding="utf-8")
            assert "Attempted to exit cancel scope" not in log_text, log_text
            assert "Task was destroyed" not in log_text, log_text


@pytest.fixture(params=[("stdio", "auto"), ("streamable-http", "auto")], ids=["stdio", "streamable-http"])
async def connected(
    request: pytest.FixtureRequest, tmp_path: Path, unused_tcp_port: int, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Connection]:
    """Start a fresh read-only server for each scenario, then verify it exits.

    ``request.param`` is a ``(transport, client mode)`` pair; a test can parametrize this
    fixture indirectly to pin the protocol era with ``mode="legacy"``, or to connect with
    ``"auto-without-tasks"``: the import of ``fastmcp_tasks`` in this module makes every
    other client declare the tasks extension, which a legacy connection then ignores.
    """
    transport_name, mode = request.param
    if mode == "auto-without-tasks":
        mode = "auto"
        monkeypatch.setattr("fastmcp.client.client.build_internal_client_extensions", lambda _callback: [])
    events = tmp_path / "events.txt"
    async with _serve(transport_name, mode, events, unused_tcp_port) as client:
        yield client, events


async def test_protocol_round_trip(connected: Connection) -> None:
    """A client can discover and use the read-only MCP surface over the wire."""
    client, _ = connected
    tools = {tool.name for tool in await client.list_tools()}
    assert {"get_schema", "get_session_info", "query_graphql"} <= tools
    assert {"get_generators", "wait_for_task", "wait_for_proposed_change_checks", "get_branch_diff"} <= tools
    assert not {"node_delete", "run_generator"} & tools
    result = await client.call_tool("get_schema", {})
    assert json.loads(_text(result.content[0])) == {"TestWidget": "Widget — 東京"}
    resource = await client.read_resource("infrahub://schema")
    assert json.loads(_text(resource[0])) == {"TestWidget": "Widget — 東京"}
    session = await client.call_tool("get_session_info", {})
    assert session.data["has_session_branch"] is False
    prompt = await client.get_prompt("answer_infra_question", {"question": "List widgets"})
    assert "List widgets" in _text(prompt.messages[0].content)


@pytest.mark.parametrize(
    "connected",
    [("stdio", "legacy"), ("streamable-http", "legacy")],
    ids=["stdio-legacy", "streamable-http-legacy"],
    indirect=True,
)
async def test_legacy_handshake_round_trip(connected: Connection) -> None:
    """Clients on a handshake-era protocol keep the read-only surface and an empty trace context.

    From mcp 2.3.0, such clients omit empty ``_meta`` and ``params`` on the wire.
    """
    client, _ = connected
    assert client.initialize_result is not None  # only the legacy initialize handshake sets it
    await client.ping()
    tools = {tool.name for tool in await client.list_tools()}
    assert "get_schema" in tools
    assert "node_delete" not in tools
    result = await client.call_tool("get_schema", {})
    assert json.loads(_text(result.content[0])) == {"TestWidget": "Widget — 東京"}
    untraced = await client.call_tool("get_schema", {"branch": "trace-clean"})
    catalog = json.loads(_text(untraced.content[0]))
    assert json.loads(catalog["TestWidget"]) == {"trace_id": "0" * 32, "span_id": "0" * 16, "tracestate": ""}


async def test_mounted_resource_template_matches_tool_result(connected: Connection) -> None:
    """Mounted templates retain their URI, MIME type and Unicode schema content."""
    client, _ = connected
    templates = await client.list_resource_templates()
    assert "infrahub://schema/{kind}" in {template.uri_template for template in templates}
    resource = await client.read_resource("infrahub://schema/TestWidget")
    result = await client.call_tool("get_schema", {"kind": "TestWidget"})
    assert str(resource[0].uri) == "infrahub://schema/TestWidget"
    assert resource[0].mime_type == "text/plain"
    detail = toon.decode(_text(resource[0]))
    assert detail == toon.decode(result.data)
    assert detail["label"] == "Widget — 東京"
    assert detail["filters"] == [{"filter": "name__value", "type": "String"}]


async def test_resource_error_preserves_session(connected: Connection) -> None:
    """A missing mounted resource returns actionable guidance without closing the session."""
    client, _ = connected
    with pytest.raises(MCPError, match="Schema not found for kind: MissingWidget"):
        await client.read_resource("infrahub://schema/MissingWidget")
    resource = await client.read_resource("infrahub://schema")
    assert json.loads(_text(resource[0])) == {"TestWidget": "Widget — 東京"}


@pytest.mark.parametrize("tool_name", ["node_delete", "reset_session_branch"])
async def test_read_only_denies_direct_write_calls(connected: Connection, tool_name: str) -> None:
    """Hidden write tools cannot be invoked by bypassing discovery."""
    client, _ = connected
    assert tool_name not in {tool.name for tool in await client.list_tools()}
    with pytest.raises(MCPError, match="read-only mode"):
        await client.call_tool(tool_name, {})
    session = await client.call_tool("get_session_info", {})
    assert session.data["has_session_branch"] is False


async def test_invalid_tool_arguments_preserve_session(connected: Connection) -> None:
    """FastMCP rejects an invalid argument before the mounted tool reaches the SDK, as an isError result."""
    client, events = connected
    result = await client.call_tool("query_graphql", {"query": 42}, raise_on_error=False)
    assert result.is_error
    assert "Input should be a valid string" in _text(result.content[0])
    assert "graphql-executed" not in (await AsyncPath(events).read_text(encoding="utf-8")).splitlines()
    assert not (await client.call_tool("get_schema", {})).is_error


async def test_tool_error_does_not_execute_mutation(connected: Connection) -> None:
    """Application errors retain their message and never reach the SDK as mutations."""
    client, events = connected
    result = await client.call_tool(
        "query_graphql", {"query": 'mutation { TestWidgetDelete(id: "example") { ok } }'}, raise_on_error=False
    )
    assert result.is_error
    assert "Mutations are not allowed" in _text(result.content[0])
    assert "graphql-executed" not in (await AsyncPath(events).read_text(encoding="utf-8")).splitlines()


async def test_tool_error_returns_error_result(connected: Connection) -> None:
    """A failed tool call comes back as an isError result the model can read, not a JSON-RPC error."""
    client, _ = connected
    result = await client.call_tool("get_schema", {"kind": "MissingWidget"}, raise_on_error=False)
    assert result.is_error
    text = _text(result.content[0])
    assert text.startswith("Schema not found for kind: MissingWidget.")
    assert "Remediation:" in text
    assert "Traceback" not in text
    assert not (await client.call_tool("get_schema", {})).is_error


async def test_empty_structured_tool_result_is_preserved(connected: Connection) -> None:
    """Empty GraphQL results remain dictionaries when FastMCP hydrates structured content."""
    client, events = connected
    result = await client.call_tool("query_graphql", {"query": "query { TestWidget { count } }"})
    assert not result.is_error
    assert result.structured_content == {}
    assert result.data == {}
    assert "graphql-executed" in (await AsyncPath(events).read_text(encoding="utf-8")).splitlines()


async def test_concurrent_requests_keep_responses_separate(connected: Connection) -> None:
    """Overlapping calls return the response belonging to each request."""
    client, _ = connected
    branches = [f"request-{index}" for index in range(12)]
    results = await asyncio.gather(*(client.call_tool("get_schema", {"branch": branch}) for branch in branches))
    assert [json.loads(_text(result.content[0])) for result in results] == [
        {"TestWidget": branch} for branch in branches
    ]


async def test_cancel_cleans_server_work_and_session_remains_usable(connected: Connection) -> None:
    """Cancellation reaches the server and leaves the same session usable."""
    client, events = connected
    task = asyncio.create_task(client.call_tool("get_schema", {"branch": "slow"}, timeout=30))
    try:
        await _wait_for_event(events, "slow-started")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await _wait_for_event(events, "slow-cleaned")
        result = await client.call_tool("get_schema", {})
        assert json.loads(_text(result.content[0])) == {"TestWidget": "Widget — 東京"}
    finally:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


@pytest.mark.parametrize(
    ("tracestate", "expected_state"),
    [
        pytest.param("vendor=opaque", "vendor=opaque", id="valid"),
        pytest.param("invalid state", "", id="malformed"),
        pytest.param(",".join(f"vendor{index}=" + "x" * 256 for index in range(32)), "", id="oversized"),
    ],
)
async def test_trace_context_reaches_sdk_and_is_cleared(
    connected: Connection, tracestate: str, expected_state: str
) -> None:
    """The real API propagates valid parent IDs and safely rejects bad trace state."""
    client, _ = connected
    trace_id = "1234567890abcdef1234567890abcdef"
    span_id = "1234567890abcdef"
    result = await client.call_tool(
        "get_schema",
        {"branch": "trace-parent"},
        meta={"traceparent": f"00-{trace_id}-{span_id}-01", "tracestate": tracestate},
    )
    catalog = json.loads(_text(result.content[0]))
    assert json.loads(catalog["TestWidget"]) == {
        "trace_id": trace_id,
        "span_id": span_id,
        "tracestate": expected_state,
    }

    untraced = await client.call_tool("get_schema", {"branch": "trace-clean"})
    catalog = json.loads(_text(untraced.content[0]))
    assert json.loads(catalog["TestWidget"]) == {
        "trace_id": "0" * 32,
        "span_id": "0" * 16,
        "tracestate": "",
    }


async def test_concurrent_trace_contexts_stay_separate(connected: Connection) -> None:
    """Overlapping protocol requests retain their own OpenTelemetry context."""
    client, _ = connected
    trace_ids = [f"{index:032x}" for index in range(1, 5)]
    results = await asyncio.gather(
        *(
            client.call_tool(
                "get_schema",
                {"branch": f"trace-{trace_id}"},
                meta={"traceparent": f"00-{trace_id}-1234567890abcdef-01", "tracestate": f"vendor={trace_id}"},
            )
            for trace_id in trace_ids
        )
    )
    contexts = [json.loads(json.loads(_text(result.content[0]))["TestWidget"]) for result in results]
    assert contexts == [
        {"trace_id": trace_id, "span_id": "1234567890abcdef", "tracestate": f"vendor={trace_id}"}
        for trace_id in trace_ids
    ]


def _end_infrahub_task(events: Path, task_id: str) -> None:
    """Make the SDK double report that this Infrahub task has completed."""
    events.with_name(task_id).touch()


async def test_waiting_tool_returns_a_task_handle_before_its_result(connected: Connection) -> None:
    """A client that declares MCP tasks is not blocked, and reads the result once Infrahub has finished."""
    client, events = connected
    task_id = str(uuid4())
    handle = await call_tool_task(client, "wait_for_task", {"task_id": task_id})
    await _wait_for_event(events, "infrahub-task-read")
    assert (await handle.status()).status == "working"

    _end_infrahub_task(events, task_id)
    result = await handle.result()
    assert result.data["finished"] is True
    assert result.data["message"] == "Ran on 3 nodes"


@pytest.mark.parametrize(
    "connected",
    [
        ("stdio", "legacy"),
        ("streamable-http", "legacy"),
        ("stdio", "auto-without-tasks"),
        ("streamable-http", "auto-without-tasks"),
    ],
    ids=["stdio-legacy", "streamable-http-legacy", "stdio-without-tasks", "streamable-http-without-tasks"],
    indirect=True,
)
async def test_waiting_tool_answers_in_the_request_without_mcp_tasks(connected: Connection) -> None:
    """A client that does not support MCP tasks gets the result as the answer to its request."""
    client, events = connected
    task_id = str(uuid4())
    # The session raises when the answer is a task handle, which the client would follow silently.
    call = asyncio.create_task(client.session.call_tool("wait_for_task", {"task_id": task_id}))
    await _wait_for_event(events, "infrahub-task-read")
    assert not call.done()

    _end_infrahub_task(events, task_id)
    result = (await call).structured_content
    assert result is not None
    assert result["finished"] is True
    assert result["message"] == "Ran on 3 nodes"


@pytest.mark.parametrize("infrahub_answers", [True, False], ids=["endless-infrahub-task", "unanswered-query"])
async def test_server_exits_while_a_task_waits(connected: Connection, infrahub_answers: bool) -> None:
    """A task that waits for Infrahub does not delay the exit, which the fixture verifies."""
    client, events = connected
    task_id = str(uuid4())
    if not infrahub_answers:
        events.with_name(f"{task_id}-unanswered").touch()
    handle = await call_tool_task(client, "wait_for_task", {"task_id": task_id})
    await _wait_for_event(events, "infrahub-task-read")
    assert (await handle.status()).status == "working"


@pytest.mark.parametrize("connected", [("streamable-http", "auto")], ids=["streamable-http"], indirect=True)
async def test_task_result_is_readable_from_a_new_connection(connected: Connection) -> None:
    """A client that lost its connection during the wait still gets the result of its task."""
    client, events = connected
    assert isinstance(client.transport, StreamableHttpTransport)
    task_id = str(uuid4())
    async with Client(client.transport.url, timeout=5) as lost_client:
        lost_handle = await call_tool_task(lost_client, "wait_for_task", {"task_id": task_id})
        await _wait_for_event(events, "infrahub-task-read")

    _end_infrahub_task(events, task_id)
    result = await ToolTask(client, "wait_for_task", lost_handle.create_result).result()
    assert result.data["finished"] is True
    assert result.data["message"] == "Ran on 3 nodes"


_WIDGET_CREATED = "infrahub.node.created"
_WIDGETS = {"kind": "TestWidget"}


def _create_widget(events: Path, time: datetime | None = None) -> str:
    """Make the SDK double return an event for a new widget, and return the ID of this widget."""
    node_id = str(uuid4())
    event = {
        "id": str(uuid4()),
        "event": _WIDGET_CREATED,
        "occurred_at": (time or datetime.now(UTC)).isoformat(),
        "branch": "main",
        "account_id": None,
        "primary_node": {"id": node_id, "kind": "TestWidget"},
        "attributes": [],
        "relationships": [],
    }
    with events.with_name("infrahub-events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(f"{json.dumps(event)}\n")
    return node_id


async def test_event_types_are_listed(connected: Connection) -> None:
    """A client can view which changes in Infrahub it can subscribe to, and with which arguments."""
    client, _ = connected
    event_types = {event_type.name: event_type for event_type in await list_events(client)}
    assert {_WIDGET_CREATED, "infrahub.branch.merged", "infrahub.proposed_change.merged"} <= set(event_types)
    assert all(event_type.delivery == ["poll"] for event_type in event_types.values())
    assert event_types[_WIDGET_CREATED].input_schema["required"] == ["kind"]


async def test_poll_returns_the_changes_since_the_previous_poll(connected: Connection) -> None:
    """The first poll returns only a cursor, and a poll with this cursor returns what was changed after it."""
    client, events = connected
    _create_widget(events)
    first = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS)
    assert first.events == []
    assert first.cursor
    assert first.next_poll_ms == 30_000

    node_id = _create_widget(events)
    second = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS, cursor=first.cursor)
    assert [event.data for event in second.events] == [
        {"node_id": node_id, "kind": "TestWidget", "branch": "main", "account_id": None}
    ]
    third = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS, cursor=second.cursor)
    assert third.events == []


@pytest.mark.parametrize("transport_name", ["stdio", "streamable-http"])
async def test_subscription_continues_after_a_restart_of_the_server(
    transport_name: str, tmp_path: Path, unused_tcp_port: int
) -> None:
    """Another server process continues from the cursor of the client: no event is missing or returned twice."""
    events = tmp_path / "events.txt"
    async with _serve(transport_name, "auto", events, unused_tcp_port) as client:
        start = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS)
        same_time = datetime.now(UTC)
        node_ids = [_create_widget(events, same_time), _create_widget(events, same_time)]
        before = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS, cursor=start.cursor, max_events=1)
    assert len(before.events) == 1
    assert before.has_more is True

    node_ids.append(_create_widget(events))
    async with _serve(transport_name, "auto", tmp_path / "events-after-restart.txt", unused_tcp_port) as client:
        after = await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS, cursor=before.cursor)
    assert [event.data["node_id"] for event in (*before.events, *after.events)] == node_ids
    assert after.has_more is False
    assert after.truncated is False


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        pytest.param({"kind": "MissingWidget"}, "Schema not found for kind: MissingWidget", id="unknown-kind"),
        pytest.param(
            {"kind": "TestWidget", "node_id": "widget-1"}, "'widget-1' is not an ID of Infrahub", id="name-as-id"
        ),
    ],
)
async def test_wrong_event_argument_preserves_session(
    connected: Connection, arguments: dict[str, str], message: str
) -> None:
    """A subscription with a wrong argument is refused with the reason, and the client can correct it."""
    client, _ = connected
    with pytest.raises(MCPError, match=message) as error:
        await poll_events_mcp(client, _WIDGET_CREATED, arguments)
    assert error.value.code == INVALID_PARAMS
    assert (await poll_events_mcp(client, _WIDGET_CREATED, _WIDGETS)).cursor
