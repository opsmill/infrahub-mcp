"""Tests for the error mapping module: tool errors, kind resolution and the GraphQL document policy."""

from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ResourceError, ToolError
from infrahub_sdk.exceptions import (
    BranchNotFoundError,
    GraphQLError,
    NodeNotFoundError,
    SchemaNotFoundError,
    ServerNotReachableError,
)

from infrahub_mcp.errors import (
    DEFAULT_KIND_NEXT_STEP,
    check_graphql_document,
    explain_errors,
    format_error,
    kind_not_found,
    raise_tool_error,
    resolve_kind_schema,
)
from infrahub_mcp.resources.schema import schema_kind_detail
from tests.unit.conftest import make_app_context


def _schema_node(namespace: str, label: str | None = None) -> MagicMock:
    node = MagicMock()
    node.namespace = namespace
    node.label = label
    return node


def _fake_client() -> MagicMock:
    """Client whose catalog holds two user kinds (out of order) and one internal kind."""
    client = MagicMock()
    client.schema.all = AsyncMock(
        return_value={
            "InfraSite": _schema_node("Infra", "Site"),
            "InfraDevice": _schema_node("Infra", "Device"),
            "InternalAccount": _schema_node("Internal"),
        }
    )
    client.schema.get = AsyncMock(side_effect=SchemaNotFoundError(identifier="Unknown"))
    return client


def _fake_ctx(client: Any = None) -> MagicMock:
    ctx = MagicMock()
    ctx.error = AsyncMock()
    ctx.request_context.lifespan_context = make_app_context(client=client)
    return ctx


@pytest.mark.parametrize(
    ("error", "remediation", "expected"),
    [
        ("Boom.", None, "Boom."),
        ("Boom.", "", "Boom."),
        (ValueError("Boom."), None, "Boom."),
        ("Boom.", "Retry later.", "Boom.\n\nRemediation: Retry later."),
        (ValueError("Boom."), "Retry later.", "Boom.\n\nRemediation: Retry later."),
    ],
    ids=["str", "empty-remediation", "exception", "str-with-remediation", "exception-with-remediation"],
)
def test_format_error(error: str | Exception, remediation: str | None, expected: str) -> None:
    assert format_error(error, remediation) == expected


async def test_raise_tool_error_logs_error_text_only() -> None:
    ctx = _fake_ctx()
    with pytest.raises(ToolError) as exc_info:
        await raise_tool_error(ctx, RuntimeError("Boom."), remediation="Retry later.")
    assert str(exc_info.value) == "Boom.\n\nRemediation: Retry later."
    ctx.error.assert_awaited_once_with(message="Boom.")


async def test_explain_errors_adds_the_next_step_to_an_error_of_infrahub() -> None:
    ctx = _fake_ctx()
    refused = GraphQLError(errors=[], message="Permission denied")

    with pytest.raises(ToolError) as raised:
        async with explain_errors(ctx, "Check your account."):
            raise refused

    assert str(raised.value) == "Permission denied\n\nRemediation: Check your account."
    ctx.error.assert_awaited_once_with(message="Permission denied")


@pytest.mark.parametrize(
    ("node_not_found", "expected"),
    [("Check the ID.", "Remediation: Check the ID."), (None, "Remediation: Check your account.")],
)
async def test_explain_errors_can_have_another_next_step_for_an_unknown_node(
    node_not_found: str | None, expected: str
) -> None:
    with pytest.raises(ToolError) as raised:
        async with explain_errors(_fake_ctx(), "Check your account.", node_not_found=node_not_found):
            raise NodeNotFoundError(identifier="gone")

    assert str(raised.value).endswith(expected)


