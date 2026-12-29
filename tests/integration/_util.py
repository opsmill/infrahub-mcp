"""Small helpers shared by the integration test files."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, Self

import pytest
from fastmcp_events import poll_events_mcp
from fastmcp_tasks import call_tool_task

if TYPE_CHECKING:
    from fastmcp import Client
    from fastmcp_events import EventOccurrence, PollEventsResult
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


class Subscription:
    """A subscription to one event type, which polls as an MCP client does and keeps the events."""

    def __init__(self, client: Client, name: str, arguments: dict[str, Any]) -> None:
        self._client = client
        self._name = name
        self._arguments = arguments
        self.cursor: str | None = None
        self.events: list[EventOccurrence] = []

    @classmethod
    async def start(cls, client: Client, name: str, **arguments: Any) -> Self:
        """Return a subscription to the changes that are made after this call."""
        subscription = cls(client, name, arguments)
        first = await subscription.poll()
        assert first.events == []
        return subscription

    def copy(self) -> Subscription:
        """Return another subscription that continues from the same cursor."""
        copy = Subscription(self._client, self._name, self._arguments)
        copy.cursor = self.cursor
        return copy

    async def poll(self, **options: Any) -> PollEventsResult:
        """Send one poll."""
        result = await poll_events_mcp(self._client, self._name, self._arguments, cursor=self.cursor, **options)
        assert result.truncated is False
        self.cursor = result.cursor
        self.events += result.events
        return result

    async def wait_for(self, **fields: Any) -> list[dict[str, Any]]:
        """Poll until the payload of an event has these fields, and return the payloads of all the events so far.

        Infrahub stores the events of single changes in their order, so the result also has an event of
        an earlier change that the subscription must not return.
        """
        async with asyncio.timeout(_MAX_WAIT_SECONDS):
            while not any(fields.items() <= event.data.items() for event in self.events):
                if not (await self.poll()).has_more:
                    await asyncio.sleep(1)
        return [event.data for event in self.events]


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
