"""Tool that runs a generator of Infrahub on the session branch."""

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from httpx import TransportError
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import (
    GraphQLError,
    JsonDecodeError,
    ServerNotReachableError,
    ServerNotResponsiveError,
)
from infrahub_sdk.utils import is_valid_uuid
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client
from infrahub_mcp.errors import raise_tool_error
from infrahub_mcp.infrahub_tasks import edges
from infrahub_mcp.session_branch import recover_after_write_error, resolve_session_branch

mcp: FastMCP = FastMCP(name="Infrahub Generators")

_FIND_HINT = "List the generators with get_nodes(kind='CoreGeneratorDefinition')."

# ``selected`` counts the requested nodes that belong to the group: Infrahub ignores the others.
_DEFINITION_QUERY = """
query GeneratorDefinition(${variable}: {type}, $nodes: [ID!], $limit: Int, $with_nodes: Boolean!) {{
  CoreGeneratorDefinition({filter}: ${variable}) {{
    edges {{ node {{
      id
      name {{ value }}
      targets {{ node {{
        display_label
        members {{ count }}
        selected: members(ids: $nodes, limit: $limit) @include(if: $with_nodes) {{ edges {{ node {{ id }} }} }}
      }} }}
    }} }}
  }}
}}
"""
_QUERY_BY_ID = _DEFINITION_QUERY.format(variable="ids", type="[ID]", filter="ids")
_QUERY_BY_NAME = _DEFINITION_QUERY.format(variable="name", type="String", filter="name__value")

_RUN_MUTATION = """
mutation RunGenerator($id: String!, $nodes: [String!]) {
  CoreGeneratorDefinitionRun(data: { id: $id, nodes: $nodes }, wait_until_completion: false) {
    ok
    task { id }
  }
}
"""
_RUN_ALL_MUTATION = """
mutation RunGenerator($id: String!) {
  CoreGeneratorDefinitionRun(data: { id: $id }, wait_until_completion: false) {
    ok
    task { id }
  }
}
"""

# After one of these, Infrahub may have received the mutation and started the generator.
_ANSWER_LOST_ERRORS = (JsonDecodeError, KeyError, ServerNotReachableError, ServerNotResponsiveError, TransportError)


async def _find_definition(
    ctx: Context, client: InfrahubClient, generator: str, node_ids: list[str] | None, branch: str
) -> dict[str, Any]:
    """Return the generator definition with this ID or name on ``branch``."""
    by_id = is_valid_uuid(generator)
    variables: dict[str, Any] = {"ids": [generator]} if by_id else {"name": generator}
    variables |= {"nodes": node_ids or [], "limit": len(node_ids or []), "with_nodes": node_ids is not None}
    data = await client.execute_graphql(
        query=_QUERY_BY_ID if by_id else _QUERY_BY_NAME, variables=variables, branch_name=branch
    )
    definitions = edges(data, "CoreGeneratorDefinition")
    if not definitions:
        await raise_tool_error(ctx, f"No generator {generator!r} exists on branch {branch!r}.", _FIND_HINT)
    if len(definitions) > 1:
        ids = ", ".join(definition["id"] for definition in definitions)
        await raise_tool_error(
            ctx, f"Several generators have the name {generator!r}: {ids}.", "Pass the ID of the generator to run."
        )
    return definitions[0]


async def _count_targets(ctx: Context, definition: dict[str, Any], node_ids: list[str] | None) -> int:
    """Return on how many nodes the generator will run, or raise when Infrahub would skip some or all."""
    name = definition["name"]["value"]
    group = definition["targets"]["node"]
    if group is None or not group["members"]["count"]:
        await raise_tool_error(
            ctx,
            f"The generator {name!r} has no target: its group of targets is empty on the session branch.",
            "Add the nodes to the group of targets, then run the generator again.",
        )
    if node_ids is None:
        return group["members"]["count"]
    members = {node["id"] for node in edges(group, "selected")}
    unknown = [node_id for node_id in node_ids if node_id not in members]
    if unknown:
        await raise_tool_error(
            ctx,
            f"These nodes are not targets of the generator {name!r}: {', '.join(unknown)}. The generator did not run.",
            f"Pass the IDs of members of the group {group['display_label']!r}, or omit `target_node_ids` for all.",
        )
    return len(node_ids)


