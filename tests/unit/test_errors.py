"""Tests for the error mapping module: tool errors, kind resolution and the GraphQL document policy."""

import json
from contextlib import nullcontext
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
            r"^Mutation 'BranchMerge' is not allowed via mutate_graphql\. .*reset_session_branch.*which a person merges\.$",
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


def _update_state(state: str, variables: str = "", *, action: str = "Update") -> str:
    return f'mutation {variables} {{ CoreProposedChange{action}(data: {{id: "x", state: {state}}}) {{ ok }} }}'


def _store_query(text: str) -> str:
    return f"mutation {{ CoreGraphQLQueryCreate(data: {{query: {{value: {json.dumps(text)}}}}}) {{ ok }} }}"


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

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param('mutation { CoreProposedChangeMerge(data: {id: "x"}) { ok } }', id="merge"),
            pytest.param(
                'mutation { close: CoreProposedChangeMerge(data: {id: "x"}, wait_until_completion: false) { ok } }',
                id="alias",
            ),
            pytest.param(
                'mutation { ...F } fragment F on Mutation { CoreProposedChangeMerge(data: {id: "x"}) { ok } }',
                id="fragment",
            ),
            pytest.param(_update_state('{value: "merged"}'), id="update"),
            pytest.param(_update_state('{value: "merged"}', action="Upsert"), id="upsert"),
            pytest.param(_update_state('{value: "merged"}', action="Create"), id="create"),
            pytest.param(_update_state('{is_protected: true, value: "merged"}'), id="with-metadata"),
            pytest.param(_update_state('{value: "\\u006derged"}'), id="escaped"),
            pytest.param(_update_state('{value: """merged"""}'), id="block-string"),
            pytest.param(_update_state("{value: MERGED}"), id="enum"),
            pytest.param(_update_state('{value: "merging"}'), id="merging"),
            pytest.param(_update_state('{value: "open", value: "merged"}'), id="value-twice"),
            pytest.param(_update_state('{value: "open"}, state: {value: "merged"}'), id="state-twice"),
            pytest.param(_update_state("{value: $s}", '($s: String = "merged")'), id="variable-value"),
            pytest.param(_update_state("$s", '($s: TextAttributeUpdate = {value: "merged"})'), id="variable-state"),
            pytest.param(
                "mutation ($d: CoreProposedChangeUpdateInput!"
                ' = {id: "x", state: {value: "merged"}}) { CoreProposedChangeUpdate(data: $d) { ok } }',
                id="variable-data",
            ),
        ],
    )
    def test_refuses_to_merge_a_proposed_change(self, query: str) -> None:
        """Infrahub merges the source branch when an update sets the state of its proposed change to ``merged``."""
        with pytest.raises(ToolError, match=r"a person reviews it and merges it in Infrahub.*canceled, closed, open"):
            check_graphql_document(query, allow="mutation")

    @pytest.mark.parametrize(
        "query",
        [
            pytest.param(_update_state('{value: "closed"}'), id="close"),
            pytest.param(_update_state('{value: "canceled"}'), id="cancel"),
            pytest.param(_update_state('{value: "open"}'), id="open"),
            pytest.param(
                'mutation { CoreProposedChangeUpdate(data: {id: "x", description: {value: "merged"}}) { ok } }',
                id="other-field",
            ),
            pytest.param('mutation { CoreProposedChangeRunCheck(data: {id: "x"}) { ok } }', id="run-the-checks"),
            pytest.param('mutation { DcimDeviceUpdate(data: {id: "x", state: {value: "merged"}}) { ok } }', id="kind"),
        ],
    )
    def test_accepts_the_other_changes_of_a_proposed_change(self, query: str) -> None:
        check_graphql_document(query, allow="mutation")

    @pytest.mark.parametrize(
        "name",
        [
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
        ],
    )
    def test_refuses_each_branch_and_schema_mutation(self, name: str) -> None:
        with pytest.raises(ToolError, match=f"Mutation '{name}' is not allowed"):
            check_graphql_document(f"mutation {{ {name} {{ ok }} }}", allow="mutation")

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param('mutation { CoreProposedChangeMerge(data: {id: "x"}) { ok } }', id="merge"),
            pytest.param("mutation ($id: String!) { CoreProposedChangeMerge(data: {id: $id}) { ok } }", id="variable"),
            pytest.param('mutation { BranchMerge(data: {name: "b"}) { ok } }', id="branch"),
            pytest.param(_update_state('{value: "merged"}'), id="state"),
            pytest.param('mutation { BuiltinTagCreate(data: {name: {value: "blue"}}) { ok } }', id="other"),
            pytest.param('# close\nmutation { BranchMerge(data: {name: "b"}) { ok } }', id="after-a-comment"),
            pytest.param("query Q { a } mutation M { BranchMerge { ok } }", id="after-a-query"),
            pytest.param("mutation { " + "... { " * 199 + "BranchMerge { ok }" + " }" * 200, id="199-levels"),
            pytest.param(
                "mutation ($text: String!) { CoreGraphQLQueryUpdate(data: {query: {value: $text}}) { ok } }",
                id="copy-of-a-text",
            ),
        ],
    )
    @pytest.mark.parametrize("block", [False, True], ids=["string", "block-string"])
    def test_refuses_to_store_a_mutation(self, text: str, block: bool) -> None:
        """Infrahub runs a stored query for a generator, and for a request to its API."""
        document = _store_query(text)
        if block:
            document = document.replace(json.dumps(text), f'"""{text}"""')

        with pytest.raises(ToolError, match="do not save the text of a GraphQL mutation"):
            check_graphql_document(document, allow="mutation")

    @pytest.mark.parametrize(
        ("data", "refused"),
        [
            pytest.param('{node_id: "x", target_kind: "CoreGraphQLQuery"}', True, id="stored-query"),
            pytest.param('{node_id: "x", target_kind: "CoreGraphQL\\u0051uery"}', True, id="escaped"),
            pytest.param('{node_id: "x", target_kind: $kind}', True, id="variable"),
            pytest.param("$data", True, id="variable-data"),
            pytest.param('{node_id: "x", target_kind: "DcimDevice"}', False, id="other-kind"),
        ],
    )
    def test_refuses_to_convert_a_node_to_a_stored_query(self, data: str, refused: bool) -> None:
        """Infrahub fills the attributes of the new node from the old one, so the document does not contain the text."""
        document = f"mutation {{ ConvertObjectType(data: {data}) {{ ok }} }}"

        with (
            pytest.raises(ToolError, match="does not convert a node to a CoreGraphQLQuery")
            if refused
            else nullcontext()
        ):
            check_graphql_document(document, allow="mutation")

    def test_refuses_to_store_a_mutation_from_the_default_of_a_variable(self) -> None:
        text = json.dumps('mutation { CoreProposedChangeMerge(data: {id: "x"}) { ok } }')
        document = (
            f"mutation ($q: String = {text}) {{ CoreGraphQLQueryCreate(data: {{query: {{value: $q}}}}) {{ ok }} }}"
        )

        with pytest.raises(ToolError, match="do not save the text of a GraphQL mutation"):
            check_graphql_document(document, allow="mutation")

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("query { CoreProposedChange { count } }", id="query"),
            pytest.param("query mutation { CoreProposedChange { count } }", id="name-of-a-query"),
            pytest.param("This mutation replaces BranchMerge", id="sentence"),
        ],
    )
    def test_accepts_the_other_texts(self, text: str) -> None:
        check_graphql_document(_store_query(text), allow="mutation")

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
