"""Schema resources for the Infrahub MCP server."""

import json

import toon
from fastmcp import Context, FastMCP
from fastmcp.exceptions import ResourceError
from infrahub_sdk.exceptions import BranchNotFoundError, SchemaNotFoundError

from infrahub_mcp.connection import get_client, get_config
from infrahub_mcp.errors import format_error, kind_not_found
from infrahub_mcp.schema import get_schema_catalog, get_schema_detail
from infrahub_mcp.schema_cache import get_cached_graphql_sdl
from infrahub_mcp.untrusted_content import UNTRUSTED_CONTENT_NOTICE

mcp: FastMCP = FastMCP(name="Infrahub Schema Resources")


@mcp.resource(
    "infrahub://schema",
    name="Schema Catalog",
    description=(
        "All non-internal schema kinds available in this Infrahub instance, "
        "as a JSON object mapping kind names to their human-readable labels. "
        "Use this to discover what kinds exist before calling get_nodes or node_upsert. "
        f"{UNTRUSTED_CONTENT_NOTICE}"
    ),
    mime_type="application/json",
)
async def schema_catalog(ctx: Context) -> str:
    """Return the complete non-internal schema kind catalog."""
    try:
        result = await get_schema_catalog(ctx)
    except BranchNotFoundError as exc:
        msg = f"Branch not found: {exc}"
        raise ResourceError(msg) from exc

    return json.dumps(result, separators=(",", ":"))


@mcp.resource(
    "infrahub://schema/{kind}",
    name="Schema Kind Detail",
    description=(
        "Full schema definition for a specific node kind: attributes, relationships, "
        "and the complete set of filters accepted by get_nodes. "
        "Relationships include one level of inlined peer schemas when "
        "INFRAHUB_MCP_SCHEMA_EXPAND_PEERS is enabled (the default). "
        "Fetch this before filtering nodes of an unfamiliar kind. "
        "Arrays are encoded in TOON tabular format: "
        "header declares fields once, each row is one entry. "
        f"{UNTRUSTED_CONTENT_NOTICE}"
    ),
    mime_type="text/plain",
)
async def schema_kind_detail(kind: str, ctx: Context) -> str:
    """Return full schema definition and available filters for *kind* encoded as TOON."""
    config = get_config(ctx)
    client = get_client(ctx)

    try:
        payload = await get_schema_detail(ctx, kind=kind, expand_peers=config.schema_expand_peers, client=client)
    except SchemaNotFoundError as exc:
        error, remediation = await kind_not_found(
            ctx, client, kind, None, next_step="Read infrahub://schema to list valid kind names."
        )
        raise ResourceError(format_error(error, remediation)) from exc

    return toon.encode(payload)


@mcp.resource(
    "infrahub://graphql-schema",
    name="GraphQL Schema",
    description=(
        "Full GraphQL schema SDL for this Infrahub instance. "
        "Use as a reference when constructing complex query_graphql calls. "
        f"{UNTRUSTED_CONTENT_NOTICE}"
    ),
    mime_type="text/plain",
)
async def graphql_schema(ctx: Context) -> str:
    """Return the raw GraphQL SDL from Infrahub (cached)."""
    try:
        sdl = await get_cached_graphql_sdl(ctx)
    except BranchNotFoundError as exc:
        msg = f"Branch not found: {exc}"
        raise ResourceError(msg) from exc

    return sdl
