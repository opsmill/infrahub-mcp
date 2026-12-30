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
    from infrahub_mcp.telemetry import TelemetryReporter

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
    per-branch locks. ``telemetry`` counts the usage for the anonymous usage
    reports; it is ``None`` when the server builds no reports.
    """

    client: InfrahubClient | None
    config: ServerConfig
    session_branches: SessionBranches
    telemetry: TelemetryReporter | None = None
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


def validated_session_id(ctx: Context) -> str | None:
    """Return the MCP session id that the transport issued for this connection, or ``None``.

    The MCP SDK sets ``Connection.session_id`` only for a stateful streamable-HTTP
    session whose id the session manager generated. The manager checks that the
    request's credentials match the ones that created the session only when an MCP
    auth provider authenticated the request (``auth_mode=oidc``). In the passthrough
    modes it does not, so any caller can send another caller's session id;
    ``infrahub_mcp.session_branch`` puts the caller identity first for that reason. The id is
    ``None`` for stdio, stateless HTTP and the 2026-07-28 protocol. The SDK exposes
    the connection on the session only as ``_connection`` (FastMCP reads it the
    same way).
    """
    session = getattr(ctx.request_context, "session", None)
    connection = getattr(session, "_connection", None)
    session_id = getattr(connection, "session_id", None)
    return session_id if isinstance(session_id, str) and session_id else None
