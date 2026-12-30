"""Shared schema helpers for the Infrahub MCP server.

Both MCP resources and MCP tools import from this module to avoid
duplicating schema-fetching logic.
"""

import asyncio
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from infrahub_sdk.exceptions import SchemaNotFoundError

from infrahub_mcp.connection import resolve_client
from infrahub_mcp.constants import NAMESPACES_INTERNAL, schema_attribute_type_mapping
from infrahub_mcp.errors import raise_tool_error
from infrahub_mcp.schema_cache import get_cached_branch_schema, get_cached_kind

if TYPE_CHECKING:
    from fastmcp import Context
    from infrahub_sdk.client import InfrahubClient
    from infrahub_sdk.schema import MainSchemaTypesAPI

DEFAULT_KIND_NEXT_STEP = "Call get_schema() for details on any kind."


async def get_schema_catalog(
    ctx: "Context",
    branch: str | None = None,
    *,
    client: "InfrahubClient | None" = None,
) -> dict[str, str]:
    """Return a kind-to-label mapping of all non-internal schema kinds.

    *client* is the client the schema read goes through; when omitted, one is
    resolved here, once. See :func:`~infrahub_mcp.connection.resolve_client` for why
    a caller that already holds this request's client passes it.
    """
    client = resolve_client(ctx, client)
    branch_schema = await get_cached_branch_schema(ctx, branch=branch, client=client)
    return {
        kind: node.label or kind
        for kind, node in branch_schema.nodes.items()
        if node.namespace not in NAMESPACES_INTERNAL
    }


async def get_peer_schemas(
    ctx: "Context",
    schema: "MainSchemaTypesAPI",
    branch: str | None = None,
    *,
    client: "InfrahubClient | None" = None,
    branch_nodes: "Mapping[str, MainSchemaTypesAPI] | None" = None,
) -> "dict[str, MainSchemaTypesAPI]":
    """Return the schema of each distinct relationship peer of *schema*, keyed by peer kind.

    Peers are looked up in *branch_nodes*, the branch schema the caller
    already holds (read here when omitted). Only kinds absent from it go
    through :func:`get_cached_kind`, whose forced revalidation catches a kind
    added upstream since the cache entry was fetched. Peer kinds that do not
    exist are left out. See :func:`get_schema_catalog` for *client*.
    """
    client = resolve_client(ctx, client)
    if branch_nodes is None:
        branch_nodes = (await get_cached_branch_schema(ctx, branch=branch, client=client)).nodes
    unique_peer_kinds = list(dict.fromkeys(rel.peer for rel in schema.relationships))
    peer_schemas = {pk: branch_nodes[pk] for pk in unique_peer_kinds if pk in branch_nodes}

    async def _fetch_peer(peer_kind: str) -> "tuple[str, MainSchemaTypesAPI | None]":
        try:
            return peer_kind, await get_cached_kind(ctx, kind=peer_kind, branch=branch, client=client)
        except SchemaNotFoundError:
            return peer_kind, None

    missing_peer_kinds = [pk for pk in unique_peer_kinds if pk not in peer_schemas]
    peer_results = await asyncio.gather(*[_fetch_peer(pk) for pk in missing_peer_kinds])
    peer_schemas.update({pk: s for pk, s in peer_results if s is not None})
    return peer_schemas


def _shape_attribute(attr: Any) -> dict[str, Any]:
    """Compact attribute shape, used identically for root and peer schemas."""
    return {"name": attr.name, "kind": attr.kind, "optional": attr.optional}


def _shape_relationship(rel: Any) -> dict[str, Any]:
    """Compact relationship shape, used identically for root and peer schemas."""
    return {"name": rel.name, "peer": rel.peer, "cardinality": rel.cardinality, "optional": rel.optional}


def _build_peer_schema(peer: Any) -> dict[str, Any]:
    """Build a one-level peer schema dict (no filters, no nested expansion)."""
    return {
        "kind": peer.kind,
        "label": peer.label,
        "namespace": peer.namespace,
        "attributes": [_shape_attribute(a) for a in peer.attributes],
        "relationships": [_shape_relationship(r) for r in peer.relationships],
    }


def build_filter_list(
    schema: "MainSchemaTypesAPI", peer_schemas: Mapping[str, "MainSchemaTypesAPI"]
) -> list[dict[str, str]]:
    """Build the ``get_nodes`` filter list for ``schema``.

    This is the single place that computes filter names. It lists one
    ``<attr>__value`` filter per attribute, then one ``<rel>__<peer_attr>__value``
    filter per attribute of each relationship peer found in ``peer_schemas``.

    Args:
        schema: Schema of the kind being filtered.
        peer_schemas: Peer kind to peer schema, as returned by ``fetch_peer_schemas``.

    Returns:
        List of ``{"filter": name, "type": GraphQL type}`` dicts, in schema order.
    """
    filter_list: list[dict[str, str]] = [
        {
            "filter": f"{attr.name}__value",
            "type": schema_attribute_type_mapping.get(attr.kind, "String"),
        }
        for attr in schema.attributes
    ]
    for rel in schema.relationships:
        rel_schema = peer_schemas.get(rel.peer)
        if rel_schema is None:
            continue
        filter_list.extend(
            {
                "filter": f"{rel.name}__{attr.name}__value",
                "type": schema_attribute_type_mapping.get(attr.kind, "String"),
            }
            for attr in rel_schema.attributes
        )
    return filter_list


