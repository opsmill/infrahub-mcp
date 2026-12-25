"""Tools that list the generators of Infrahub, and run one on the session branch."""

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from httpx import TransportError
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import (
    GraphQLError,
    JsonDecodeError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    URLNotFoundError,
)
from infrahub_sdk.utils import is_valid_uuid
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.connection import get_client
from infrahub_mcp.errors import raise_tool_error
from infrahub_mcp.infrahub_tasks import edges
from infrahub_mcp.session_branch import (
    get_default_branch,
    get_session_branch,
    recover_after_write_error,
    resolve_session_branch,
)

mcp: FastMCP = FastMCP(name="Infrahub Generators")
write_mcp: FastMCP = FastMCP(name="Infrahub Generator Runs")

_FIND_HINT = "List the generators with get_generators()."

# The caller gives ``$ids``, ``$name`` or neither: GraphQL drops an argument whose variable has no value.
_CATALOG_QUERY = """
query Generators($ids: [ID], $name: String, $limit: Int, $offset: Int) {{
  CoreGeneratorDefinition(ids: $ids, name__value: $name{page}) {{
    count
    edges {{ node {{
      id
      name {{ value }}
      description {{ value }}
      parameters {{ value }}
      query {{ node {{ name {{ value }} }} }}
      targets {{ node {{ id display_label {members} }} }}
    }} }}
  }}
}}
"""
_LIST_QUERY = _CATALOG_QUERY.format(page=", limit: $limit, offset: $offset", members="members { count }")
_TARGETS_QUERY = _CATALOG_QUERY.format(
    page="",
    members="members(limit: $limit, offset: $offset) { count edges { node { id display_label __typename } } }",
)

# ``selected`` counts the requested nodes that belong to the group: Infrahub ignores the others.
_DEFINITION_QUERY = """
query GeneratorDefinition($ids: [ID], $name: String, $nodes: [ID!], $limit: Int, $with_nodes: Boolean!) {
  CoreGeneratorDefinition(ids: $ids, name__value: $name) {
    edges { node {
      id
      name { value }
      targets { node {
        id
        display_label
        members { count }
        selected: members(ids: $nodes, limit: $limit) @include(if: $with_nodes) { edges { node { id } } }
      } }
    } }
  }
}
"""

# Without ``$nodes``, the generator runs for all its targets.
_RUN_MUTATION = """
mutation RunGenerator($id: String!, $nodes: [String!]) {
  CoreGeneratorDefinitionRun(data: { id: $id, nodes: $nodes }, wait_until_completion: false) {
    ok
    task { id }
  }
}
"""

# Infrahub adds the ID of the generator to a task only when a worker starts it.
_FIND_RUN_QUERY = (
    'query {{ started: InfrahubTask(related_node__ids: ["{generator_id}"], limit: 5) '
    "{{ edges {{ node {{ id state branch created_at }} }} }} "
    'waiting: InfrahubTask(workflow: ["request-generator-definition-run"], state: [SCHEDULED, PENDING, RUNNING], '
    "limit: 10) {{ edges {{ node {{ id state created_at parameters }} }} }} }}"
)

_MAX_PAGE = 200

# After one of these, Infrahub may have received the mutation and started the generator.
_ANSWER_LOST_ERRORS = (
    JsonDecodeError,
    KeyError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    TransportError,
    TypeError,
)


def _selector(generator: str) -> dict[str, Any]:
    """Return the query variable that selects ``generator``, which is an ID or a name."""
    return {"ids": [generator]} if is_valid_uuid(generator) else {"name": generator}


async def _only_definition(ctx: Context, data: dict[str, Any], generator: str, branch: str) -> dict[str, Any]:
    """Return the one generator definition in ``data``, or raise when there is none or several."""
    definitions = edges(data, "CoreGeneratorDefinition")
    if not definitions:
        await raise_tool_error(ctx, f"No generator {generator!r} exists on branch {branch!r}.", _FIND_HINT)
    if len(definitions) > 1:
        ids = ", ".join(definition["id"] for definition in definitions)
        await raise_tool_error(
            ctx, f"Several generators have the name {generator!r}: {ids}.", "Pass the ID of the generator."
        )
    return definitions[0]


def _describe(definition: dict[str, Any]) -> dict[str, Any]:
    group = definition["targets"]["node"]
    query = definition["query"]["node"]
    return {
        "id": definition["id"],
        "name": definition["name"]["value"],
        "description": definition["description"]["value"],
        "query": query["name"]["value"] if query else None,
        "parameters": definition["parameters"]["value"],
        "target_group": group["display_label"] if group else None,
        "target_group_id": group["id"] if group else None,
        "target_count": group["members"]["count"] if group else 0,
    }


def _targets(definition: dict[str, Any]) -> list[dict[str, Any]]:
    group = definition["targets"]["node"]
    members = edges(group, "members") if group else []
    return [{"id": node["id"], "label": node["display_label"], "kind": node["__typename"]} for node in members]


