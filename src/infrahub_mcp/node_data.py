"""Read the ``data`` of ``node_upsert``: tell attributes and relationships apart, and find each peer."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from infrahub_sdk.schema import RelationshipKind

from infrahub_mcp.infrahub_tasks import edges
from infrahub_mcp.traversal import NodeResolutionError, resolve_node_ref

if TYPE_CHECKING:
    from infrahub_sdk.client import InfrahubClient
    from infrahub_sdk.schema import MainSchemaTypesAPI, RelationshipSchemaAPI

_PEER_FORMAT = (
    "Pass the ID of the peer, or its kind (not a generic) and human-friendly ID, such as 'LocationSite__atl1'"
)
_PEERS_QUERY = """
query Peers($ids: [ID], $limit: Int) {{
  {kind}(ids: $ids, limit: $limit) {{ edges {{ node {{ id }} }} }}
}}
"""
_REMOVE_HINT = "node_upsert does not remove peers: use mutate_graphql for that"


class InvalidFieldError(ValueError):
    """Raised when Infrahub cannot store the value given for an attribute or a relationship."""


@dataclass
class NodeData:
    """The fields to write on a node, with the ID of each peer."""

    attributes: dict[str, Any] = field(default_factory=dict)
    peer: dict[str, str] = field(default_factory=dict)
    """Peer of each relationship of cardinality one."""
    peers: dict[str, list[str]] = field(default_factory=dict)
    """Peers of each relationship of cardinality many."""
    skipped: list[str] = field(default_factory=list)
    """Names that are not a field of the kind, and read-only attributes."""


def _peer_references(relationship: RelationshipSchemaAPI, value: Any) -> list[str]:
    """Return the references in ``value``, or raise when it does not fit the relationship."""
    name = relationship.name
    if relationship.read_only:
        msg = f"The relationship {name!r} is read-only."
        raise InvalidFieldError(msg)
    if relationship.kind == RelationshipKind.HIERARCHY and relationship.cardinality_is_many:
        # RelationshipAdd accepts a child that already has another parent, and the child then has two parents.
        msg = f"node_upsert does not set {name!r}. Set `parent` on each child node instead."
        raise InvalidFieldError(msg)
    if value is None or value == []:
        msg = f"No peer given for the relationship {name!r}. {_REMOVE_HINT}."
        raise InvalidFieldError(msg)
    references = value if isinstance(value, list) and relationship.cardinality_is_many else [value]
    if not all(isinstance(reference, str) for reference in references):
        expected = "a list of peers" if relationship.cardinality_is_many else "one peer"
        msg = f"The relationship {name!r} takes {expected}. {_PEER_FORMAT}."
        raise InvalidFieldError(msg)
    return references


async def _find_peers(
    client: InfrahubClient, relationship: RelationshipSchemaAPI, references: list[str], branch: str
) -> list[str]:
    """Return the ID of each peer, or raise when Infrahub has no such node of the kind that the relationship accepts."""
    ids: dict[str, str] = {}
    for reference in references:
        try:
            peer = await resolve_node_ref(client, reference, branch=branch)
        except NodeResolutionError as exc:
            msg = (
                f"Invalid peer for the relationship {relationship.name!r} to {relationship.peer}. {exc} {_PEER_FORMAT}."
            )
            raise InvalidFieldError(msg) from exc
        ids[reference] = peer if isinstance(peer, str) else str(peer.id)

    peer_ids = list(dict.fromkeys(ids.values()))
    query = _PEERS_QUERY.format(kind=relationship.peer)
    data = await client.execute_graphql(
        query=query, variables={"ids": peer_ids, "limit": len(peer_ids)}, branch_name=branch
    )
    found = {node["id"] for node in edges(data, relationship.peer)}
    missing = [reference for reference, peer_id in ids.items() if peer_id not in found]
    if missing:
        msg = (
            f"Peer not found for the relationship {relationship.name!r} to {relationship.peer}. "
            f"No {relationship.peer} node matches {', '.join(missing)} on branch {branch!r}."
        )
        raise InvalidFieldError(msg)
    return peer_ids


async def read_node_data(
    client: InfrahubClient, schema: MainSchemaTypesAPI, data: dict[str, Any], branch: str
) -> NodeData:
    """Sort ``data`` by type of field, and replace each reference to a peer with its ID.

    Every peer is looked up before the caller writes anything, so a wrong reference never
    leaves a node half updated.

    Raises:
        InvalidFieldError: When a value does not fit its field, or a peer does not exist.
    """
    relationships = {relationship.name: relationship for relationship in schema.relationships}
    attributes = {attribute.name: attribute for attribute in schema.attributes if not attribute.read_only}
    fields = NodeData()
    for name, value in data.items():
        relationship = relationships.get(name)
        if relationship is not None:
            references = _peer_references(relationship, value)
            peer_ids = await _find_peers(client, relationship, references, branch)
            if relationship.cardinality_is_many:
                fields.peers[name] = peer_ids
            else:
                fields.peer[name] = peer_ids[0]
        elif name in attributes:
            if value is None and not attributes[name].optional:
                # The SDK would leave the attribute out of the mutation, and the call would succeed.
                msg = f"The attribute {name!r} is mandatory, so its value cannot be null."
                raise InvalidFieldError(msg)
            fields.attributes[name] = value
        else:
            fields.skipped.append(name)
    return fields
