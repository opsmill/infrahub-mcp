"""Write tools for the Infrahub MCP server."""

import logging
from typing import Annotated, Any

from fastmcp import Context, FastMCP
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import GraphQLError
from infrahub_sdk.node import InfrahubNode
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client, get_default_branch
from infrahub_mcp.errors import (
    check_graphql_document,
    explain_errors,
    raise_tool_error,
    refuse_unquoted_text,
    refused_value,
)
from infrahub_mcp.infrahub_errors import ANSWER_LOST_ERRORS, may_have_run
from infrahub_mcp.node_data import InvalidFieldError, NodeData, read_node_data
from infrahub_mcp.schema import resolve_kind_schema
from infrahub_mcp.session_branch import (
    explain_write_errors,
    get_session_branch,
    recover_after_write_error,
    reset_or_switch_session_branch,
    resolve_session_branch,
)
from infrahub_mcp.untrusted_content import returns_infrahub_content

# pylint: disable=duplicate-code
mcp: FastMCP = FastMCP(name="Infrahub Write")
logger = logging.getLogger(__name__)

_NO_IDENTIFIER_MSG = "Provide either 'id' (UUID) or 'hfid' (human-friendly ID list) to identify the node."


async def _refuse_values(ctx: Context, kind: str, data: dict[str, Any]) -> None:
    """Raise when ``node_upsert`` does not save one of the values, before anything is saved."""
    for name, value in data.items():
        reason = refused_value(kind, name, value)
        if reason is not None:
            await raise_tool_error(ctx, f"{reason} Nothing was saved.", "Correct the value, and call the tool again.")


async def _create_node(ctx: Context, client: InfrahubClient, kind: str, fields: NodeData, branch: str) -> InfrahubNode:
    attributes = {name: {"value": value} for name, value in fields.attributes.items()}
    # Outside `node`, the SDK gives another meaning to some names, such as `id` and `node`.
    node = await client.create(kind=kind, branch=branch, data={"node": {**attributes, **fields.peer, **fields.peers}})
    try:
        await node.save()
    except ANSWER_LOST_ERRORS as exc:
        if may_have_run(client, exc):
            await raise_tool_error(
                ctx,
                f"Infrahub did not confirm that it created the {kind} node ({type(exc).__name__}), so the node may "
                f"exist on branch {branch!r}.",
                "Do not call node_upsert again yet, because it can create a second node. Look for the node with "
                f"get_nodes(kind={kind!r}, branch={branch!r}) and a filter on one of its values. If you find it, the "
                "creation is complete. If not, look again after one minute, and create the node only if there is "
                "still none.",
            )
        raise
    return node


async def _update_node(  # noqa: PLR0913, PLR0917
    ctx: Context, client: InfrahubClient, node: InfrahubNode, fields: NodeData, branch: str, saved: list[str]
) -> None:
    """Write ``fields`` on ``node``, and add the name of each field to ``saved`` once Infrahub has stored it."""
    sent: list[str] = []
    try:
        if fields.attributes or fields.peer:
            for name, value in fields.attributes.items():
                getattr(node, name).value = value
            for name, peer_id in fields.peer.items():
                setattr(node, name, peer_id)
            sent = [*fields.attributes, *fields.peer]
            await node.save()
            saved += sent
        for name, peer_ids in fields.peers.items():
            # Saving the node with a list of peers would remove the peers that are not in the list.
            sent = [name]
            await node.add_relationships(name, peer_ids)
            saved += sent
    except ANSWER_LOST_ERRORS as exc:
        unconfirmed = sent if may_have_run(client, exc) else []
        if not (saved or unconfirmed):
            raise
        known = " ".join(
            f"{state}: {', '.join(names)}."
            for state, names in (("Already saved on the node", saved), ("May or may not be saved", unconfirmed))
            if names
        )
        check = f"read the node on branch {branch!r} with query_graphql to learn which fields are saved, then "
        await raise_tool_error(
            ctx,
            f"Infrahub did not confirm the whole update of the {node.get_kind()} node {node.id} "
            f"({type(exc).__name__}). {known} No other field is saved.",
            f"When Infrahub answers again, {check if unconfirmed else ''}call node_upsert with `id` {node.id!r} and "
            "only the fields that are not saved.",
        )