@pytest.mark.parametrize(
    "error",
    [
        BranchNotFoundError(identifier="gone"),
        ServerNotReachableError(address="http://infrahub.test"),
        ToolError("Pass the ID of the generator."),
        KeyError("data"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_explain_errors_does_not_change_the_other_errors(error: Exception) -> None:
    ctx = _fake_ctx()

    with pytest.raises(type(error)) as raised:
        async with explain_errors(ctx, "Check your account."):
            raise error

    assert raised.value is error
    ctx.error.assert_not_awaited()


async def test_kind_not_found_lists_sorted_valid_kinds() -> None:
    client = _fake_client()
    ctx = _fake_ctx(client)
    with patch("infrahub_mcp.schema.get_cached_branch_schema", new_callable=AsyncMock) as branch_read:
        branch_read.return_value.nodes = client.schema.all.return_value
        error, remediation = await kind_not_found(ctx, client, "Unknown", "main")
    assert error == "Schema not found for kind: Unknown."
    assert remediation == f"Valid kinds: InfraDevice, InfraSite\n{DEFAULT_KIND_NEXT_STEP}"
    branch_read.assert_awaited_once_with(ctx, branch="main", client=client)


async def test_kind_not_found_custom_next_step() -> None:
    client = _fake_client()
    ctx = _fake_ctx(client)
    with patch("infrahub_mcp.schema.get_cached_branch_schema", new_callable=AsyncMock) as branch_read:
        branch_read.return_value.nodes = client.schema.all.return_value
        _, remediation = await kind_not_found(ctx, client, "Unknown", None, next_step="Do this.")
    assert remediation == "Valid kinds: InfraDevice, InfraSite\nDo this."


async def test_resolve_kind_schema_returns_schema() -> None:
    client = _fake_client()
    schema = MagicMock()
    ctx = _fake_ctx(client)
    with patch("infrahub_mcp.errors.get_cached_kind", new_callable=AsyncMock, return_value=schema) as cached_kind:
        assert await resolve_kind_schema(ctx, client, "InfraSite", "main") is schema
    cached_kind.assert_awaited_once_with(ctx, kind="InfraSite", branch="main", client=client)


async def test_resolve_kind_schema_unknown_kind_raises_tool_error() -> None:
    client = _fake_client()
    ctx = _fake_ctx(client)
    with (
        patch("infrahub_mcp.errors.get_cached_kind", new_callable=AsyncMock) as cached_kind,
        patch("infrahub_mcp.schema.get_cached_branch_schema", new_callable=AsyncMock) as branch_read,
    ):
        cached_kind.side_effect = SchemaNotFoundError(identifier="Unknown")
        branch_read.return_value.nodes = client.schema.all.return_value
        with pytest.raises(ToolError) as exc_info:
            await resolve_kind_schema(ctx, client, "Unknown", "main")
    assert str(exc_info.value) == (
        "Schema not found for kind: Unknown.\n\nRemediation: Valid kinds: InfraDevice, InfraSite\n"
        "Call get_schema() for details on any kind."
    )
    ctx.error.assert_awaited_once_with(message="Schema not found for kind: Unknown.")


@pytest.mark.parametrize(
    ("query", "allow", "expected"),
    [
        ("query { broken(", "query", r"(?s)^Invalid GraphQL syntax: Syntax Error: (?!.*Fix the mutation).*\^$"),
        (
            "mutation { broken(",
            "mutation",
            r"(?s)^Invalid GraphQL syntax: Syntax Error: .*\^\. Fix the mutation and retry; read infrahub://graphql-schema for the SDL\.$",
        ),
        (
            'mutation { CoreTagCreate(data: {name: {value: "web"}}) { ok } }',
            "query",
            r"^Mutations are not allowed in query_graphql\. Use mutate_graphql instead\.$",
        ),
        (
            "query { CoreTag { edges { node { id } } } }",
            "mutation",
            r"^mutate_graphql only accepts GraphQL mutations; use query_graphql for reads\.$",
        ),
        (
            'mutation { ... on Mutation { BranchMerge(data: {name: "x"}) { ok } } }',
            "mutation",
            r"^Mutation 'BranchMerge' is not allowed via mutate_graphql\. .*propose_changes to merge\.$",
        ),
    ],
    ids=[
        "query-syntax",
        "mutation-syntax",
        "mutation-in-query-mode",
        "query-in-mutation-mode",
        "blocked-mutation-in-inline-fragment",
    ],
)
def test_check_graphql_document_rejects(query: str, allow: Literal["query", "mutation"], expected: str) -> None:
    with pytest.raises(ToolError, match=expected):
        check_graphql_document(query, allow=allow)


@pytest.mark.parametrize(
    ("query", "allow"),
    [
        ("query { CoreTag { edges { node { id } } } }", "query"),
        ('mutation { CoreTagCreate(data: {name: {value: "web"}}) { ok } }', "mutation"),
    ],
    ids=["query-mode", "mutation-mode"],
)
def test_check_graphql_document_accepts_valid_document(query: str, allow: Literal["query", "mutation"]) -> None:
    check_graphql_document(query, allow=allow)


class TestPrivilegedMutationGuard:
    """The ``allow="mutation"`` policy, moved from ``tools/write.py``."""

    @pytest.mark.parametrize(
        "query",
        [
            'mutation { BranchMerge(data: {name: "x"}) { ok } }',
            'mutation { BranchRebase(data: {name: "x"}) { ok } }',
            'mutation { BranchDelete(data: {name: "x"}) { ok } }',
            'mutation { BranchCreate(data: {name: "x"}) { ok } }',
            "mutation { SchemaDropdownAdd(data: {}) { ok } }",
            "mutation { SchemaEnumRemove(data: {}) { ok } }",
        ],
    )
    def test_blocks_privileged_mutations(self, query: str) -> None:
        # Error must point the agent at the supported path (recovery guidance).
        with pytest.raises(ToolError, match="reset_session_branch"):
            check_graphql_document(query, allow="mutation")

    def test_blocks_privileged_mutation_in_inline_fragment(self) -> None:
        # Must not be smuggled past the guard via a root inline fragment.
        with pytest.raises(ToolError):
            check_graphql_document(
                'mutation { ... on Mutation { BranchMerge(data: {name: "x"}) { ok } } }', allow="mutation"
            )

    def test_blocks_privileged_mutation_in_fragment_spread(self) -> None:
        with pytest.raises(ToolError):
            check_graphql_document(
                'mutation { ...Evil } fragment Evil on Mutation { BranchMerge(data: {name: "x"}) { ok } }',
                allow="mutation",
            )

    def test_rejects_non_mutation_operation(self) -> None:
        # mutate_graphql must reject reads (and subscriptions) — use query_graphql instead.
        with pytest.raises(ToolError, match="query_graphql"):
            check_graphql_document("query { CoreTag { edges { node { id } } } }", allow="mutation")

    def test_allows_normal_node_mutation(self) -> None:
        # A regular data mutation must pass through untouched.
        check_graphql_document('mutation { CoreTagCreate(data: {name: {value: "web"}}) { ok } }', allow="mutation")

    def test_rejects_invalid_syntax(self) -> None:
        with pytest.raises(ToolError, match="retry"):
            check_graphql_document("mutation { broken(", allow="mutation")


async def test_schema_resource_unknown_kind_lists_valid_kinds() -> None:
    """Reading infrahub://schema/Unknown gives the shared kind-not-found text (FR-012)."""
    client = _fake_client()
    ctx = _fake_ctx(client)
    with (
        patch("infrahub_mcp.resources.schema.get_schema_detail", new_callable=AsyncMock) as detail,
        patch("infrahub_mcp.schema.get_cached_branch_schema", new_callable=AsyncMock) as branch_read,
    ):
        detail.side_effect = SchemaNotFoundError(identifier="Unknown")
        branch_read.return_value.nodes = client.schema.all.return_value
        with pytest.raises(ResourceError) as exc_info:
            await schema_kind_detail("Unknown", ctx)
    message = str(exc_info.value)
    assert "Valid kinds:" in message
    assert message == (
        "Schema not found for kind: Unknown.\n\nRemediation: Valid kinds: InfraDevice, InfraSite\n"
        "Read infrahub://schema to list valid kind names."
    )
