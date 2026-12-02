"""Application context shared for the lifetime of the MCP server process."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fastmcp import Context
    from infrahub_sdk.client import InfrahubClient

    from infrahub_mcp.config import ServerConfig
    from infrahub_mcp.session_branch import SessionBranches


@dataclass
class AppContext:
    """Application context shared for the lifetime of the MCP server process.

    ``client`` is the shared Infrahub client (``None`` in the passthrough modes),
    ``config`` the validated server configuration, and ``session_branches`` the
    state of each caller's session branch, owned by ``infrahub_mcp.session_branch``.
    Other modules never read the attributes of ``session_branches``.
    """

    client: InfrahubClient | None
    config: ServerConfig
    session_branches: SessionBranches


def get_app_context(ctx: Context) -> AppContext:
    """Return the ``AppContext`` of the current request."""
    if ctx.request_context is None:
        msg = "request_context must not be None"
        raise RuntimeError(msg)
    app_ctx: AppContext = ctx.request_context.lifespan_context
    return app_ctx
