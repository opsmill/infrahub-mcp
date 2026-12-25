"""Tests for the tools that run as MCP tasks, through a FastMCP server and its clients.

``_server`` builds a server as ``infrahub_mcp.server`` does, with the tools of one test.
An in-memory client sends no HTTP header, so the tests of the passthrough modes use
``_serve_http``, which runs the same server behind its ASGI application in this process.
"""

import asyncio
import base64
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from contextvars import copy_context
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import httpx2
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp_tasks import ToolTask, call_tool_task
from fastmcp_tasks.client import _send_cancel, _send_get, _send_update
from infrahub_sdk.exceptions import (
    AuthenticationError,
    GraphQLError,
    JsonDecodeError,
    RateLimitError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    URLNotFoundError,
)
from mcp import MCPError
from starlette.middleware import Middleware

from infrahub_mcp import mcp_tasks
from infrahub_mcp.auth import get_passthrough_basic, get_passthrough_token
from infrahub_mcp.config import AuthMode, ServerConfig
from infrahub_mcp.connection import MISSING_BASIC_MSG, MISSING_TOKEN_MSG
from infrahub_mcp.context import AppContext, get_app_context, publish_app_context, runs_as_task
from infrahub_mcp.mcp_tasks import (
    REQUEST_WAIT_SECONDS,
    RUNS_AS_TASK,
    InfrahubTasksExtension,
    Wait,
    infrahub_client,
)
from infrahub_mcp.server import _CredentialsPassthroughASGI
from infrahub_mcp.session_branch import get_session_branch, resolve_session_branch
from tests.unit.conftest import make_app_context

_ADDRESS = "http://infrahub.test"
_CONNECTION_ERRORS = [
    ServerNotReachableError(address=_ADDRESS),
    ServerNotResponsiveError(url=f"{_ADDRESS}/graphql", timeout=60),
    httpx.ConnectError("connection refused"),
]
_UNUSABLE_ANSWERS = [
    JsonDecodeError(url=f"{_ADDRESS}/graphql", content="<html>502 Bad Gateway</html>"),
    KeyError("data"),
    RateLimitError(url=f"{_ADDRESS}/graphql", attempts=1),
    httpx.ReadError("connection lost"),
    URLNotFoundError(url=f"{_ADDRESS}/graphql/main"),
]
_OUTAGE_ERRORS = [*_CONNECTION_ERRORS, *_UNUSABLE_ANSWERS]


def _status_error(status: int) -> httpx.HTTPStatusError:
    response = httpx.Response(status, request=httpx.Request("POST", f"{_ADDRESS}/api/auth/refresh"))
    return httpx.HTTPStatusError(f"status {status}", request=response.request, response=response)


def _login_error(status: int) -> AuthenticationError:
    """Return the error of the SDK when Infrahub does not renew a login that has expired."""
    error = AuthenticationError("Expired Signature")
    error.__cause__ = _status_error(status)
    return error


Tool = Callable[..., Awaitable[Any]]
Connect = Callable[[dict[str, str]], Client]


@pytest.fixture(autouse=True)
def _infrahub_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep a developer's Infrahub credentials out of the clients that the passthrough modes create."""
    for name in ("INFRAHUB_API_TOKEN", "INFRAHUB_USERNAME", "INFRAHUB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INFRAHUB_ADDRESS", _ADDRESS)


def _server(app_ctx: AppContext, *tools: Tool, request_tool: Tool | None = None) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncGenerator[AppContext]:
        publish_app_context(app_ctx)
        yield app_ctx

    server = FastMCP("test", lifespan=lifespan)
    server.add_extension(InfrahubTasksExtension(app_ctx.config))
    for tool in tools:
        server.tool(task=RUNS_AS_TASK)(tool)
    if request_tool is not None:
        server.tool(request_tool)
    return server


