"""Application context shared for the lifetime of the MCP server process."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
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
    Other modules never read the attributes of ``session_branches``.
    ``default_branch``, ``default_branch_lock`` and ``default_branch_unreachable``
    cache the instance's default branch name and the last failed connection while
    looking it up; they are owned by ``infrahub_mcp.connection.get_default_branch``.
    The schema cache fields hold process-wide branch snapshots and their
    per-branch locks.
    """

    client: InfrahubClient | None
    config: ServerConfig
    session_branches: SessionBranches
    default_branch: str | None = None
    default_branch_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # A new error for each lookup that could not connect; only its identity and address are used.
    default_branch_unreachable: ServerNotReachableError | None = None
    schema_cache: OrderedDict[str, CachedSchemaEntry] = field(default_factory=OrderedDict)
    schema_cache_cold_failures: dict[str, float] = field(default_factory=dict)
    _schema_cache_locks: KeyedLocks = field(default_factory=KeyedLocks)
    _schema_sdl_locks: KeyedLocks = field(default_factory=KeyedLocks)


def get_app_context(ctx: Context) -> AppContext:
    """Return the ``AppContext`` of the current request."""
    if ctx.request_context is None:
        msg = "request_context must not be None"
        raise RuntimeError(msg)
    app_ctx: AppContext = ctx.request_context.lifespan_context
    return app_ctx