async def get_filter_list(
    ctx: "Context", client: "InfrahubClient", schema: "MainSchemaTypesAPI", branch: str | None
) -> list[dict[str, str]]:
    """Fetch the peer schemas of ``schema`` and return its ``get_nodes`` filter list.

    Args:
        ctx: FastMCP request context.
        client: Infrahub SDK client.
        schema: Schema of the kind being filtered.
        branch: Optional branch to query.

    Returns:
        Same list as ``build_filter_list``.
    """
    peer_schemas = await get_peer_schemas(ctx, schema, branch=branch, client=client)
    return build_filter_list(schema, peer_schemas)


async def get_schema_detail(
    ctx: "Context",
    kind: str,
    branch: str | None = None,
    expand_peers: bool = True,
    *,
    client: "InfrahubClient | None" = None,
) -> dict[str, Any]:
    """Return full schema detail for a specific kind.

    Includes attributes, relationships, and the complete filter map
    (with filters derived from related peer schemas resolved from the
    same cached BranchSchema).

    When ``expand_peers`` is ``True``, each relationship whose peer kind exists
    includes a ``peer_schema`` key holding that peer's attributes and
    relationships, inlined a single level deep. Peer schemas omit filters and
    are not expanded further (their relationships stay as plain peer references).

    One client serves the whole call — the kind itself and every peer it
    gathers — so a request validates its credential against Infrahub once,
    not once per peer; see :func:`get_schema_catalog` for *client*.

    Args:
        ctx: FastMCP request context.
        kind: Schema kind to retrieve.
        branch: Optional branch to query.
        expand_peers: Inline one level of peer schemas on relationships.
        client: Client the schema reads go through; resolved once here when omitted.

    Returns:
        Dict with keys: kind, label, namespace, attributes, relationships, filters.

    Raises:
        SchemaNotFoundError: If the kind does not exist.
    """
    client = resolve_client(ctx, client)
    # One branch-schema read serves the requested kind and every peer the cache
    # already holds — ``BranchSchema.nodes`` folds nodes, generics, profiles and
    # templates together, so that is normally all of them. Only kinds genuinely
    # absent from it fall through to get_cached_kind, whose forced revalidation
    # still catches a kind added upstream since the entry was fetched. Reading
    # the requested kind through get_cached_kind first re-entered the whole
    # cache protocol for a mapping this read already needs.
    branch_nodes = (await get_cached_branch_schema(ctx, branch=branch, client=client)).nodes
    schema = branch_nodes.get(kind)
    if schema is None:
        schema = await get_cached_kind(ctx, kind=kind, branch=branch, client=client)
        # The forced revalidation behind that read may have replaced the entry,
        # and a kind added upstream rarely arrives alone: resolve the peers from
        # the snapshot the kind came from, not the one read above.
        branch_nodes = (await get_cached_branch_schema(ctx, branch=branch, client=client)).nodes

    peer_schemas = await get_peer_schemas(ctx, schema, branch=branch, client=client, branch_nodes=branch_nodes)
    filter_list = build_filter_list(schema, peer_schemas)

    relationships: list[dict[str, Any]] = []
    for rel in schema.relationships:
        rel_dict = _shape_relationship(rel)
        if expand_peers and rel.peer in peer_schemas:
            rel_dict["peer_schema"] = _build_peer_schema(peer_schemas[rel.peer])
        relationships.append(rel_dict)

    return {
        "kind": schema.kind,
        "label": schema.label,
        "namespace": schema.namespace,
        "attributes": [_shape_attribute(a) for a in schema.attributes],
        "relationships": relationships,
        "filters": filter_list,
    }


async def get_valid_kinds_summary(
    ctx: "Context",
    branch: str | None = None,
    *,
    client: "InfrahubClient | None" = None,
) -> str:
    """Return a compact string listing all valid non-internal kinds.

    Intended for inclusion in error messages so agents can self-correct
    without a second tool call. Tools call it after a ``SchemaNotFoundError``
    from a read on their own client; passing that *client* keeps the error
    path from probing Infrahub a second time (see :func:`get_schema_catalog`).
    """
    catalog = await get_schema_catalog(ctx, branch=branch, client=client)
    return "Valid kinds: " + ", ".join(sorted(catalog.keys()))


async def kind_not_found(
    ctx: "Context",
    client: "InfrahubClient",
    kind: str,
    branch: str | None,
    *,
    next_step: str = DEFAULT_KIND_NEXT_STEP,
) -> tuple[str, str]:
    """Return the ``(error, remediation)`` pair for an unknown kind, listing the valid kinds."""
    valid = await get_valid_kinds_summary(ctx, branch=branch, client=client)
    return f"Schema not found for kind: {kind}.", f"{valid}\n{next_step}"


async def resolve_kind_schema(
    ctx: "Context", client: "InfrahubClient", kind: str, branch: str | None
) -> "MainSchemaTypesAPI":
    """Return the schema of ``kind``, or raise the kind-not-found tool error."""
    try:
        return await get_cached_kind(ctx, kind=kind, branch=branch, client=client)
    except SchemaNotFoundError:
        await raise_tool_error(ctx, *await kind_not_found(ctx, client, kind, branch))
