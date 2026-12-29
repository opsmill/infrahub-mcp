"""Schema discovery tool for the Infrahub MCP server."""

import json
from typing import Annotated

import toon
from fastmcp import Context, FastMCP
from infrahub_sdk.exceptions import SchemaNotFoundError
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client, get_config
from infrahub_mcp.errors import kind_not_found, raise_tool_error
from infrahub_mcp.schema import get_schema_catalog, get_schema_detail
from infrahub_mcp.untrusted_content import returns_infrahub_content

mcp: FastMCP = FastMCP(name="Infrahub Schema")


@mcp.tool(tags={"schema", "retrieve"}, annotations=ToolAnnotations(read_only_hint=True))
@returns_infrahub_content
async def get_schema(
    ctx: Context,
    kind: Annotated[
        str | None,
        Field(
            default=None,
            description=("Kind to get detail for. Omit to list all available kinds."),
        ),
    ] = None,
    branch: Annotated[
        str | None,
        Field(default=None, description="Branch to query. Defaults to the default branch."),
    ] = None,
    expand: Annotated[
        bool | None,
        Field(
            default=None,
            description=(
                "Inline one level of each relationship's peer schema. "
                "Defaults to the server's INFRAHUB_MCP_SCHEMA_EXPAND_PEERS setting when omitted."
            ),
        ),
    ] = None,
) -> str:
    """Discover available schema kinds — call this first when you don't know what kinds or filters exist.

    Without a ``kind``, returns the catalog of all kinds (compact JSON).
    With a ``kind``, returns its attributes, relationships, and the full set
    of filter keys accepted by ``get_nodes`` (TOON-encoded for token efficiency).
    Each relationship inlines one level of its peer schema unless ``expand`` is
    ``False`` (or the server default disables it).

    Prefer reading the ``infrahub://schema`` resource if your client supports
    MCP resources — this tool provides the same data for clients that don't.

    Args:
        kind: Optional kind to get detail for. Omit to list all kinds.
        branch: Branch to query. Defaults to the default branch.
        expand: Inline one level of peer schemas. Defaults to the server setting.

    Returns:
        JSON catalog (no kind) or TOON-encoded schema detail (with kind).
    """
    # One client for the whole call: in the passthrough modes each unprimed
    # client probes Infrahub with the caller's credential, so the detail read
    # and the valid-kinds summary on its error path must share one.
    client = get_client(ctx)
    if kind is None:
        catalog = await get_schema_catalog(ctx, branch=branch, client=client)
        return json.dumps(catalog, separators=(",", ":"))

    expand_peers = get_config(ctx).schema_expand_peers if expand is None else expand

    try:
        detail = await get_schema_detail(ctx, kind=kind, branch=branch, expand_peers=expand_peers, client=client)
    except SchemaNotFoundError:
        await raise_tool_error(
            ctx,
            *await kind_not_found(
                ctx,
                client,
                kind,
                branch,
                next_step="Call get_schema() for the full catalog, or get_schema(kind='<kind>') for details.",
            ),
        )

    return toon.encode(detail)
