"""Check that the write tag and the annotations of every registered tool agree.

The write tag decides which tools read-only mode hides and which need the OIDC
write scope. The annotations decide which tools ``SafeRetryMiddleware`` retries.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from infrahub_mcp.middleware import WRITE_TAG
from infrahub_mcp.server import mcp

if TYPE_CHECKING:
    from collections.abc import Sequence

    from fastmcp.tools import Tool


async def _registered_tools() -> Sequence[Tool]:
    """Return every tool of the real server, and fail when the write tools are missing."""
    tools = await mcp.list_tools(run_middleware=False)
    assert any(WRITE_TAG in tool.tags for tool in tools), (
        f"no registered tool has the {WRITE_TAG!r} tag, so there is no write tool to check: "
        "unset INFRAHUB_MCP_READ_ONLY to run this test"
    )
    return tools


async def test_read_only_hint_is_the_opposite_of_the_write_tag() -> None:
    """With retries enabled, a write tool annotated as read-only runs again after a lost connection."""
    tools = await _registered_tools()

    actual = {tool.name: tool.annotations.read_only_hint if tool.annotations else None for tool in tools}
    expected = {tool.name: WRITE_TAG not in tool.tags for tool in tools}
    assert actual == expected


async def test_write_tools_set_idempotent_and_destructive_hints() -> None:
    """An unset ``destructive_hint`` means true to an MCP client, and ``idempotent_hint`` decides the retry.

    Both values are allowed: a write that is idempotent can say so and be retried.
    """
    write_tools = [tool for tool in await _registered_tools() if WRITE_TAG in tool.tags]

    missing = [
        f"{tool.name}: {hint}"
        for tool in write_tools
        for hint in ("idempotent_hint", "destructive_hint")
        if getattr(tool.annotations, hint, None) is None
    ]
    assert not missing, f"write tools with an unset hint: {missing}"