async def _find_node(
    ctx: Context, client: InfrahubClient, kind: str, identifier: dict[str, Any], branch: str
) -> InfrahubNode:
    async with explain_errors(
        ctx,
        "Check that you can read this node on the session branch.",
        node_not_found="Verify the id/hfid, or omit both to create the node.",
    ):
        return await client.get(kind=kind, branch=branch, **identifier)


async def _refuse_to_create(ctx: Context, fields: NodeData, kind: str, names_hint: str) -> None:
    """Raise when ``data`` describes no new node."""
    if {"id", "hfid"} & set(fields.skipped):
        await raise_tool_error(
            ctx,
            "`data` contains `id` or `hfid`. Nothing was saved.",
            "To update a node, pass `id` or `hfid` as a parameter of node_upsert, next to `data`.",
        )
    if not (fields.attributes or fields.peer or fields.peers):
        await raise_tool_error(ctx, f"`data` contains no attribute or relationship of {kind} to set.", names_hint)


@mcp.tool(
    tags={"nodes", "write"},
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False),
)
@returns_infrahub_content
async def node_upsert(
    ctx: Context,
    kind: Annotated[
        str,
        Field(description="Kind of the node to create or update. Check infrahub://schema."),
    ],
    data: Annotated[
        dict[str, Any],
        Field(
            description=(
                "Flat {name: value} map of attributes and relationships. See infrahub://schema/{kind} for valid "
                "names. The value of a relationship is a peer, or a list of peers when its cardinality is many. "
                "Name a peer by its ID, or by its kind and human-friendly ID, e.g. "
                '{"name": "leaf-1", "site": "LocationSite__atl1", "tags": ["<id>", "BuiltinTag__blue"]}.'
            )
        ),
    ],
    id: Annotated[  # noqa: A002  # pylint: disable=redefined-builtin
        str | None,
        Field(default=None, description="UUID of an existing node to update. Omit to create a new node."),
    ] = None,
    hfid: Annotated[
        list[str] | None,
        Field(
            default=None,
            description=(
                "Human-friendly ID of an existing node to update, as a list of string segments. "
                "Omit to create a new node."
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    """Create or update a node in Infrahub on the active session branch.

    The session branch is auto-created on the first write of the session
    (named after ``INFRAHUB_MCP_BRANCH_PATTERN``, ``mcp/session-YYYYMMDD-<hex>``
    by default). Use ``propose_changes`` to open a
    review once your changes are ready.
    To discover available kinds, attributes and relationships, read the
    ``infrahub://schema`` resource. If your client does not support MCP resources,
    call the ``get_schema`` tool instead.

    - **Create**: omit both ``id`` and ``hfid``.
    - **Update**: supply either ``id`` or ``hfid`` to identify the target node.

    On an update, a relationship of cardinality one gets the given peer in place of its
    current one, and the peers of a relationship of cardinality many are **added**: the
    tool never removes the other peers. To remove a peer, use ``mutate_graphql``, for example
    ``mutation { RelationshipRemove(data: {id: "<node id>", name: "tags", nodes: [{id: "<peer id>"}]}) { ok } }``

    Parameters:
        kind: Node kind to create or update.
        data: Flat map of attributes and relationships ``{name: value}``.
        id: UUID of the node to update (update mode).
        hfid: Human-friendly ID segments of the node to update (update mode).

    Returns:
        Dict with node id, display_label (as it was before the call, so null for a new node),
        and branch on success. ``skipped_attributes`` and
        ``warning`` are present when ``data`` contains read-only attributes, or names that
        the kind does not have.
    """
    await refuse_unquoted_text(ctx, [id, hfid])
    client = get_client(ctx)
    session_branch = await resolve_session_branch(ctx)

    # Validate kind exists
    schema = await resolve_kind_schema(ctx, client, kind, session_branch)
    node = None
    if id is not None or hfid is not None:
        node = await _find_node(
            ctx, client, schema.kind, {"id": id} if id is not None else {"hfid": hfid}, session_branch
        )
        # The caller can name a generic, which does not have all the fields of the node.
        schema = await resolve_kind_schema(ctx, client, node.get_kind(), session_branch)
    names_hint = f"Check attribute and relationship names against infrahub://schema/{schema.kind}."
    # After the lookup of the node: its kind decides which values are refused, and the caller can name a generic.
    await _refuse_values(ctx, schema.kind, data)

    saved: list[str] = []
    try:
        fields = await read_node_data(client, schema, data, session_branch)
        if node is not None:
            await ctx.info(f"Updating {schema.kind} node on branch {session_branch}")
            await _update_node(ctx, client, node, fields, session_branch, saved)
        else:
            await _refuse_to_create(ctx, fields, schema.kind, names_hint)
            await ctx.info(f"Creating {schema.kind} node on branch {session_branch}")
            node = await _create_node(ctx, client, schema.kind, fields, session_branch)
    except InvalidFieldError as exc:
        await raise_tool_error(ctx, f"{exc} Nothing was saved.", names_hint)
    except GraphQLError as exc:
        await recover_after_write_error(ctx, exc)
        error = f"{exc} Already saved on the node: {', '.join(saved)}." if saved else exc
        await raise_tool_error(ctx=ctx, error=error, remediation=names_hint)

    result: dict[str, Any] = {
        "id": node.id,
        "display_label": node.display_label,
        "branch": session_branch,
    }
    if fields.skipped:
        logger.warning("Field(s) %s of %s node %s cannot be set; skipping", fields.skipped, schema.kind, node.id)
        result["skipped_attributes"] = fields.skipped
        result["warning"] = (
            f"{fields.skipped} were not saved: they are read-only, or they are not attributes or relationships "
            f"of {schema.kind}. Check infrahub://schema/{schema.kind}."
        )
    return result


@mcp.tool(
    tags={"nodes", "write"},
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=True),
)
async def node_delete(
    ctx: Context,
    kind: Annotated[str, Field(description="Kind of the node to delete. Check infrahub://schema.")],
    id: Annotated[  # noqa: A002  # pylint: disable=redefined-builtin
        str | None,
        Field(default=None, description="UUID of the node to delete."),
    ] = None,
    hfid: Annotated[
        list[str] | None,
        Field(default=None, description="Human-friendly ID of the node to delete, as a list of string segments."),
    ] = None,
) -> dict[str, Any]:
    """Delete a node in Infrahub on the active session branch.

    The deletion is applied to the session branch only and is not visible on the
    default branch until a proposed change is merged.
    To discover available kinds, read the ``infrahub://schema`` resource.
    If your client does not support MCP resources, call the ``get_schema``
    tool instead.

    Parameters:
        kind: Kind of the node.
        id: UUID of the node to delete.
        hfid: Human-friendly ID segments of the node to delete.

    Returns:
        Dict confirming deletion on success.
    """
    if id is None and hfid is None:
        await raise_tool_error(
            ctx=ctx,
            error="No node identifier provided.",
            remediation=_NO_IDENTIFIER_MSG,
        )
    await refuse_unquoted_text(ctx, [id, hfid])

    client = get_client(ctx)
    session_branch = await resolve_session_branch(ctx)

    schema = await resolve_kind_schema(ctx, client, kind, session_branch)

    get_kwargs: dict[str, Any] = {"kind": schema.kind, "branch": session_branch}
    if id is not None:
        get_kwargs["id"] = id
    else:
        get_kwargs["hfid"] = hfid

    await ctx.info(f"Deleting {kind} node on branch {session_branch}")
    async with explain_write_errors(
        ctx,
        f"Verify the node exists and has no relationships blocking deletion; check infrahub://schema/{kind}.",
        node_not_found="Verify the id/hfid is correct.",
    ):
        node = await client.get(**get_kwargs)
        await node.delete()

    return {"deleted_id": id or hfid, "branch": session_branch}


@mcp.tool(
    tags={"branches", "write"},
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False),
)
async def propose_changes(
    ctx: Context,
    title: Annotated[
        str,
        Field(description="Title for the proposed change (equivalent to a PR title)."),
    ],
    description: Annotated[
        str | None,
        Field(default=None, description="Optional description explaining the motivation for the changes."),
    ] = None,
    destination_branch: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Branch to merge into. Defaults to the instance's "
                "default branch (resolved automatically). "
                "Override only when merging into a non-default branch."
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    """Open a proposed change (pull request) from the active session branch to the default branch.

    Creates a ``CoreProposedChange`` in Infrahub so a human can review, approve,
    and merge the changes made during this session. The session branch remains
    active after calling this — you can continue making changes.

    Parameters:
        title: Title of the proposed change.
        description: Optional description of the changes.
        destination_branch: Target branch (default: resolved from Infrahub's default branch).

    Returns:
        Dict with proposed change id and branch details on success.
    """
    client = get_client(ctx)
    session_branch = get_session_branch(ctx)
    if session_branch is None:
        await raise_tool_error(
            ctx=ctx,
            error="No session branch exists yet.",
            remediation="Make at least one write (node_upsert, node_delete, mutate_graphql or run_generator) before "
            "proposing changes.",
        )

    if destination_branch is None:
        destination_branch = await get_default_branch(ctx)

    await ctx.info(f"Creating proposed change from branch {session_branch} to {destination_branch}")

    async with explain_errors(
        ctx, "Verify the destination branch exists and your session branch has changes to propose."
    ):
        node = await client.create(
            kind="CoreProposedChange",
            name={"value": title},
            source_branch={"value": session_branch},
            destination_branch={"value": destination_branch},
            description={"value": description or ""},
        )
        await node.save()

    return {
        "id": node.id,
        "title": title,
        "source_branch": session_branch,
        "destination_branch": destination_branch,
    }


@mcp.tool(
    tags={"graphql", "write"},
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=True),
)
@returns_infrahub_content
async def mutate_graphql(
    ctx: Context,
    query: Annotated[str, Field(description="GraphQL mutation to execute on the active session branch.")],
) -> dict[str, Any]:
    """Execute a GraphQL mutation against Infrahub — use only for complex writes that typed tools can't express.

    Prefer ``node_upsert`` (create or update a node, with its relationships) or
    ``node_delete`` (remove a node) for straightforward changes; they validate against
    the schema and produce clearer audit entries. Reach for ``mutate_graphql``
    when you need to remove peers, to change many nodes at once, or any mutation shape
    not covered by the typed tools. For reads, use ``query_graphql``.

    The mutation always runs on the **active session branch** (auto-created on the
    first write of the session, ``mcp/session-YYYYMMDD-<hex>`` by default). There is no branch
    override — writes are isolated to the session, and changes reach the default
    branch only through ``propose_changes`` and human review. To target a different
    branch deliberately, switch the session with ``reset_session_branch`` first.
    Branch- and schema-management mutations are rejected, and so is the merge of a proposed
    change: a person reviews it and merges it in Infrahub.

    To discover available kinds and their attributes, read the ``infrahub://schema``
    resource or call the ``get_schema`` tool.
    For the full GraphQL SDL, read ``infrahub://graphql-schema``.

    Parameters:
        query: GraphQL mutation to execute on the session branch.

    Returns:
        The result of the mutation.
    """
    check_graphql_document(query, allow="mutation")
    client = get_client(ctx)
    branch = await resolve_session_branch(ctx)

    async with explain_write_errors(
        ctx,
        "Call get_schema() to list valid kinds, or get_schema(kind='...') to see attributes and filters. "
        "Read infrahub://graphql-schema for the full GraphQL SDL.",
    ):
        return await client.execute_graphql(query=query, branch_name=branch)


@mcp.tool(
    tags={"session", "write"},
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False),
)
async def reset_session_branch(
    ctx: Context,
    branch: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "Target branch. Omit to drop the cached session branch so the next write "
                "creates a fresh one. Provide a name to make that branch the session branch "
                "(created if it does not exist and the name matches the configured pattern)."
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    """Reset or switch the active session branch for the calling client.

    Use this to recover or take control of which branch your writes target:

    - **No ``branch``** — clears the cached session branch; the next write
      auto-creates a fresh one. Useful after you have merged your work and want
      to start a new change set.
    - **With ``branch``** — makes the named branch the session branch. If it does
      not exist and the name matches the configured branch pattern, it is created
      and reported. The instance default branch and merged/read-only branches are
      rejected.

    Note: a merged or deleted session branch is recovered **automatically** on the
    next write — this tool is the explicit override on top of that.

    Scope: the session branch is kept per authenticated caller, and per MCP session
    when the client has one. Without credentials or an MCP session, all clients of
    the server share one session branch. A reset or switch applies to every
    conversation that shares the session branch.

    Parameters:
        branch: Target branch name, or omit to reset to a fresh auto-created branch.

    Returns:
        Dict with ``session_branch`` (active branch after the call, or null),
        ``previous_branch``, ``created`` (bool), and ``action``
        (``reset`` | ``switched`` | ``created``).
    """
    return await reset_or_switch_session_branch(ctx, branch)
