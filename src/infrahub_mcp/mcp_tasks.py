"""MCP tasks: tool calls that wait for Infrahub without blocking the agent.

A client that declares the ``io.modelcontextprotocol/tasks`` extension gets a task
handle as the answer to such a tool call, and reads the result later. The tool then
runs in a worker inside this process, without a request. For any other client the
same tool runs inside the request, so its waiting time is short.

This module owns:

- ``InfrahubTasksExtension``: the settings of the task worker, its shutdown, and who can read a task.
- ``infrahub_client``: the caller's Infrahub client, in a request and in a task.
- ``Wait``: how long one tool call waits, and what it reports meanwhile.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, NoReturn, override

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from fastmcp.utilities.tasks import TaskConfig
from fastmcp_tasks import TasksExtension
from fastmcp_tasks.models import CreateTaskResult
from httpx import HTTPStatusError, TransportError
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
from mcp_types import INVALID_PARAMS

from infrahub_mcp.auth import get_caller_identity, passthrough_credentials
from infrahub_mcp.connection import connection_error_message, get_client, is_passthrough
from infrahub_mcp.context import get_app_context, get_published_app_context, runs_as_task

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable, Coroutine, Sequence

    from fastmcp import Context
    from fastmcp.server.extensions import MethodBinding, ToolCallContinuation, ToolCallOutcome
    from infrahub_sdk.client import InfrahubClient
    from mcp.server.context import ServerRequestContext
    from mcp_types import CallToolRequestParams

    from infrahub_mcp.config import ServerConfig

# Many MCP clients give up on a request after 60 seconds.
REQUEST_WAIT_SECONDS = 50.0
# Time after the end of a wait to read a result that is ready. The sum must stay below 60 seconds.
_LAST_ANSWER_SECONDS = 5.0
RESULT_RETENTION = timedelta(hours=1)
# A task that waits for Infrahub uses almost no CPU but holds a slot until it ends.
_TASK_SLOTS = 200
# Limits the memory used. A caller whose task is no longer listed calls the tool again.
_MAX_TASK_OWNERS = 10_000
# An Infrahub upgrade or restart must not end a wait that has already started.
_MAX_OUTAGE_SECONDS = 120.0
# KeyError: the SDK reads ``data`` from any JSON body, including a proxy's error page.
# URLNotFoundError: some proxies answer 404 while no Infrahub server is behind them.
_OUTAGE_ERRORS = (
    JsonDecodeError,
    KeyError,
    RateLimitError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    TransportError,
    URLNotFoundError,
)

# Many tool calls can wait at the same time, so a long wait reads less often.
_POLL_SECONDS = 5.0
_SLOW_POLL_SECONDS = 15.0
_SLOW_POLL_AFTER_SECONDS = 60.0

_SERVER_ERROR = HTTPStatus.INTERNAL_SERVER_ERROR
_RETRY_SECONDS = 5.0
_STOPPING_MSG = "The MCP server is stopping. Call the tool again when it is back: the operation in Infrahub continues."

# ``optional``: a client that does not declare the extension runs the tool inside the request.
RUNS_AS_TASK = TaskConfig(mode="optional", poll_interval=timedelta(seconds=10))


class InfrahubTasksExtension(TasksExtension):
    """FastMCP tasks extension with two additions.

    - It ends the waiting tool calls when the server stops. FastMCP waits for the
      running tasks before it exits, and a task can wait for ``task_timeout`` seconds.
    - In the passthrough modes, it limits a task to the caller that started it. FastMCP
      does so only for the tokens of an MCP auth provider. Without one, anyone with the
      ID of a task could read its result or cancel it. The owners are kept in memory, as
      the tasks are.
    """

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(
            # Never a shared store: the state of a task includes the caller's HTTP headers.
            url="memory://",
            concurrency=_TASK_SLOTS,
            execution_ttl=timedelta(seconds=config.task_timeout) + RESULT_RETENTION,
        )
        self._checks_owner = is_passthrough(config.auth_mode)
        self._owners: OrderedDict[str, str | None] = OrderedDict()

    @override
    async def intercept_tool_call(
        self, params: CallToolRequestParams, context: Context, call_next: ToolCallContinuation
    ) -> ToolCallOutcome:
        """Start the task as FastMCP does, and remember who started it."""
        result = await super().intercept_tool_call(params, context, call_next)
        if self._checks_owner and isinstance(result, CreateTaskResult):
            self._owners[result.task_id] = get_caller_identity()
            if len(self._owners) > _MAX_TASK_OWNERS:
                self._owners.popitem(last=False)
        return result

    @override
    def methods(self) -> Sequence[MethodBinding]:
        """Return the ``tasks/*`` methods, which answer only to the caller that started the task."""
        bindings = super().methods()
        if not self._checks_owner:
            return bindings
        return [replace(binding, handler=self._for_owner(binding.handler)) for binding in bindings]

    def _for_owner(self, handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        async def check_owner(ctx: ServerRequestContext[Any, Any], params: Any) -> Any:
            owner = self._owners.get(params.task_id)
            if owner is None or owner != get_caller_identity():
                # The answer for an unknown task, so that nobody learns that the task exists.
                raise MCPError(code=INVALID_PARAMS, message=f"Task {params.task_id} not found")
            return await handler(ctx, params)

        return check_owner

    @override
    @asynccontextmanager
    async def lifespan(self) -> AsyncGenerator[None]:
        """Run the task worker, and signal the shutdown before FastMCP waits for its tasks."""
        app_ctx = get_published_app_context()
        async with super().lifespan():
            try:
                yield
            finally:
                if app_ctx is not None:
                    app_ctx.stopping.set()


@asynccontextmanager
async def infrahub_client(ctx: Context) -> AsyncGenerator[InfrahubClient]:
    """Yield the caller's Infrahub client for a tool that can run as a task.

    In a task, the caller's credentials come from the headers of the request that
    started it, and no middleware turns connection errors into readable messages, so
    both are done here. One client serves the whole block: in the passthrough modes
    each new client would log in again.
    """
    if not runs_as_task(ctx):
        yield get_client(ctx)
        return

    config = get_app_context(ctx).config
    header_value = ""
    if is_passthrough(config.auth_mode):
        header = config.token_passthrough_header.lower()  # pylint: disable=no-member
        header_value = get_http_headers(include={header}).get(header, "")
    with passthrough_credentials(header_value):
        try:
            yield get_client(ctx)
        except Exception as exc:
            if (found := connection_error_message(exc)) is None:
                raise
            raise ToolError(found[1]) from exc


def _is_server_error(exc: GraphQLError) -> bool:
    """Return whether every error of the answer is a failure of Infrahub, not of the request."""
    statuses = [(error.get("extensions") or {}).get("http_status") for error in exc.errors]
    return bool(statuses) and all(isinstance(status, int) and status >= _SERVER_ERROR for status in statuses)


def _is_failed_login(exc: AuthenticationError | HTTPStatusError) -> bool:
    """Return whether Infrahub could not renew an expired login, instead of refusing it."""
    cause = exc.__cause__ if isinstance(exc, AuthenticationError) else exc
    return isinstance(cause, HTTPStatusError) and cause.response.is_server_error


def _raise_readable(exc: Exception) -> NoReturn:
    """Raise ``exc``, or an error that explains it when its own text does not."""
    if connection_error_message(exc) is not None:
        raise exc
    msg = (
        f"Infrahub gave no usable answer ({type(exc).__name__}). "
        "Check that INFRAHUB_ADDRESS is correct and that the instance is running."
    )
    raise ToolError(msg) from exc


class Wait:
    """Limits how long one tool call waits for Infrahub, and reports its progress."""

    def __init__(self, ctx: Context) -> None:
        app_ctx = get_app_context(ctx)
        self._ctx = ctx
        self._stopping = app_ctx.stopping
        self._limit = float(app_ctx.config.task_timeout) if runs_as_task(ctx) else REQUEST_WAIT_SECONDS
        self._started = time.monotonic()
        self._last_answer: float | None = None
        self._answered: set[str] = set()

    @property
    def elapsed(self) -> float:
        """Seconds since the tool call started to wait."""
        return time.monotonic() - self._started

    @property
    def poll_seconds(self) -> float:
        """Seconds between two reads of the same state."""
        return _POLL_SECONDS if self.elapsed < _SLOW_POLL_AFTER_SECONDS else _SLOW_POLL_SECONDS

    async def pause(self, seconds: float) -> bool:
        """Sleep, then return ``True``; return ``False`` when the tool must stop waiting."""
        remaining = self._limit - self.elapsed
        if remaining <= 0 or self._stopping.is_set():
            return False
        try:
            async with asyncio.timeout(min(seconds, remaining)):
                await self._stopping.wait()
        except TimeoutError:
            return True
        return False

    async def report(self, message: str) -> None:
        """Send ``message`` to the client, as progress or as the status message of the task."""
        await self._ctx.report_progress(progress=round(self.elapsed, 1), message=message)

    async def query(self, client: InfrahubClient, query: str, variables: dict[str, Any]) -> dict[str, Any] | None:
        """Run a query that is safe to send again, or return ``None`` while Infrahub is temporarily unavailable.

        The error is raised when Infrahub has never answered during this wait, or has not
        answered for ``_MAX_OUTAGE_SECONDS``. A GraphQL error is an outage only for a query
        that already worked: Infrahub uses the status 500 for an invalid query too.
        """
        try:
            data = await self._until_stopping(client.execute_graphql(query=query, variables=variables))
        except GraphQLError as exc:
            if query not in self._answered or not _is_server_error(exc) or self._outage_is_too_long():
                raise
            return None
        except (AuthenticationError, HTTPStatusError) as exc:
            if not _is_failed_login(exc) or self._outage_is_too_long():
                raise
            return None
        except _OUTAGE_ERRORS as exc:
            if not self._outage_is_too_long():
                return None
            _raise_readable(exc)
        self._answered.add(query)
        self._last_answer = time.monotonic()
        return data

    async def query_until_answer(
        self, client: InfrahubClient, query: str, variables: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Run a query again until Infrahub answers, or return ``None`` when the wait is over."""
        while (data := await self.query(client, query, variables)) is None:
            if not await self.pause(_RETRY_SECONDS):
                return None
        return data

    def _outage_is_too_long(self) -> bool:
        return self._last_answer is None or time.monotonic() - self._last_answer > _MAX_OUTAGE_SECONDS

    async def until_stopping[T](self, request: Coroutine[Any, Any, T]) -> T:
        """Return the answer to ``request``, or drop it when the server stops: it can take a minute.

        Raises:
            ToolError: When the server stops, or when Infrahub does not give a usable answer.
        """
        try:
            return await self._until_stopping(request)
        except _OUTAGE_ERRORS as exc:
            _raise_readable(exc)

    async def _until_stopping[T](self, request: Coroutine[Any, Any, T]) -> T:
        answer = asyncio.ensure_future(request)
        stopping = asyncio.ensure_future(self._stopping.wait())
        remaining = max(0.0, self._limit + _LAST_ANSWER_SECONDS - self.elapsed)
        try:
            await asyncio.wait({answer, stopping}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
            if answer.done():
                return answer.result()
            if self._stopping.is_set():
                raise ToolError(_STOPPING_MSG)
            raise ServerNotResponsiveError(url="", message="it did not answer before the end of the wait")
        finally:
            answer.cancel()
            stopping.cancel()
            await asyncio.gather(answer, stopping, return_exceptions=True)
