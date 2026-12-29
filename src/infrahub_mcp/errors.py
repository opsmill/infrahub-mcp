"""Error mapping shared by the tools and resources.

This module turns failures into the error texts clients receive:

- ``format_error`` and ``raise_tool_error`` build tool errors with an optional remediation hint.
- ``explain_errors`` turns an error that Infrahub returns into a tool error.
- ``kind_not_found`` and ``resolve_kind_schema`` handle an unknown schema kind the same way everywhere.
- ``check_graphql_document`` holds the GraphQL document policy of ``query_graphql`` and ``mutate_graphql``.
- ``refused_value`` holds the policy of the values that ``node_upsert`` saves, and ``refuse_unquoted_text``
  the policy of the identifiers, filters and search texts.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any, Literal, NoReturn

from fastmcp.exceptions import ToolError
from graphql import DefinitionNode, FieldNode, Lexer, ObjectValueNode, OperationType, Source, TokenKind, ValueNode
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
_PROPOSED_CHANGE_KIND = "CoreProposedChange"
_PROPOSED_CHANGE_WRITES = frozenset(f"{_PROPOSED_CHANGE_KIND}{action}" for action in ("Create", "Update", "Upsert"))
# An update to `merged` merges the source branch, and one to `merging` leaves the proposed change in that state.
_SETTABLE_STATES = frozenset({"open", "closed", "canceled"})
_MERGE_REFUSED = (
    "This server does not merge a proposed change: a person reviews it and merges it in Infrahub. "
    f"Here, its `state` can only be set to one of these values: {', '.join(sorted(_SETTABLE_STATES))}. "
    "`data` and `state` cannot be GraphQL variables."
)
_STORED_QUERY_KIND = "CoreGraphQLQuery"
_CONVERSION_REFUSED = (
    f"This server does not convert a node to a {_STORED_QUERY_KIND}, because Infrahub could run its text later without "
    "the checks of this server. Write `data` and `target_kind` as literal values, not as GraphQL variables."
)
_STORED_MUTATION_REFUSED = (
    "The write tools do not save the text of a GraphQL mutation, because Infrahub could run it later without the "
    "checks of this server. A person can save it in Infrahub."
)
_GRAPHQL_NAME = re.compile(r"[_A-Za-z][_0-9A-Za-z]*")
_UNQUOTED_TEXT_RULE = (
    "A text cannot start with '$', and the key of an object can only contain letters, digits and underscores, "
    "and cannot start with a digit."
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


def _collect_fields(node: Any) -> Iterator[FieldNode]:
    """Yield every field reachable from a node's selection set.

    Recurses through inline fragments and nested selections so a privileged field
    cannot hide inside ``... on Mutation { ... }``. Named fragment definitions are
    scanned separately as top-level document definitions.
    """
    selection_set = getattr(node, "selection_set", None)
    if selection_set is None:
        return
    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            yield selection
        yield from _collect_fields(selection)


def _input_values(field: FieldNode, *path: str) -> Iterator[ValueNode]:
    """Yield each value at ``path`` in the ``data`` of a mutation.

    A variable on the way is yielded instead, because its value can contain any field.
    """
    values = [argument.value for argument in field.arguments if argument.name.value == "data"]
    for name in path:
        values = [
            found
            for value in values
            for found in (
                [item.value for item in value.fields if item.name.value == name]
                if isinstance(value, ObjectValueNode)
                else [value]
            )
        ]
    yield from values


def _refusal(field: FieldNode) -> str | None:
    """Return why ``mutate_graphql`` refuses a mutation, or None when it accepts the mutation."""
    name = field.name.value
    if name in _BLOCKED_MUTATIONS:
        return (
            "Branch and schema management bypass session-branch isolation and the review gate. "
            "Use reset_session_branch for branch changes, and propose_changes to open a proposed change, "
            "which a person merges."
        )
    if name == f"{_PROPOSED_CHANGE_KIND}Merge":
        return _MERGE_REFUSED
    if name in _PROPOSED_CHANGE_WRITES:
        states = [getattr(value, "value", None) for value in _input_values(field, "state", "value")]
        return None if set(states) <= _SETTABLE_STATES else _MERGE_REFUSED
    if name == "ConvertObjectType":
        kinds = [getattr(value, "value", _STORED_QUERY_KIND) for value in _input_values(field, "target_kind")]
        return _CONVERSION_REFUSED if _STORED_QUERY_KIND in kinds else None
    return None


def _refuse_mutations(definition: DefinitionNode) -> None:
    for field in _collect_fields(definition):
        reason = _refusal(field)
        if reason is not None:
            msg = f"Mutation '{field.name.value}' is not allowed via mutate_graphql. {reason}"
            raise ToolError(msg)


def _is_graphql_mutation(text: str) -> bool:
    """Tell whether Infrahub could execute ``text`` as a GraphQL mutation."""
    if "mutation" not in text:
        return False
    try:
        definitions = gql_parse(text).definitions
    except GraphQLSyntaxError as exc:
        # The version of graphql-core that Infrahub uses can accept more nested levels than this one.
        return "nested too deeply" in exc.message
    return any(getattr(definition, "operation", None) == OperationType.MUTATION for definition in definitions)


def _string_values(document: str) -> Iterator[str]:
    lexer = Lexer(Source(document))
    while (token := lexer.advance()).kind != TokenKind.EOF:
        if token.kind in {TokenKind.STRING, TokenKind.BLOCK_STRING}:
            yield token.value or ""


def find_unquoted_text(value: Any) -> str | None:
    """Return the first text that starts with ``$``, or key that is not a GraphQL name: the SDK writes both unquoted."""
    if isinstance(value, str):
        return value if value.startswith("$") else None
    if isinstance(value, dict):
        for key, item in value.items():
            if _GRAPHQL_NAME.fullmatch(key) is None:
                return key
            if (text := find_unquoted_text(item)) is not None:
                return text
    if isinstance(value, list):
        return next((text for item in value if (text := find_unquoted_text(item)) is not None), None)
    return None


def refused_value(kind: str, name: str, value: Any) -> str | None:
    """Return why ``node_upsert`` does not save ``value`` in the attribute ``name``, or None when it does."""
    is_text = isinstance(value, str)
    if (kind, name) == (_PROPOSED_CHANGE_KIND, "state") and not (is_text and value in _SETTABLE_STATES):
        return _MERGE_REFUSED
    if is_text:
        return f"The value of {name!r} is refused. {_STORED_MUTATION_REFUSED}" if _is_graphql_mutation(value) else None
    text = find_unquoted_text(value)
    if text is None:
        return None
    return (
        f"The value of {name!r} contains {text!r}. In a list or an object: {_UNQUOTED_TEXT_RULE} "
        "mutate_graphql can save such a text, but not such a key."
    )


async def refuse_unquoted_text(ctx: Context, value: Any) -> None:
    """Raise when an identifier, a filter or a search text would become a part of the GraphQL request of the SDK."""
    text = find_unquoted_text(value)
    if text is not None:
        await raise_tool_error(
            ctx,
            f"{text!r} is not accepted here. {_UNQUOTED_TEXT_RULE}",
            "Use query_graphql or mutate_graphql for a text that starts with '$'.",
        )


def check_graphql_document(query: str, *, allow: Literal["query", "mutation"]) -> None:
    """Reject a GraphQL document that the calling tool does not accept.

    - ``allow="query"`` (``query_graphql``): rejects invalid syntax and any non-query operation.
    - ``allow="mutation"`` (``mutate_graphql``): rejects invalid syntax, any non-mutation
      operation, branch- and schema-management mutations, and the merge of a proposed change.
      Those bypass session-branch isolation and the human-review gate: branch changes go
      through ``reset_session_branch``, and a person merges the proposed change that
      ``propose_changes`` opened. Fields are inspected recursively (inline fragments, fragment
      definitions) so a blocked mutation cannot be smuggled in via ``... on Mutation { ... }``.
      The string values are inspected too, because one of them can be a mutation that Infrahub
      stores and runs later.

    Raises:
        ToolError: When the document is not accepted.
    """
    try:
        document = gql_parse(query)
    except GraphQLSyntaxError as exc:
        if allow == "query":
            msg = f"Invalid GraphQL syntax: {exc}"
        else:
            msg = (
                f"Invalid GraphQL syntax: {exc}. "
                "Fix the mutation and retry; read infrahub://graphql-schema for the SDL."
            )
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
        _refuse_mutations(definition)
    if any(map(_is_graphql_mutation, _string_values(query))):
        raise ToolError(_STORED_MUTATION_REFUSED)
