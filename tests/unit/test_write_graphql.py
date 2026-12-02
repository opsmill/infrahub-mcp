"""Exercise GraphQL write validation before session creation and SDK execution."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from infrahub_mcp.tools.write import _assert_no_privileged_mutations, mutate_graphql


@pytest.mark.parametrize(
    ("query", "error"),
    [
        ("# A comment\nquery { CoreTag { edges { node { id } } } }", "only accepts GraphQL mutations"),
        ("subscription { changed { id } }", "only accepts GraphQL mutations"),
        ("mutation { CoreTagCreate { ok } } query { CoreTag { edges { node { id } } } }", "only accepts"),
        ('# A comment\nmutation { alias: BranchMerge(data: {name: "main"}) { ok } }', "not allowed"),
        ('mutation { ... on Mutation { alias: BranchDelete(data: {name: "main"}) { ok } } }', "not allowed"),
        (
            "fragment Hidden on Mutation { alias: SchemaEnumRemove(data: {}) { ok } } mutation { ...Hidden }",
            "not allowed",
        ),
        ("mutation { broken(", "Invalid GraphQL syntax"),
        ("# comment only", "Invalid GraphQL syntax"),
    ],
    ids=[
        "query",
        "subscription",
        "mixed-operations",
        "comment-and-alias",
        "inline-fragment",
        "named-fragment",
        "syntax",
        "comment-only",
    ],
)
async def test_invalid_mutation_has_no_sdk_or_session_side_effects(query: str, error: str) -> None:
    with (
        patch("infrahub_mcp.tools.write.get_client") as get_client,
        patch("infrahub_mcp.tools.write.resolve_session_branch", new_callable=AsyncMock) as session_branch,
    ):
        with pytest.raises(ToolError, match=error):
            await mutate_graphql(ctx=MagicMock(), query=query)

    get_client.assert_not_called()
    session_branch.assert_not_awaited()


@pytest.mark.parametrize(
    "query",
    [
        'mutation { CoreTagCreate(data: {name: {value: "web"}}) { ok } }',
        '# BranchMerge is a comment\nmutation { CoreTagCreate(data: {name: {value: "BranchDelete"}}) { ok } }',
        'fragment Result on CreateResult { ok } mutation { CoreTagCreate(data: {name: {value: "web"}}) { ...Result } }',
    ],
    ids=["ordinary", "blocked-names-in-comment-and-string", "fragment-first"],
)
async def test_valid_mutation_uses_session_branch_and_preserves_document(query: str) -> None:
    expected = {"CoreTagCreate": {"ok": True}}
    client = MagicMock()
    client.execute_graphql = AsyncMock(return_value=expected)
    ctx = MagicMock()

    with (
        patch("infrahub_mcp.tools.write.get_client", return_value=client),
        patch("infrahub_mcp.tools.write.resolve_session_branch", new_callable=AsyncMock) as session_branch,
    ):
        session_branch.return_value = "mcp/session-test"
        result = await mutate_graphql(ctx=ctx, query=query)

    assert result == expected
    session_branch.assert_awaited_once_with(ctx)
    client.execute_graphql.assert_awaited_once_with(query=query, branch_name="mcp/session-test")


class TestPrivilegedMutationGuard:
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
            _assert_no_privileged_mutations(query)

    def test_blocks_privileged_mutation_in_inline_fragment(self) -> None:
        # Must not be smuggled past the guard via a root inline fragment.
        with pytest.raises(ToolError):
            _assert_no_privileged_mutations('mutation { ... on Mutation { BranchMerge(data: {name: "x"}) { ok } } }')

    def test_blocks_privileged_mutation_in_fragment_spread(self) -> None:
        with pytest.raises(ToolError):
            _assert_no_privileged_mutations(
                'mutation { ...Evil } fragment Evil on Mutation { BranchMerge(data: {name: "x"}) { ok } }'
            )

    def test_rejects_non_mutation_operation(self) -> None:
        # mutate_graphql must reject reads (and subscriptions) — use query_graphql instead.
        with pytest.raises(ToolError, match="query_graphql"):
            _assert_no_privileged_mutations("query { CoreTag { edges { node { id } } } }")

    def test_allows_normal_node_mutation(self) -> None:
        # A regular data mutation must pass through untouched.
        _assert_no_privileged_mutations('mutation { CoreTagCreate(data: {name: {value: "web"}}) { ok } }')

    def test_rejects_invalid_syntax(self) -> None:
        with pytest.raises(ToolError, match="retry"):
            _assert_no_privileged_mutations("mutation { broken(")