@mcp.tool(tags={"generators", "retrieve"}, annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True))
async def get_generators(
    ctx: Context,
    generator: Annotated[
        str | None,
        Field(
            default=None,
            description="Name or ID of a generator, to list its targets. Omit to list the generators.",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        Field(
            default=None,
            description="Branch to read. Defaults to the session branch, or to the default branch when there is none.",
        ),
    ] = None,
    limit: Annotated[
        int, Field(default=50, ge=1, le=_MAX_PAGE, description="Maximum number of generators, or of targets.")
    ] = 50,
    offset: Annotated[int, Field(default=0, ge=0, description="Number of generators, or of targets, to skip.")] = 0,
) -> dict[str, Any]:
    """List the generators of Infrahub, or the nodes that one generator can run for (its targets).

    A generator is code in a Git repository that Infrahub runs to create nodes from other
    nodes. Its targets are the members of a group. Call this tool before ``run_generator``:

    - ``get_generators()`` lists the generators, each with its query and its group of targets.
    - ``get_generators(generator="<name>")`` lists the targets of one generator, with their IDs.

    The tool reads the session branch by default, because ``run_generator`` runs there: the
    list contains the nodes that you added to a group in this session.

    Parameters:
        generator: Name or ID of a generator. Omit to list the generators.
        branch: Branch to read.
        limit: Maximum number of generators or targets to return.
        offset: Number of generators or targets to skip.

    Returns:
        Dict with ``branch``, ``total_count``, ``has_more``, and either ``generators`` (each with
        ``id``, ``name``, ``description``, ``query``, ``parameters``, ``target_group``,
        ``target_group_id`` and ``target_count``), or ``generator`` (the same fields) and
        ``targets`` (each with ``id``, ``label`` and ``kind``).
    """
    client = get_client(ctx)
    branch = branch or get_session_branch(ctx) or await get_default_branch(ctx)
    query = _LIST_QUERY if generator is None else _TARGETS_QUERY
    variables: dict[str, Any] = {"limit": limit, "offset": offset}
    if generator is not None:
        variables |= _selector(generator)
    try:
        data = await client.execute_graphql(query=query, variables=variables, branch_name=branch)
    except URLNotFoundError:
        await raise_tool_error(
            ctx, f"The branch {branch!r} does not exist.", "Read infrahub://branches, and pass another `branch`."
        )
    except GraphQLError as exc:
        await raise_tool_error(ctx, exc, "Check that your account can read the generators on this branch.")

    if generator is None:
        found = [_describe(definition) for definition in edges(data, "CoreGeneratorDefinition")]
        total_count = data["CoreGeneratorDefinition"]["count"]
        page: dict[str, Any] = {"generators": found}
    else:
        definition = await _only_definition(ctx, data, generator, branch)
        found = _targets(definition)
        page = {"generator": _describe(definition), "targets": found}
        total_count = page["generator"]["target_count"]
    return {"branch": branch, **page, "total_count": total_count, "has_more": offset + len(found) < total_count}


async def _find_definition(
    ctx: Context, client: InfrahubClient, generator: str, node_ids: list[str] | None, branch: str
) -> dict[str, Any]:
    """Return the generator definition with this ID or name on ``branch``."""
    variables = _selector(generator)
    variables |= {"nodes": node_ids or [], "limit": len(node_ids or []), "with_nodes": node_ids is not None}
    data = await client.execute_graphql(query=_DEFINITION_QUERY, variables=variables, branch_name=branch)
    return await _only_definition(ctx, data, generator, branch)


async def _count_targets(ctx: Context, definition: dict[str, Any], node_ids: list[str] | None) -> int:
    """Return on how many nodes the generator will run, or raise when Infrahub would skip some or all."""
    name = definition["name"]["value"]
    group = definition["targets"]["node"]
    if group is None:
        await raise_tool_error(
            ctx,
            f"The generator {name!r} has no group of targets on the session branch.",
            "Ask the user to check `targets` for this generator in the .infrahub.yml file of its repository.",
        )
    if not group["members"]["count"]:
        await raise_tool_error(
            ctx,
            f"The generator {name!r} has no target: its group {group['display_label']!r} is empty on this branch.",
            f'Add nodes to the group with node_upsert (`data`: {{"member_of_groups": ["{group["id"]}"]}}), '
            "then run the generator again.",
        )
    if node_ids is None:
        return group["members"]["count"]
    members = {node["id"] for node in edges(group, "selected")}
    unknown = [node_id for node_id in node_ids if node_id not in members]
    if unknown:
        await raise_tool_error(
            ctx,
            f"These nodes are not targets of the generator {name!r}: {', '.join(unknown)}. The generator did not run.",
            f"Pass IDs that get_generators(generator={name!r}) returns, or omit `target_node_ids` for all.",
        )
    return len(node_ids)


@write_mcp.tool(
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

    To list the generators and the nodes that each one can run for, call ``get_generators``.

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
        data = await client.execute_graphql(query=_RUN_MUTATION, variables=variables, branch_name=branch)
        task_id = data["CoreGeneratorDefinitionRun"]["task"]["id"]
    except GraphQLError as exc:
        await recover_after_write_error(ctx, exc)
        await raise_tool_error(ctx, exc, "Check that your account can run generators on this branch.")
    except _ANSWER_LOST_ERRORS as exc:
        await raise_tool_error(
            ctx,
            f"Infrahub did not return the ID of the task, so the generator {name!r} may have started "
            f"({type(exc).__name__}).",
            "Do not run it again yet: its task may still wait for a worker. The query below returns the tasks of this "
            "generator that have started, and those of every generator that have not: compare the generator ID and the "
            "branch in their `parameters`. When no task matches, send the query again after one minute, and run the "
            "generator again only if there is still none. "
            f"Send it with query_graphql: {_FIND_RUN_QUERY.format(generator_id=definition['id'])}",
        )

    return {
        "task_id": task_id,
        "generator": name,
        "generator_id": definition["id"],
        "branch": branch,
        "target_count": target_count,
    }
