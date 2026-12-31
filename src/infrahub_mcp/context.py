"""Application context shared for the lifetime of the MCP server process."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import Context
    from infrahub_sdk.client import InfrahubClient
    from infrahub_sdk.exceptions import ServerNotReachableError

    from infrahub_mcp.config import ServerConfig
    from infrahub_mcp.schema_cache import CachedSchemaEntry
    from infrahub_mcp.session_branch import SessionBranches

from infrahub_mcp.keyed_locks import KeyedLocks


@dataclass
class AppContext:  # pylint: disable=too-many-instance-attributes  # context aggregate, not behaviour
    """Application context shared for the lifetime of the MCP server process.

    ``client`` is the shared Infrahub client (``None`` in the passthrough modes),
    ``config`` the validated server configuration, and ``session_branches`` the
    state of each caller's session branch, owned by ``infrahub_mcp.session_branch``.
    Other modules never read the attributes of ``session_branches``. ``stopping`` is
    set when the server shuts down, so that a tool call that waits for Infrahub ends.
    ``default_branch``, ``default_branch_lock`` and ``default_branch_unreachable``
    cache the instance's default branch name and the last failed connection while
    looking it up; they are owned by ``infrahub_mcp.connection.get_default_branch``.
    The schema cache fields hold process-wide branch snapshots and their
    per-branch locks.
    """

    client: InfrahubClient | None
    config: ServerConfig
    session_branches: SessionBranches
    stopping: asyncio.Event = field(default_factory=asyncio.Event)
    default_branch: str | None = None
    default_branch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # A new error for each lookup that could not connect; only its identity and address are used.
    default_branch_unreachable: ServerNotReachableError | None = None
    schema_cache: OrderedDict[str, CachedSchemaEntry] = field(default_factory=OrderedDict)
    schema_cache_cold_failures: dict[str, float] = field(default_factory=dict)
    _schema_cache_locks: KeyedLocks = field(default_factory=KeyedLocks)
    _schema_sdl_locks: KeyedLocks = field(default_factory=KeyedLocks)


# Set by the lifespan before FastMCP starts the task worker, which copies the context.
_server_app_context: ContextVar[AppContext | None] = ContextVar("_server_app_context", default=None)


def publish_app_context(app_ctx: AppContext) -> None:
    """Make ``app_ctx`` available to the tool calls that run as background tasks."""
    _server_app_context.set(app_ctx)


def get_published_app_context() -> AppContext | None:
    """Return the context that the server lifespan published, if there is one."""
    return _server_app_context.get()


def runs_as_task(ctx: Context) -> bool:
    """Return whether the tool runs as a background MCP task, after its request was answered."""
    return ctx.request_context is None and ctx.is_background_task


def get_app_context(ctx: Context) -> AppContext:
    """Return the ``AppContext`` of the current request or background task."""
    if ctx.request_context is not None:
        request_app_ctx: AppContext = ctx.request_context.lifespan_context
        return request_app_ctx
    app_ctx = get_published_app_context()
    if app_ctx is None or not runs_as_task(ctx):
        msg = "request_context must not be None"
        raise RuntimeError(msg)
    return app_ctx
