"""GraphQL query tool for the Infrahub MCP server (read-only)."""

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from infrahub_sdk.exceptions import GraphQLError
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client
from infrahub_mcp.errors import check_graphql_document, raise_tool_error
from infrahub_mcp.untrusted_content import returns_infrahub_content

mcp: FastMCP = FastMCP(name="Infrahub GraphQL")


@mcp.tool(tags={"graphql", "retrieve"}, annotations=ToolAnnotations(read_only_hint=True))
@returns_infrahub_content
async def query_graphql(
    ctx: Context,
    query: Annotated[
        str, Field(description="GraphQL query string. Only queries are allowed — use mutate_graphql for mutations.")
    ],
    branch: Annotated[
        str | None,
        Field(
            default=None,
            description="Branch to execute the query against. Defaults to None (uses default branch).",
        ),
    ] = None,
) -> dict[str, Any]:
    """Execute a read-only GraphQL query against Infrahub — use for reads only, never mutations.

    Mutations and subscriptions are rejected at the AST level: use ``mutate_graphql`` for mutations
    (available when write mode is enabled). For simple attribute reads, prefer
    ``get_nodes`` / ``search_nodes`` — use GraphQL only when you need relationship
    traversal, aggregation, or fields not exposed by the typed tools.

    To discover available kinds and their attributes, read the ``infrahub://schema``
    resource. If your client does not support MCP resources, call the ``get_schema``
    tool instead. For the full GraphQL SDL, read ``infrahub://graphql-schema``.

    Parameters:
        query: GraphQL query to execute (mutations and subscriptions are rejected).
        branch: Branch to execute the query against. Defaults to None (uses default branch).

    Returns:
        The result of the query.
    """
    check_graphql_document(query, allow="query")

    client = get_client(ctx)
    try:
        data = await client.execute_graphql(query=query, branch_name=branch)
    except GraphQLError as exc:
        await raise_tool_error(
            ctx,
            exc,
            remediation=(
                "Call get_schema() to list valid kinds, or get_schema(kind='...') to see attributes and filters."
            ),
        )

    return data