@mcp.tool(
    tags={"generators", "tasks", "write"},
    # Destructive: a generator deletes the nodes that it created earlier and no longer creates.
    annotations=ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=True),
)
async def run_generator(
    ctx: Context,
    generator: Annotated[
        str,
        Field(description="Name or ID of the generator (a CoreGeneratorDefinition node)."),
    ],
    target_node_ids: Annotated[
        list[str] | None,
        Field(
            default=None,
            min_length=1,
            description=(
                "IDs of the nodes to run the generator for. They must belong to the generator's group of targets. "
                "Omit to run it for every member of the group."
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    """Start a generator on the active session branch, and return the ID of its Infrahub task.

    A generator is code in a Git repository that Infrahub runs to create nodes from other
    nodes, for example the devices and interfaces of a site from the design of that site.
    It works on the session branch (auto-created on the first write of the session), so its
    changes reach the default branch only after a human reviews and merges the proposed change.

    A generator also **deletes** the nodes that it created in an earlier run and that it no
    longer creates. Review the changes on the session branch with ``get_branch_diff``. A node
    of a kind that does not support branches (``branch: agnostic`` in the schema) is created,
    changed or deleted on every branch at once, the default branch included, and
    ``get_branch_diff`` does not list it.

    This tool starts the generator and returns at once. Call ``wait_for_task`` with the
    returned ``task_id`` to get the result. Do not call this tool again to check progress:
    each call starts a new run. A run that has started cannot be stopped from here.

    To list the generators, call ``get_nodes(kind="CoreGeneratorDefinition")``.

    Parameters:
        generator: Name or ID of the generator.
        target_node_ids: IDs of the target nodes. Omit for all the targets.

    Returns:
        Dict with ``task_id``, ``generator``, ``generator_id``, ``branch`` and ``target_count``.
    """
    client = get_client(ctx)
    branch = await resolve_session_branch(ctx)
    node_ids = list(dict.fromkeys(target_node_ids)) if target_node_ids is not None else None

    try:
        definition = await _find_definition(ctx, client, generator, node_ids, branch)
    except GraphQLError as exc:
        await raise_tool_error(ctx, exc, _FIND_HINT)
    target_count = await _count_targets(ctx, definition, node_ids)

    name = definition["name"]["value"]
    await ctx.info(f"Running generator {name} for {target_count} nodes on branch {branch}")
    variables: dict[str, Any] = {"id": definition["id"]}
    if node_ids is not None:
        variables["nodes"] = node_ids
    try:
        data = await client.execute_graphql(
            query=_RUN_ALL_MUTATION if node_ids is None else _RUN_MUTATION, variables=variables, branch_name=branch
        )
        task_id = data["CoreGeneratorDefinitionRun"]["task"]["id"]
    except GraphQLError as exc:
        await recover_after_write_error(ctx, exc)
        await raise_tool_error(ctx, exc, "Check that your account can run generators on this branch.")
    except _ANSWER_LOST_ERRORS as exc:
        await raise_tool_error(
            ctx,
            f"Infrahub did not answer, so the generator {name!r} may have started ({type(exc).__name__}).",
            "Do not run it again yet. Look for its task with query_graphql: "
            f'query {{ InfrahubTask(related_node__ids: ["{definition["id"]}"], limit: 5) '
            "{ edges { node { id state branch created_at } } } }",
        )

    return {
        "task_id": task_id,
        "generator": name,
        "generator_id": definition["id"],
        "branch": branch,
        "target_count": target_count,
    }
