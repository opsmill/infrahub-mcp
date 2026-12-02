from pathlib import Path
from typing import Any, NoReturn

from fastmcp import Context
from fastmcp.exceptions import ToolError
from infrahub_sdk import Config
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import Error as SdkError
from infrahub_sdk.exceptions import NodeNotFoundError
from infrahub_sdk.node import Attribute, InfrahubNode, RelatedNode, RelationshipManager

from infrahub_mcp.auth import get_passthrough_basic, get_passthrough_token
from infrahub_mcp.config import ServerConfig, env_get
from infrahub_mcp.constants import AUTH_MODE_BASIC_PASSTHROUGH, AUTH_MODE_TOKEN_PASSTHROUGH
from infrahub_mcp.context import get_app_context

CURRENT_DIRECTORY = Path(__file__).parent.resolve()


def get_client(ctx: Context) -> InfrahubClient:
    """Get the Infrahub client for the current request.

    In token-passthrough mode, creates a **fresh** ``InfrahubClient``
    for every call using the token from the current request's ContextVar
    (fail-closed — raises ``ToolError`` when no token is present).
    No caching: each request's token is used exactly once so that
    different callers never share credentials.

    In other modes, returns the shared lifespan client.
    """
    app_ctx = get_app_context(ctx)

    if app_ctx.config.auth_mode in {AUTH_MODE_TOKEN_PASSTHROUGH, AUTH_MODE_BASIC_PASSTHROUGH}:
        address = env_get("INFRAHUB_ADDRESS")
        if not address:
            msg = (
                "INFRAHUB_ADDRESS is required. "
                "Set it to the URL of your Infrahub instance (e.g. http://localhost:8000)."
            )
            raise ToolError(msg)

        if app_ctx.config.auth_mode == AUTH_MODE_TOKEN_PASSTHROUGH:
            token = get_passthrough_token()
            if token is None:
                msg = "Authentication required: no Infrahub API token in request header."
                raise ToolError(msg)
            return InfrahubClient(config=Config(address=address, api_token=token))

        credentials = get_passthrough_basic()
        if credentials is None:
            msg = (
                "Authentication required: no Basic credentials in request header. "
                "Send Authorization: Basic <base64(user:pass)>."
            )
            raise ToolError(msg)
        username, password = credentials
        return InfrahubClient(config=Config(address=address, username=username, password=password))

    if app_ctx.client is None:
        msg = "No Infrahub client available."
        raise ToolError(msg)
    return app_ctx.client


def get_config(ctx: Context) -> ServerConfig:
    """Return the server configuration for the current request."""
    return get_app_context(ctx).config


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
