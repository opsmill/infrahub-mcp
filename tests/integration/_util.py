"""Small helpers shared by the integration test files."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp_tasks import call_tool_task

if TYPE_CHECKING:
    from fastmcp import Client
    from infrahub_sdk import InfrahubClient

# Without it, an operation that never ends would use the whole time of the CI job.
_MAX_WAIT_SECONDS = 300


async def require_infrahub(client: InfrahubClient, minimum: tuple[int, int]) -> None:
    """Skip the test when Infrahub is older than ``minimum``."""
    running = await client.get_version()
    major, minor = running.split(".")[:2]
    if (int(major), int(minor)) < minimum:
        pytest.skip(f"requires Infrahub {minimum[0]}.{minimum[1]} or later, this is {running}")


async def run_as_task(client: Client, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call a tool as an MCP task, and return its result."""
    async with asyncio.timeout(_MAX_WAIT_SECONDS):
        handle = await call_tool_task(client, tool, arguments)
        return (await handle.result()).data


def tool_text(result: Any) -> str:
    """Extract a tool call's textual payload across FastMCP result shapes.

    Tools in this server return strings (JSON or TOON-encoded), exposed either as
    ``result.data`` or as text content blocks.
    """
    data = getattr(result, "data", None)
    if isinstance(data, str):
        return data
    content = getattr(result, "content", None) or []
    return "".join(getattr(block, "text", "") for block in content)


def resource_json(contents: Any) -> Any:
    """Parse a JSON resource read (list of contents) into a Python object."""
    return json.loads(contents[0].text)


def resource_text(contents: Any) -> str:
    """Return the raw text of a resource read (list of contents)."""
    return str(contents[0].text)