@asynccontextmanager
async def _serve_http(app_ctx: AppContext, *tools: Tool, request_tool: Tool | None = None) -> AsyncGenerator[Connect]:
    """Run the server over HTTP, and yield a function that builds a client with the given headers."""
    app = _server(app_ctx, *tools, request_tool=request_tool).http_app(
        middleware=[Middleware(_CredentialsPassthroughASGI, header=app_ctx.config.token_passthrough_header)]
    )

    def http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **options: Any,
    ) -> httpx2.AsyncClient:
        transport = httpx2.ASGITransport(app=app)
        return httpx2.AsyncClient(transport=transport, headers=headers, timeout=timeout, auth=auth, **options)

    def connect(headers: dict[str, str]) -> Client:
        return Client(
            StreamableHttpTransport("http://127.0.0.1/mcp", headers=headers, httpx_client_factory=http_client)
        )

    async with app.lifespan(app):
        yield connect


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _basic(username: str, password: str) -> dict[str, str]:
    return {"Authorization": f"Basic {base64.b64encode(f'{username}:{password}'.encode()).decode()}"}


def _token_passthrough() -> AppContext:
    return make_app_context(config=ServerConfig(auth_mode="token-passthrough"))


class TestTaskOrRequest:
    @pytest.mark.parametrize(("mode", "as_task"), [("auto", True), ("legacy", False)])
    async def test_tool_runs_as_a_task_only_for_a_client_that_declares_tasks(self, mode: str, as_task: bool) -> None:
        sdk_client = MagicMock()
        app_ctx = make_app_context(client=sdk_client)

        async def probe(ctx: Context) -> dict[str, bool]:
            async with infrahub_client(ctx) as client:
                return {
                    "as_task": runs_as_task(ctx),
                    "has_app_context": get_app_context(ctx) is app_ctx,
                    "has_shared_client": client is sdk_client,
                }

        async with Client(_server(app_ctx, probe), mode=mode) as client:
            result = await client.call_tool("probe")

        assert result.data == {"as_task": as_task, "has_app_context": True, "has_shared_client": True}

    def test_app_context_outside_a_request_and_a_task_is_an_error(self) -> None:
        context = copy_context()
        context.run(publish_app_context, make_app_context())

        with pytest.raises(RuntimeError, match="request_context must not be None"):
            context.run(get_app_context, Context(FastMCP("test")))

    def test_app_context_of_a_task_without_a_running_server_is_an_error(self) -> None:
        with pytest.raises(RuntimeError, match="request_context must not be None"):
            get_app_context(Context(FastMCP("test"), task_id="task"))

    async def test_task_state_stays_in_this_process_when_a_shared_store_is_configured(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FASTMCP_DOCKET_URL", "redis://127.0.0.1:1/0")
        app_ctx = make_app_context(client=MagicMock())

        async def probe(ctx: Context) -> bool:
            async with infrahub_client(ctx):
                return runs_as_task(ctx)

        async with Client(_server(app_ctx, probe)) as client:
            result = await client.call_tool("probe")

        assert result.data is True
        assert InfrahubTasksExtension(app_ctx.config).docket_settings.url == "memory://"

    @pytest.mark.parametrize(("task_timeout", "ttl_ms"), [(60, 3_660_000), (86_400, 90_000_000)])
    async def test_result_is_kept_for_one_hour_after_the_longest_wait(self, task_timeout: int, ttl_ms: int) -> None:
        app_ctx = make_app_context(client=MagicMock(), config=ServerConfig(task_timeout=task_timeout))

        async def probe(ctx: Context) -> None:
            async with infrahub_client(ctx):
                pass

        async with Client(_server(app_ctx, probe)) as client:
            task = await call_tool_task(client, "probe")

        assert task.create_result.ttl_ms == ttl_ms


class TestTaskSlots:
    async def test_two_hundred_tasks_run_at_the_same_time_and_the_next_one_waits(self) -> None:
        started: asyncio.Queue[int] = asyncio.Queue()
        released = [asyncio.Event() for _ in range(201)]

        async def hold(number: int) -> None:
            started.put_nowait(number)
            await released[number].wait()

        async with asyncio.timeout(30), Client(_server(make_app_context(client=MagicMock()), hold)) as client:
            for number in range(201):
                await call_tool_task(client, "hold", {"number": number})
            running = [await started.get() for _ in range(200)]
            # Long enough for one more task to start if there were a slot for it.
            await asyncio.sleep(0.5)
            next_one_waits = started.empty()
            released[running[0]].set()
            await started.get()
            for event in released:
                event.set()

        assert next_one_waits


class TestCredentialsInATask:
    @pytest.mark.parametrize(
        ("config", "headers", "expected"),
        [
            pytest.param(
                ServerConfig(auth_mode="token-passthrough"),
                _bearer("alice-token"),
                {"api_token": "alice-token", "username": None, "password": None},
                id="token",
            ),
            pytest.param(
                ServerConfig(auth_mode="basic-passthrough"),
                _basic("alice", "pass:word"),
                {"api_token": None, "username": "alice", "password": "pass:word"},
                id="basic",
            ),
            pytest.param(
                ServerConfig(auth_mode="token-passthrough", token_passthrough_header="X-Infrahub-Token"),  # noqa: S106
                {"X-Infrahub-Token": "alice-token", **_bearer("token-of-a-gateway")},
                {"api_token": "alice-token", "username": None, "password": None},
                id="custom-header",
            ),
        ],
    )
    async def test_task_uses_the_credentials_of_the_request_that_started_it(
        self, config: ServerConfig, headers: dict[str, str], expected: dict[str, str | None]
    ) -> None:
        async def credentials(ctx: Context) -> dict[str, Any]:
            async with infrahub_client(ctx) as client:
                return {
                    "as_task": runs_as_task(ctx),
                    "address": client.address,
                    **client.config.model_dump(include=set(expected)),
                }

        async with (
            _serve_http(make_app_context(config=config), credentials) as connect,
            connect(headers) as client,
        ):
            result = await client.call_tool("credentials")

        assert result.data == {"as_task": True, "address": _ADDRESS, **expected}

    @pytest.mark.parametrize(
        ("auth_mode", "headers"),
        [("token-passthrough", _bearer("alice-token")), ("basic-passthrough", _basic("alice", "secret"))],
    )
    @pytest.mark.parametrize("fails", [False, True])
    async def test_credentials_are_reset_after_the_tool_has_used_them(
        self, auth_mode: AuthMode, headers: dict[str, str], fails: bool
    ) -> None:
        async def leftover(ctx: Context) -> dict[str, bool]:
            try:
                async with infrahub_client(ctx):
                    available = (get_passthrough_token() or get_passthrough_basic()) is not None
                    if fails:
                        raise ServerNotReachableError(address=_ADDRESS)
            except ToolError:
                pass
            return {"during": available, "after": (get_passthrough_token() or get_passthrough_basic()) is not None}

        app_ctx = make_app_context(config=ServerConfig(auth_mode=auth_mode))
        async with _serve_http(app_ctx, leftover) as connect, connect(headers) as client:
            result = await client.call_tool("leftover")

        assert result.data == {"during": True, "after": False}

    async def test_two_callers_at_the_same_time_keep_their_own_credentials(self) -> None:
        both_running = asyncio.Barrier(2)

        async def token(ctx: Context) -> str | None:
            async with infrahub_client(ctx) as client:
                await both_running.wait()
                return client.config.api_token

        async with (
            asyncio.timeout(10),
            _serve_http(_token_passthrough(), token) as connect,
            connect(_bearer("alice-token")) as alice,
            connect(_bearer("bob-token")) as bob,
        ):
            results = await asyncio.gather(alice.call_tool("token"), bob.call_tool("token"))

        assert [result.data for result in results] == ["alice-token", "bob-token"]

    @pytest.mark.parametrize(
        ("auth_mode", "headers", "message"),
        [
            ("token-passthrough", _basic("alice", "secret"), MISSING_TOKEN_MSG),
            ("basic-passthrough", _bearer("alice-token"), MISSING_BASIC_MSG),
        ],
    )
    async def test_credentials_of_the_wrong_type_give_a_readable_error(
        self, auth_mode: AuthMode, headers: dict[str, str], message: str
    ) -> None:
        async def probe(ctx: Context) -> None:
            async with infrahub_client(ctx):
                pass

        app_ctx = make_app_context(config=ServerConfig(auth_mode=auth_mode))
        async with _serve_http(app_ctx, probe) as connect, connect(headers) as client:
            with pytest.raises(ToolError) as error:
                await client.call_tool("probe")

        assert str(error.value) == message

    @pytest.mark.parametrize(
        ("auth_mode", "message"),
        [("token-passthrough", MISSING_TOKEN_MSG), ("basic-passthrough", MISSING_BASIC_MSG)],
    )
    async def test_missing_credentials_give_a_readable_error(self, auth_mode: AuthMode, message: str) -> None:
        publish_app_context(make_app_context(config=ServerConfig(auth_mode=auth_mode)))

        with pytest.raises(ToolError) as error:
            async with infrahub_client(Context(FastMCP("test"), task_id="task")):
                pass

        assert str(error.value) == message

    @pytest.mark.parametrize(
        ("auth_mode", "headers", "other_headers", "other_branch"),
        [
            pytest.param("token-passthrough", _bearer("alice-token"), _bearer("bob-token"), None, id="own-credentials"),
            pytest.param("none", {}, {}, "mcp/alice", id="shared-credentials"),
        ],
    )
    async def test_task_finds_the_session_branch_of_its_caller(
        self,
        monkeypatch: pytest.MonkeyPatch,
        auth_mode: AuthMode,
        headers: dict[str, str],
        other_headers: dict[str, str],
        other_branch: str | None,
    ) -> None:
        sdk_client = MagicMock()
        sdk_client.branch.create = AsyncMock()
        sdk_client.branch.all = AsyncMock(return_value={"main": SimpleNamespace(name="main", is_default=True)})
        monkeypatch.setattr("infrahub_mcp.connection.InfrahubClient", MagicMock(return_value=sdk_client))
        config = ServerConfig(auth_mode=auth_mode, branch_pattern="mcp/alice")

        async def write(ctx: Context) -> str:
            return await resolve_session_branch(ctx)

        async def session_branch(ctx: Context) -> str | None:
            async with infrahub_client(ctx):
                return get_session_branch(ctx)

        app_ctx = make_app_context(client=sdk_client, config=config)
        async with (
            _serve_http(app_ctx, session_branch, request_tool=write) as connect,
            connect(headers) as alice,
            connect(other_headers) as other,
        ):
            await alice.call_tool("write")
            found = await alice.call_tool("session_branch")
            found_by_other = await other.call_tool("session_branch")

        assert found.data == "mcp/alice"
        assert found_by_other.data == other_branch


_TASK_METHODS = [
    pytest.param(_send_get, id="tasks/get"),
    pytest.param(_send_cancel, id="tasks/cancel"),
    pytest.param(lambda session, task_id: _send_update(session, task_id, {}), id="tasks/update"),
]


async def _protocol_error(call: Awaitable[Any]) -> tuple[int, str] | None:
    """Return the code and message of the error that a request gets, or ``None`` when it succeeds."""
    try:
        await call
    except MCPError as error:
        return error.code, error.message
    return None


class TestTaskOwner:
    """In the passthrough modes, only the caller that started a task can reach it."""

    @pytest.mark.parametrize("send", _TASK_METHODS)
    @pytest.mark.parametrize(
        ("auth_mode", "headers", "other_headers"),
        [
            pytest.param("token-passthrough", _bearer("alice-token"), _bearer("bob-token"), id="other-token"),
            pytest.param("token-passthrough", _bearer("alice-token"), {}, id="no-token"),
            pytest.param("basic-passthrough", _basic("alice", "secret"), _basic("bob", "secret"), id="other-user"),
        ],
    )
    async def test_task_of_another_caller_looks_like_an_unknown_task(
        self, send: Tool, auth_mode: AuthMode, headers: dict[str, str], other_headers: dict[str, str]
    ) -> None:
        released = asyncio.Event()

        async def hold() -> str:
            await released.wait()
            return "done"

        app_ctx = make_app_context(config=ServerConfig(auth_mode=auth_mode))
        async with (
            asyncio.timeout(10),
            _serve_http(app_ctx, hold) as connect,
            connect(headers) as owner,
            connect(other_headers) as other,
        ):
            task = await call_tool_task(owner, "hold")
            error_of_other = await _protocol_error(send(other.session, task.task_id))
            error_of_unknown_id = await _protocol_error(send(owner.session, "unknown-id"))
            status = await task.status()
            released.set()
            result = await task.result()

        assert error_of_other == (-32602, f"Task {task.task_id} not found")
        assert error_of_unknown_id == (-32602, "Task unknown-id not found")
        assert status.status == "working"
        assert result.data == "done"

    async def test_owner_stops_the_tool_when_it_cancels_the_task(self) -> None:
        running = asyncio.Event()
        stopped = asyncio.Event()

        async def hold() -> None:
            running.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        async with (
            asyncio.timeout(10),
            _serve_http(_token_passthrough(), hold) as connect,
            connect(_bearer("alice-token")) as owner,
        ):
            task = await call_tool_task(owner, "hold")
            await running.wait()
            await task.cancel()
            await stopped.wait()
            status = await task.wait()

        assert status.status == "cancelled"

    @pytest.mark.parametrize(("auth_mode", "headers"), [("token-passthrough", _bearer("alice-token")), ("none", {})])
    async def test_caller_gets_its_result_after_it_connects_again(
        self, auth_mode: AuthMode, headers: dict[str, str]
    ) -> None:
        async def answer() -> str:
            await asyncio.sleep(0)
            return "done"

        app_ctx = make_app_context(client=MagicMock(), config=ServerConfig(auth_mode=auth_mode))
        async with _serve_http(app_ctx, answer) as connect:
            async with connect(headers) as first_connection:
                task = await call_tool_task(first_connection, "answer")
            async with connect(headers) as second_connection:
                result = await ToolTask(second_connection, "answer", task.create_result).result()

        assert result.data == "done"

    async def test_only_the_newest_tasks_are_kept_when_too_many_were_started(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mcp_tasks, "_MAX_TASK_OWNERS", 2)

        async def answer() -> str:
            await asyncio.sleep(0)
            return "done"

        async with (
            _serve_http(_token_passthrough(), answer) as connect,
            connect(_bearer("alice-token")) as owner,
            connect({}) as anonymous,
        ):
            tasks = [await call_tool_task(owner, "answer") for _ in range(3)]
            for client in (owner, anonymous):
                with pytest.raises(MCPError, match="not found"):
                    await ToolTask(client, "answer", tasks[0].create_result).result()
            results = [(await task.result()).data for task in tasks[1:]]

        assert results == ["done", "done"]


class TestErrorsInATask:
    @pytest.mark.parametrize(
        ("error", "message"),
        [
            pytest.param(
                ServerNotReachableError(address=_ADDRESS),
                f"Infrahub is unreachable at {_ADDRESS}. Check that the instance is running.",
                id="unreachable",
            ),
            pytest.param(
                ServerNotResponsiveError(url=f"{_ADDRESS}/graphql"),
                f"Infrahub is not responding: Unable to read from '{_ADDRESS}/graphql'. "
                "Check that the instance is running and not overloaded.",
                id="no-answer",
            ),
            pytest.param(
                AuthenticationError("The token has expired"),
                "Infrahub returned a 401 Unauthorized error — The token has expired. "
                "Check your credentials (API token, username/password, or passthrough header).",
                id="refused-credentials",
            ),
            pytest.param(
                ToolError("Infrahub has no task with this ID."), "Infrahub has no task with this ID.", id="tool-error"
            ),
        ],
    )
    async def test_client_gets_a_message_that_says_what_to_do(self, error: Exception, message: str) -> None:
        async def fail(ctx: Context) -> None:
            async with infrahub_client(ctx):
                raise error

        async with Client(_server(make_app_context(client=MagicMock()), fail)) as client:
            task = await call_tool_task(client, "fail")
            with pytest.raises(ToolError) as raised:
                await task.result()

        assert str(raised.value) == message

    async def test_error_that_is_not_about_the_connection_is_not_changed(self) -> None:
        publish_app_context(make_app_context(client=MagicMock()))
        error = GraphQLError(errors=[{"message": "Field 'x' does not exist"}])

        with pytest.raises(GraphQLError) as raised:
            async with infrahub_client(Context(FastMCP("test"), task_id="task")):
                raise error

        assert raised.value is error


class _Clock:
    """Replaces the ``time`` module, so that a test can move to any moment of a wait."""

    def __init__(self) -> None:
        self.now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(mcp_tasks, "time", fake)
    return fake


def _wait_in_task(app_ctx: AppContext) -> Wait:
    publish_app_context(app_ctx)
    return Wait(Context(FastMCP("test"), task_id="task"))


def _wait_in_request(app_ctx: AppContext) -> Wait:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = app_ctx
    return Wait(ctx)


class TestWaitLimit:
    @pytest.mark.parametrize(
        ("start_wait", "limit"),
        [pytest.param(_wait_in_request, 50, id="request"), pytest.param(_wait_in_task, 7200, id="task")],
    )
    async def test_wait_is_over_at_its_limit(
        self, clock: _Clock, start_wait: Callable[[AppContext], Wait], limit: int
    ) -> None:
        wait = start_wait(make_app_context(config=ServerConfig(task_timeout=7200)))

        clock.now += limit - 0.01
        async with asyncio.timeout(5):
            before_limit = await wait.pause(3600)
        clock.now += 0.01
        at_limit = await wait.pause(3600)

        assert before_limit is True
        assert at_limit is False

    async def test_pause_ends_at_once_when_the_server_stops(self) -> None:
        app_ctx = make_app_context()
        wait = _wait_in_request(app_ctx)

        async with asyncio.timeout(5):
            pause = asyncio.create_task(wait.pause(40))
            await asyncio.sleep(0)
            app_ctx.stopping.set()
            interrupted = await pause
            next_pause = await wait.pause(40)

        assert interrupted is False
        assert next_pause is False

    async def test_server_stops_without_waiting_for_the_tool_to_reach_its_limit(self) -> None:
        waiting = asyncio.Event()
        pauses: list[bool] = []

        async def wait_long(ctx: Context) -> None:
            wait = Wait(ctx)
            waiting.set()
            pauses.append(await wait.pause(3600))

        async with asyncio.timeout(10):
            async with Client(_server(make_app_context(client=MagicMock()), wait_long)) as client:
                await call_tool_task(client, "wait_long")
                await waiting.wait()
                stopped_at = time.monotonic()
            shutdown_seconds = time.monotonic() - stopped_at

        assert pauses == [False]
        assert shutdown_seconds < 5


class TestWaitReport:
    async def test_message_is_the_status_message_of_the_task(self) -> None:
        reported = asyncio.Event()
        released = asyncio.Event()

        async def work(ctx: Context) -> None:
            await Wait(ctx).report("Execute generator gen-ok: running")
            reported.set()
            await released.wait()

        async with asyncio.timeout(10), Client(_server(make_app_context(client=MagicMock()), work)) as client:
            task = await call_tool_task(client, "work")
            await reported.wait()
            status = await task.status()
            released.set()

        assert (status.status, status.status_message) == ("working", "Execute generator gen-ok: running")

    async def test_message_is_a_progress_notification_of_the_request(self) -> None:
        messages: list[str | None] = []

        async def on_progress(progress: float, total: float | None, message: str | None) -> None:  # noqa: RUF029
            messages.append(message)

        async def work(ctx: Context) -> None:
            await Wait(ctx).report("Execute generator gen-ok: running")

        async with Client(_server(make_app_context(client=MagicMock()), work), mode="legacy") as client:
            await client.call_tool("work", progress_handler=on_progress)

        assert messages == ["Execute generator gen-ok: running"]


def _infrahub(*answers: dict[str, Any] | Exception) -> MagicMock:
    """Stand in for the SDK client: each query gets the next answer."""
    return MagicMock(execute_graphql=AsyncMock(side_effect=answers))


def _graphql_error(*statuses: int) -> GraphQLError:
    """Build the error for an answer of Infrahub that has one error with each HTTP status."""
    return GraphQLError(
        errors=[
            {"message": "Query failed", "extensions": {"code": "UNDEFINED_ERROR", "http_status": status, "data": {}}}
            for status in statuses
        ]
    )


class _SilentInfrahub:
    """An Infrahub that receives a query of ``client`` and never answers it."""

    def __init__(self) -> None:
        self.client = MagicMock(execute_graphql=self._hold)
        self.received = asyncio.Event()
        self.dropped = False

    async def _hold(self, **_: Any) -> None:
        self.received.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.dropped = True


class TestWaitQuery:
    @pytest.mark.parametrize(
        "error", [*_OUTAGE_ERRORS, _login_error(503), _status_error(503)], ids=lambda error: type(error).__name__
    )
    async def test_outage_after_a_first_answer_does_not_end_the_wait(self, error: Exception) -> None:
        wait = _wait_in_request(make_app_context())
        client = _infrahub({"read": 1}, error, {"read": 2})

        assert [await wait.query(client, "{ read }", {}) for _ in range(3)] == [{"read": 1}, None, {"read": 2}]

    @pytest.mark.parametrize("error", [_login_error(401), _login_error(403), _status_error(401)], ids=repr)
    async def test_refused_login_ends_the_wait(self, error: Exception) -> None:
        wait = _wait_in_request(make_app_context())
        client = _infrahub({"read": 1}, error)
        await wait.query(client, "{ read }", {})

        with pytest.raises(type(error)):
            await wait.query(client, "{ read }", {})

    @pytest.mark.parametrize("answered_before", [True, False])
    async def test_query_without_an_answer_ends_with_the_wait(
        self, monkeypatch: pytest.MonkeyPatch, *, answered_before: bool
    ) -> None:
        """A client gives up on a request after 60 seconds, and the SDK waits that long for an answer."""
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(mcp_tasks, "_LAST_ANSWER_SECONDS", 0.05)
        wait = _wait_in_request(make_app_context())
        infrahub = _SilentInfrahub()
        if answered_before:
            await wait.query(_infrahub({"read": 1}), "{ read }", {})

        async with asyncio.timeout(5):
            if answered_before:
                assert await wait.query(infrahub.client, "{ read }", {}) is None
            else:
                with pytest.raises(ServerNotResponsiveError):
                    await wait.query(infrahub.client, "{ read }", {})

        assert infrahub.dropped

    @pytest.mark.parametrize("error", _CONNECTION_ERRORS, ids=lambda error: type(error).__name__)
    async def test_connection_error_is_raised_when_infrahub_has_never_answered(self, error: Exception) -> None:
        wait = _wait_in_request(make_app_context())

        with pytest.raises(type(error)) as raised:
            await wait.query(_infrahub(error), "{ read }", {})

        assert raised.value is error

    @pytest.mark.parametrize("error", _UNUSABLE_ANSWERS, ids=lambda error: type(error).__name__)
    async def test_unusable_answer_gives_a_readable_error_when_infrahub_has_never_answered(
        self, error: Exception
    ) -> None:
        """No other code turns these errors into a message that says what to do."""
        wait = _wait_in_request(make_app_context())

        with pytest.raises(ToolError) as raised:
            await wait.query(_infrahub(error), "{ read }", {})

        assert str(raised.value) == (
            f"Infrahub gave no usable answer ({type(error).__name__}). "
            "Check that INFRAHUB_ADDRESS is correct and that the instance is running."
        )

    @pytest.mark.parametrize(
        ("outage", "raised"),
        [
            pytest.param(ServerNotReachableError(address=_ADDRESS), ServerNotReachableError, id="unreachable"),
            pytest.param(KeyError("data"), ToolError, id="unusable-answer"),
            pytest.param(_graphql_error(503), GraphQLError, id="failure-of-infrahub"),
        ],
    )
    async def test_outage_ends_the_wait_two_minutes_after_the_last_answer(
        self, clock: _Clock, outage: Exception, raised: type[Exception]
    ) -> None:
        wait = _wait_in_task(make_app_context())
        client = _infrahub({"read": 1}, outage, {"read": 2}, outage, outage)

        answers = []
        for seconds in (0, 100, 10, 120):
            clock.now += seconds
            answers.append(await wait.query(client, "{ read }", {}))
        clock.now += 1
        with pytest.raises(raised):
            await wait.query(client, "{ read }", {})

        assert answers == [{"read": 1}, None, {"read": 2}, None]

    @pytest.mark.parametrize("error", [_graphql_error(500), _graphql_error(503, 504)], ids=["one-error", "two-errors"])
    async def test_failure_of_infrahub_is_an_outage_for_a_query_that_already_worked(self, error: GraphQLError) -> None:
        wait = _wait_in_request(make_app_context())
        client = _infrahub({"read": 1}, error, {"read": 2})

        assert [await wait.query(client, "{ read }", {}) for _ in range(3)] == [{"read": 1}, None, {"read": 2}]

    async def test_failure_of_infrahub_is_raised_for_a_query_that_never_worked(self) -> None:
        """Infrahub answers a query that its version does not support with the status 500 too."""
        wait = _wait_in_request(make_app_context())
        error = _graphql_error(500)
        client = _infrahub({"read": 1}, error)
        await wait.query(client, "{ read }", {})

        with pytest.raises(GraphQLError) as raised:
            await wait.query(client, "{ other }", {})

        assert raised.value is error

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(_graphql_error(403), id="refused"),
            pytest.param(_graphql_error(500, 403), id="refused-in-part"),
            pytest.param(GraphQLError(errors=[{"message": "Permission denied"}]), id="no-extensions"),
            pytest.param(GraphQLError(errors=[{"message": "Failed", "extensions": None}]), id="null-extensions"),
            pytest.param(GraphQLError(errors=[]), id="no-error"),
        ],
    )
    async def test_error_in_the_query_is_raised_after_an_answer(self, error: GraphQLError) -> None:
        wait = _wait_in_request(make_app_context())
        client = _infrahub({"read": 1}, error)
        await wait.query(client, "{ read }", {})

        with pytest.raises(GraphQLError) as raised:
            await wait.query(client, "{ read }", {})

        assert raised.value is error

    async def test_pending_query_is_dropped_when_the_server_stops(self) -> None:
        app_ctx = make_app_context()
        infrahub = _SilentInfrahub()

        async with asyncio.timeout(5):
            query = asyncio.create_task(_wait_in_request(app_ctx).query(infrahub.client, "{ read }", {}))
            await infrahub.received.wait()
            app_ctx.stopping.set()
            with pytest.raises(ToolError) as raised:
                await query

        assert infrahub.dropped
        assert str(raised.value) == (
            "The MCP server is stopping. Call the tool again when it is back: the operation in Infrahub continues."
        )

    async def test_pending_query_is_dropped_when_the_tool_call_is_cancelled(self) -> None:
        infrahub = _SilentInfrahub()

        async with asyncio.timeout(5):
            query = asyncio.create_task(_wait_in_request(make_app_context()).query(infrahub.client, "{ read }", {}))
            await infrahub.received.wait()
            query.cancel()
            with pytest.raises(asyncio.CancelledError):
                await query

        assert infrahub.dropped


