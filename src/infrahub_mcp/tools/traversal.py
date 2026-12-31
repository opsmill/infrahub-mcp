"""Graph-traversal tools for the Infrahub MCP server (requires Infrahub 1.10+)."""

from collections.abc import Coroutine
from typing import Annotated, Any

import toon
from fastmcp import Context, FastMCP
from infrahub_sdk.exceptions import VersionNotSupportedError
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client
from infrahub_mcp.errors import explain_errors, raise_tool_error
from infrahub_mcp.traversal import NodeResolutionError, run_find_paths, run_find_reachable

mcp: FastMCP = FastMCP(name="Infrahub Traversal")

_VERSION_REMEDIATION = "Graph traversal requires Infrahub 1.10 or later (infrahub-sdk >= 1.22)."
# search_nodes, and get_nodes without include_attributes, return labels, which these tools do not accept.
_RESOLUTION_REMEDIATION = (
    "Read the `id` of the node on the same branch with query_graphql, for example "
    '{ InfraDevice(name__value: "atl1-edge1") { edges { node { id } } } }, and call this tool again with that `id`.'
)
_TRAVERSAL_ERROR_REMEDIATION = (
    f"Infrahub rejected the traversal query, for example because a node ID does not exist. {_RESOLUTION_REMEDIATION}"
)


async def _run_traversal(ctx: Context, coro: Coroutine[Any, Any, dict[str, Any]]) -> str:
    """Await a traversal orchestrator, translate SDK/resolution failures to ToolError, TOON-encode.

    Single source of truth for the exception → remediation mapping shared by both tools.
    """
    try:
        async with explain_errors(ctx, _TRAVERSAL_ERROR_REMEDIATION):
            result = await coro
    except VersionNotSupportedError as exc:
        await raise_tool_error(ctx, exc, _VERSION_REMEDIATION)
    except NodeResolutionError as exc:
        await raise_tool_error(ctx, exc, _RESOLUTION_REMEDIATION)
    return toon.encode(result)


async def _find_paths_impl(  # noqa: PLR0913, PLR0917
    ctx: Context,
    source: str,
    destination: str,
    branch: str | None,
    max_depth: int | None,
    kind_filter: list[str] | None,
    relationship_filter: list[str] | None,
) -> str:
    """Resolve endpoints, run the path traversal, and translate failures to ToolError."""
    return await _run_traversal(
        ctx,
        run_find_paths(
            get_client(ctx),
            source=source,
            destination=destination,
            branch=branch,
            max_depth=max_depth,
            kind_filter=kind_filter,
            relationship_filter=relationship_filter,
        ),
    )


async def _find_reachable_impl(  # noqa: PLR0913, PLR0917
    ctx: Context,
    source: str,
    target_kinds: list[str],
    branch: str | None,
    max_depth: int | None,
    max_results: int,
    shortest_paths_only: bool,
) -> str:
    """Resolve the source, run the reachability traversal, and translate failures to ToolError."""
    return await _run_traversal(
        ctx,
        run_find_reachable(
            get_client(ctx),
            source=source,
            target_kinds=target_kinds,
            branch=branch,
            max_depth=max_depth,
            max_results=max_results,
            shortest_paths_only=shortest_paths_only,
        ),
    )


@mcp.tool(tags={"traversal", "retrieve"}, annotations=ToolAnnotations(read_only_hint=True))
async def find_paths(  # noqa: PLR0913, PLR0917
    ctx: Context,
    source: Annotated[
        str,
        Field(description="Start node: a UUID or kind-qualified HFID (e.g. 'InfraDevice__atl1-edge1')."),
    ],
    destination: Annotated[str, Field(description="End node: a UUID or kind-qualified HFID.")],
    branch: Annotated[
        str | None,
        Field(default=None, description="Branch to query. Defaults to the default branch."),
    ] = None,
    max_depth: Annotated[
        int | None,
        Field(default=None, ge=1, le=30, description="Maximum relationship hops to explore (1-30)."),
    ] = None,
    kind_filter: Annotated[
        list[str] | None,
        Field(default=None, description="Only traverse through nodes of these kinds."),
    ] = None,
    relationship_filter: Annotated[
        list[str] | None,
        Field(
            default=None, description="Only follow these schema relationship identifiers (e.g. 'device__interface')."
        ),
    ] = None,
) -> str:
    """Find the shortest path(s) between two nodes in the Infrahub graph.

    Use this to answer "how are these two objects connected?". A result with
    ``count`` of 0 means no path exists within ``max_depth``. Requires Infrahub 1.10+.

    Args:
        source: Start node — UUID or kind-qualified HFID.
        destination: End node — UUID or kind-qualified HFID.
        branch: Branch to query. Defaults to the default branch.
        max_depth: Maximum relationship hops to explore.
        kind_filter: Only traverse through nodes of these kinds.
        relationship_filter: Only follow these schema relationship identifiers.

    Returns:
        TOON-encoded dict: source, destination, count, and paths (each a list of hops).
    """
    return await _find_paths_impl(ctx, source, destination, branch, max_depth, kind_filter, relationship_filter)


@mcp.tool(tags={"traversal", "retrieve"}, annotations=ToolAnnotations(read_only_hint=True))
async def find_reachable(  # noqa: PLR0913, PLR0917
    ctx: Context,
    source: Annotated[str, Field(description="Source node: a UUID or kind-qualified HFID.")],
    target_kinds: Annotated[
        list[str],
        Field(description="Node kinds to search for, reachable from the source."),
    ],
    branch: Annotated[
        str | None,
        Field(default=None, description="Branch to query. Defaults to the default branch."),
    ] = None,
    max_depth: Annotated[
        int | None,
        Field(default=None, ge=1, le=30, description="Maximum traversal depth (1-30)."),
    ] = None,
    max_results: Annotated[
        int,
        Field(default=20, ge=1, le=200, description="Maximum distinct reachable nodes to return (1-200)."),
    ] = 20,
    shortest_paths_only: Annotated[
        bool,
        Field(default=True, description="Return only the shortest path to each target."),
    ] = True,
) -> str:
    """Find nodes of the given kinds reachable from a source node (impact analysis).

    Use this to answer "what depends on / is connected to this object?" — for
    blast-radius and dependency discovery. Requires Infrahub 1.10+.

    Args:
        source: Source node — UUID or kind-qualified HFID.
        target_kinds: Node kinds to search for.
        branch: Branch to query. Defaults to the default branch.
        max_depth: Maximum traversal depth.
        max_results: Maximum distinct reachable nodes to return.
        shortest_paths_only: Return only the shortest path to each target.

    Returns:
        TOON-encoded dict: source, count, and dependencies (each with depth, node, and path).
    """
    return await _find_reachable_impl(ctx, source, target_kinds, branch, max_depth, max_results, shortest_paths_only)
