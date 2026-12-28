"""Error mapping shared by the tools and resources.

This module turns failures into the error texts clients receive:

- ``format_error`` and ``raise_tool_error`` build tool errors with an optional remediation hint.
- ``explain_errors`` turns an error that Infrahub returns into a tool error.
- ``kind_not_found`` and ``resolve_kind_schema`` handle an unknown schema kind the same way everywhere.
- ``check_graphql_document`` holds the GraphQL document policy of ``query_graphql`` and ``mutate_graphql``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from fastmcp.exceptions import ToolError
from graphql import OperationType
from graphql import parse as gql_parse
from graphql.error import GraphQLSyntaxError
from infrahub_sdk.exceptions import BranchNotFoundError, GraphQLError, NodeNotFoundError, SchemaNotFoundError

from infrahub_mcp.schema import get_valid_kinds_summary
from infrahub_mcp.schema_cache import get_cached_kind

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Iterator

    from fastmcp import Context
    from infrahub_sdk.client import InfrahubClient
    from infrahub_sdk.schema import MainSchemaTypesAPI

DEFAULT_KIND_NEXT_STEP = "Call get_schema() for details on any kind."

# Infrahub built-in mutations that operate independently of the target branch and
# would escape session-branch isolation: branch management can merge into / delete the
# default branch outside the propose_changes review gate; schema mutations alter the
# instance globally. Names confirmed against infrahub-sdk; update if the SDK adds more.
_BLOCKED_MUTATIONS = frozenset(
    {
        "BranchCreate",
        "BranchDelete",
        "BranchMerge",
        "BranchRebase",
        "BranchUpdate",
        "BranchValidate",
        "SchemaDropdownAdd",
        "SchemaDropdownRemove",
        "SchemaEnumAdd",
        "SchemaEnumRemove",
    }
)
_QUERY_OPERATION_ERRORS: dict[OperationType | None, str] = {
    OperationType.MUTATION: "Mutations are not allowed in query_graphql. Use mutate_graphql instead.",
    OperationType.SUBSCRIPTION: "Subscriptions are not allowed in query_graphql. Only queries are supported.",
}


def format_error(error: str | Exception, remediation: str | None = None) -> str:
    """Return the error text, followed by ``Remediation: <remediation>`` when a remediation is given."""
    msg = str(error) if isinstance(error, Exception) else error
    if remediation:
        msg = f"{msg}\n\nRemediation: {remediation}"
    return msg


async def raise_tool_error(ctx: Context, error: str | Exception, remediation: str | None = None) -> NoReturn:
    """Send the error text to the client log, then raise a ``ToolError`` with the remediation hint."""
    msg = str(error) if isinstance(error, Exception) else error
    await ctx.error(message=msg)
    raise ToolError(format_error(msg, remediation))


@asynccontextmanager
async def explain_errors(
    ctx: Context, next_step: str | None = None, *, node_not_found: str | None = None
) -> AsyncGenerator[None]:
    """Raise an error that Infrahub returns as a tool error that says what the agent can do next.

    ``node_not_found`` replaces ``next_step`` when the node does not exist. An error that has
    the same message in every tool passes unchanged: see ``infrahub_errors``.

    Raises:
        BranchNotFoundError: When the branch does not exist.
    """
    try:
        yield
    except BranchNotFoundError:
        raise
    except NodeNotFoundError as exc:
        await raise_tool_error(ctx, exc, node_not_found or next_step)
    except GraphQLError as exc:
        await raise_tool_error(ctx, exc, next_step)


async def kind_not_found(
    ctx: Context,
    client: InfrahubClient,
    kind: str,
    branch: str | None,
    *,
    next_step: str = DEFAULT_KIND_NEXT_STEP,
) -> tuple[str, str]:
    """Return the ``(error, remediation)`` pair for an unknown kind, listing the valid kinds."""
    valid = await get_valid_kinds_summary(ctx, branch=branch, client=client)
    return f"Schema not found for kind: {kind}.", f"{valid}\n{next_step}"


async def resolve_kind_schema(
    ctx: Context, client: InfrahubClient, kind: str, branch: str | None
) -> MainSchemaTypesAPI:
    """Return the schema of ``kind``, or raise the kind-not-found tool error."""
    try:
        return await get_cached_kind(ctx, kind=kind, branch=branch, client=client)
    except SchemaNotFoundError:
        await raise_tool_error(ctx, *await kind_not_found(ctx, client, kind, branch))


def _collect_field_names(node: Any) -> Iterator[str]:
    """Yield every field name reachable from a node's selection set.

    Recurses through inline fragments and nested selections so a privileged field
    cannot hide inside ``... on Mutation { ... }``. Named fragment definitions are
    scanned separately as top-level document definitions.
    """
    selection_set = getattr(node, "selection_set", None)
    if selection_set is None:
        return
    for selection in selection_set.selections:
        if getattr(selection, "kind", "") == "field":
            yield selection.name.value
        yield from _collect_field_names(selection)


def check_graphql_document(query: str, *, allow: Literal["query", "mutation"]) -> None:
    """Reject a GraphQL document that the calling tool does not accept.

    - ``allow="query"`` (``query_graphql``): rejects invalid syntax and any non-query operation.
    - ``allow="mutation"`` (``mutate_graphql``): rejects invalid syntax, any non-mutation
      operation, and branch- and schema-management mutations. Those bypass session-branch
      isolation and the human-review gate: branch changes go through ``reset_session_branch``
      and merges through ``propose_changes``. Field names are inspected recursively (inline
      fragments, fragment definitions) so a blocked mutation cannot be smuggled in via
      ``... on Mutation { ... }``.

    Raises:
        ToolError: When the document is not accepted.
    """
    try:
        document = gql_parse(query)
    except GraphQLSyntaxError as exc:
        if allow == "query":
            msg = f"Invalid GraphQL syntax: {exc}"
        else:
            msg = f"Invalid GraphQL syntax: {exc}. Fix the mutation and retry; read infrahub://graphql-schema for the SDL."
        raise ToolError(msg) from exc

    if allow == "query":
        for definition in document.definitions:
            query_error = _QUERY_OPERATION_ERRORS.get(getattr(definition, "operation", None))
            if query_error is not None:
                raise ToolError(query_error)
        return

    for definition in document.definitions:
        operation = getattr(definition, "operation", None)
        if operation is not None and operation != OperationType.MUTATION:
            msg = "mutate_graphql only accepts GraphQL mutations; use query_graphql for reads."
            raise ToolError(msg)
        for name in _collect_field_names(definition):
            if name in _BLOCKED_MUTATIONS:
                msg = (
                    f"Mutation '{name}' is not allowed via mutate_graphql. Branch and schema "
                    "management bypass session-branch isolation and the review gate. Use "
                    "reset_session_branch for branch changes and propose_changes to merge."
                )
                raise ToolError(msg)
