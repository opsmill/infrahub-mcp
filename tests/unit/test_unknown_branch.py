"""Each tool and resource that reads from a branch gives the same next step when the branch does not exist."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from httpx import Request, Response
from infrahub_sdk.exceptions import BranchNotFoundError, URLNotFoundError
from mcp import MCPError

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.context import publish_app_context
from infrahub_mcp.mcp_tasks import InfrahubTasksExtension
from infrahub_mcp.middleware import InfrahubConnectionMiddleware, ToolResultErrorHandlingMiddleware
from infrahub_mcp.resources.schema import mcp as schema_resources_mcp
from infrahub_mcp.tools.generators import mcp as generators_mcp
from infrahub_mcp.tools.gql import mcp as graphql_mcp
from infrahub_mcp.tools.long_running import mcp as long_running_mcp
from infrahub_mcp.tools.nodes import mcp as nodes_mcp
from infrahub_mcp.tools.schema import mcp as schema_tools_mcp
from infrahub_mcp.tools.traversal import mcp as traversal_mcp
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from infrahub_mcp.context import AppContext

_NEXT_STEP = "read infrahub://branches for the names of the branches"


def _execute_graphql(*, branch_name: str | None = None, **_: Any) -> None:
    """Fail as Infrahub does for a branch in the URL, or for a branch in the variables of the query."""
    if branch_name is None:
        raise BranchNotFoundError(identifier="gone")
    raise URLNotFoundError(url=f"http://infrahub.test/graphql/{branch_name}")


def _infrahub() -> MagicMock:
    """Return a client whose requests on a branch fail as they do in the SDK."""
    client = MagicMock()
    client.branch.all = AsyncMock(return_value={"main": SimpleNamespace(name="main", is_default=True)})
    client.schema = MagicMock(cache={}, _fetch=AsyncMock(side_effect=BranchNotFoundError(identifier="gone")))
    client.address = "http://infrahub.test"
    client.default_branch = "gone"
    client._get = AsyncMock(  # noqa: SLF001
        return_value=Response(400, request=Request("GET", "http://infrahub.test/schema.graphql"))
    )
    client.execute_graphql = AsyncMock(side_effect=_execute_graphql)
    for method in ("get", "filters", "all", "traverse_paths", "reachable_nodes"):
        setattr(client, method, AsyncMock(side_effect=URLNotFoundError(url="http://infrahub.test/graphql/gone")))
    return client


@asynccontextmanager
async def _connect() -> AsyncGenerator[Client]:
    config = ServerConfig(schema_cache_enabled=False)

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncGenerator[AppContext]:
        app_ctx = make_app_context(client=_infrahub(), config=config)
        publish_app_context(app_ctx)
        yield app_ctx

    server = FastMCP("test", lifespan=lifespan)
    server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
    server.add_middleware(InfrahubConnectionMiddleware())
    server.add_extension(InfrahubTasksExtension(config))
    for part in (
        generators_mcp,
        graphql_mcp,
        long_running_mcp,
        nodes_mcp,
        schema_resources_mcp,
        schema_tools_mcp,
        traversal_mcp,
    ):
        server.mount(part)
    async with Client(server) as client:
        yield client


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_schema", {}),
        ("get_schema", {"kind": "InfraDevice"}),
        ("get_nodes", {"kind": "InfraDevice"}),
        ("search_nodes", {"query": "leaf", "kind": "InfraDevice"}),
        ("query_graphql", {"query": "{ InfraDevice { count } }"}),
        ("find_paths", {"source": "InfraDevice__leaf-1", "destination": "InfraDevice__leaf-2"}),
        ("find_reachable", {"source": str(uuid4()), "target_kinds": ["InfraDevice"]}),
        ("get_generators", {}),
        ("get_generators", {"generator": "fabric"}),
        ("get_branch_diff", {}),
        ("get_branch_diff", {"refresh": False}),
    ],
    ids=str,
)
async def test_tool_leads_to_the_names_of_the_branches(tool: str, arguments: dict[str, Any]) -> None:
    async with _connect() as client:
        with pytest.raises(ToolError) as raised:
            await client.call_tool(tool, {**arguments, "branch": "gone"})

    message = str(raised.value)
    assert "gone" in message
    assert _NEXT_STEP in message.replace("Read", "read")
    assert "Error calling tool" not in message


@pytest.mark.parametrize("uri", ["infrahub://schema", "infrahub://schema/InfraDevice", "infrahub://graphql-schema"])
async def test_resource_leads_to_the_names_of_the_branches(uri: str) -> None:
    async with _connect() as client:
        with pytest.raises(MCPError) as raised:
            await client.read_resource(uri)

    assert str(raised.value) == (
        "Unable to find the branch 'gone' in the Database. Read infrahub://branches for the names of the branches."
    )
