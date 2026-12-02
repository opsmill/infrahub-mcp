from pathlib import Path
from typing import Any, NoReturn

from fastmcp import Context
from fastmcp.exceptions import ToolError
from infrahub_sdk.exceptions import Error as SdkError
from infrahub_sdk.exceptions import NodeNotFoundError
from infrahub_sdk.node import Attribute, InfrahubNode, RelatedNode, RelationshipManager

CURRENT_DIRECTORY = Path(__file__).parent.resolve()


async def _log_and_raise_error(ctx: Context, error: str | Exception, remediation: str | None = None) -> NoReturn:
    """Log an error and raise ToolError with remediation hint."""
    msg = str(error) if isinstance(error, Exception) else error
    await ctx.error(message=msg)
    if remediation:
        msg = f"{msg}\n\nRemediation: {remediation}"
    raise ToolError(msg)


def get_node_label(node: InfrahubNode, *, include_kind: bool = True) -> str:
    """Return the best human-readable label for a node.

    Preference order: display_label > HFID > node ID (UUID).
    """
    if node.display_label:
        return str(node.display_label)
    if node.hfid:
        return node.get_human_friendly_id_as_string(include_kind=include_kind) or "unknown"
    return node.id or "unknown"


async def convert_node_to_dict(  # noqa: C901, PLR0912  # pylint: disable=too-many-branches
    *,
    obj: InfrahubNode,
    branch: str | None,
    include_id: bool = False,
    hfid_include_kind: bool = True,
) -> dict[str, Any]:
    """Serialize an InfrahubNode into a plain dict with attributes and relationships."""
    data = {}

    if include_id:
        data["index"] = obj.id or None

    for attr_name in obj._schema.attribute_names:  # noqa: SLF001
        attr: Attribute = getattr(obj, attr_name)
        data[attr_name] = str(attr.value)

    for rel_name in obj._schema.relationship_names:  # noqa: SLF001
        rel = getattr(obj, rel_name)
        if rel and isinstance(rel, RelatedNode):
            if not rel.id:
                data[rel_name] = None
                continue
            if not rel.initialized:
                await rel.fetch()
            try:
                peer_node = rel.peer
            except (NodeNotFoundError, SdkError):
                data[rel_name] = rel.id
                continue
            related_node = obj._client.store.get(  # noqa: SLF001
                branch=branch,
                key=peer_node.id,
                raise_when_missing=False,
            )
            data[rel_name] = get_node_label(
                related_node or peer_node,
                include_kind=hfid_include_kind,
            )
        elif rel and isinstance(rel, RelationshipManager):
            peers: list[str] = []
            if not rel.initialized:
                await rel.fetch()
            for peer in rel.peers:
                # `rel` is the async RelationshipManager, so each peer is an async
                # RelatedNode; narrow away the RelatedNodeSync member the SDK declares
                # on the shared base.
                if not isinstance(peer, RelatedNode):
                    continue
                # A peer without an id is unsaved/unidentifiable — skip it (can't look it up or
                # label it). Captured to a local so the str narrowing holds across the fetch call.
                peer_id = peer.id
                if peer_id is None:
                    continue
                # FIXME: We are using the store to avoid doing to many queries to Infrahub
                # but we could end up doing store+infrahub if the store is not populated
                related_node = obj._client.store.get(  # noqa: SLF001
                    key=peer_id,
                    raise_when_missing=False,
                    branch=branch,
                )
                if not related_node:
                    # infrahub-sdk>=1.22 types fetch() as a sync/async union; in this async path
                    # it returns an awaitable coroutine.
                    await peer.fetch()  # type: ignore[misc]
                    try:
                        related_node = peer.peer
                    except NodeNotFoundError:
                        peers.append(peer_id)
                        continue
                peers.append(get_node_label(related_node, include_kind=hfid_include_kind))
            data[rel_name] = peers
    return data