class TestUntilStopping:
    async def test_gives_the_answer_of_any_request(self) -> None:
        async def default_branch() -> str:
            await asyncio.sleep(0)
            return "main"

        assert await _wait_in_request(make_app_context()).until_stopping(default_branch()) == "main"

    @pytest.mark.parametrize("error", _UNUSABLE_ANSWERS, ids=lambda error: type(error).__name__)
    async def test_unusable_answer_gives_a_readable_error(self, error: Exception) -> None:
        async def fail() -> None:
            await asyncio.sleep(0)
            raise error

        with pytest.raises(ToolError, match=rf"^Infrahub gave no usable answer \({type(error).__name__}\)\. Check"):
            await _wait_in_request(make_app_context()).until_stopping(fail())

    async def test_error_of_the_request_is_raised_as_it_is(self) -> None:
        error = ServerNotReachableError(address=_ADDRESS)

        async def fail() -> None:
            await asyncio.sleep(0)
            raise error

        with pytest.raises(ServerNotReachableError) as raised:
            await _wait_in_request(make_app_context()).until_stopping(fail())

        assert raised.value is error

    async def test_request_sent_after_the_stop_is_dropped(self) -> None:
        app_ctx = make_app_context()
        app_ctx.stopping.set()
        infrahub = _SilentInfrahub()

        async with asyncio.timeout(5):
            with pytest.raises(ToolError, match="The MCP server is stopping"):
                await _wait_in_request(app_ctx).until_stopping(infrahub.client.execute_graphql())

        assert infrahub.dropped


class TestQueryUntilAnswer:
    async def test_asks_again_after_an_outage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "_RETRY_SECONDS", 0.001)
        wait = _wait_in_request(make_app_context())
        outage = ServerNotReachableError(address=_ADDRESS)
        client = _infrahub({"read": 1}, outage, outage, {"read": 2})
        await wait.query(client, "{ read }", {})

        assert await wait.query_until_answer(client, "{ read }", {"id": "a"}) == {"read": 2}
        assert client.execute_graphql.await_args.kwargs["variables"] == {"id": "a"}

    async def test_gives_none_when_the_wait_is_over_before_infrahub_answers(self, clock: _Clock) -> None:
        wait = _wait_in_request(make_app_context())
        client = _infrahub({"read": 1}, ServerNotReachableError(address=_ADDRESS))
        await wait.query(client, "{ read }", {})
        clock.now += REQUEST_WAIT_SECONDS

        assert await wait.query_until_answer(client, "{ read }", {}) is None

    async def test_error_in_the_query_is_raised(self) -> None:
        wait = _wait_in_request(make_app_context())

        with pytest.raises(GraphQLError):
            await wait.query_until_answer(_infrahub(_graphql_error(500)), "{ read }", {})
