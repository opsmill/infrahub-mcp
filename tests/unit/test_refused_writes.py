"""Check that the tools do not merge a proposed change, and that no value adds an operation to a request.

infrahub-sdk writes a text that starts with ``$``, and the keys of an object, unquoted into its requests. The tests
use the real SDK client, with a requester that stands in for Infrahub, because the SDK writes these requests.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp import Context
from fastmcp.exceptions import ToolError
from graphql import FieldNode, OperationDefinitionNode, OperationType, parse, value_from_ast_untyped
from infrahub_sdk import Config, InfrahubClient

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.tools.nodes import get_nodes, search_nodes
from infrahub_mcp.tools.traversal import find_paths
from infrahub_mcp.tools.write import node_delete, node_upsert
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from infrahub_sdk.types import HTTPMethod

_DEVICE = "DcimDevice"
_NODE_ID = "18f477d5-bcbf-5a00-35ca-c51dc732138c"
_MERGE = f'CoreProposedChangeMerge(data: {{id: "{_NODE_ID}"}}) {{ ok }}'


def _kind(namespace: str, name: str, *attributes: str) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "name": name,
        "human_friendly_id": ["name__value"],
        "attributes": [
            {"name": "name", "kind": "Text", "optional": False},
            {"name": "settings", "kind": "JSON", "optional": True},
            {"name": "vlans", "kind": "List", "optional": True},
            *({"name": attribute, "kind": "Text", "optional": True} for attribute in attributes),
        ],
        "relationships": [
            {"name": name, "peer": "CoreNode", "kind": "Generic", "cardinality": cardinality, "optional": True}
            for name, cardinality in (("value", "one"), ("tags", "many"))
        ],
    }


_SCHEMA = {
    "main": "hash-1",
    "nodes": [
        _kind("Dcim", "Device", "state"),
        _kind("Core", "ProposedChange", "state"),
        _kind("Core", "GraphQLQuery", "query"),
        _kind("Core", "NumberPool", "node"),
    ],
    "generics": [{"namespace": "Core", "name": "Node", "used_by": ["CoreProposedChange"], "attributes": []}],
    "profiles": [],
    "templates": [],
    "namespaces": [],
}


class FakeInfrahub:
    """Answers the SDK client, and records each GraphQL document, and the name and the input of each mutation."""

    def __init__(self) -> None:
        self.documents: list[str] = []
        self.mutations: list[tuple[str, dict[str, Any]]] = []

    async def __call__(
        self,
        url: str,
        method: HTTPMethod,
        headers: dict[str, Any],
        timeout: int,  # noqa: ASYNC109
        payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        request = httpx.Request("POST", url)
        if payload is None:
            return httpx.Response(200, json=_SCHEMA, request=request)
        self.documents.append(payload["query"])
        (operation,) = parse(payload["query"]).definitions
        assert isinstance(operation, OperationDefinitionNode)
        (field,) = operation.selection_set.selections
        assert isinstance(field, FieldNode)
        name = field.name.value
        node: dict[str, Any] = {"id": _NODE_ID, "display_label": "leaf-1", "name": {"value": "leaf-1"}}
        if operation.operation == OperationType.QUERY:
            node["__typename"] = "CoreProposedChange" if name == "CoreNode" else name
            return httpx.Response(200, json={"data": {name: {"count": 1, "edges": [{"node": node}]}}}, request=request)
        (data,) = (value_from_ast_untyped(argument.value, payload.get("variables")) for argument in field.arguments)
        self.mutations.append((name, data))
        return httpx.Response(200, json={"data": {name: {"ok": True, "object": node}}}, request=request)


def _ctx(infrahub: FakeInfrahub) -> MagicMock:
    client = InfrahubClient(config=Config(address="http://infrahub.invalid", requester=infrahub))
    client.branch = MagicMock(create=AsyncMock())
    ctx = MagicMock(spec=Context)
    ctx.request_context.lifespan_context = make_app_context(client=client, config=ServerConfig(auth_mode="none"))
    ctx.request_context.session._connection.session_id = "s-1"  # noqa: SLF001
    return ctx


@pytest.mark.parametrize(
    ("kind", "node_id"),
    [("CoreProposedChange", _NODE_ID), ("CoreNode", _NODE_ID), ("CoreProposedChange", None)],
    ids=["update", "update-by-generic", "create"],
)
@pytest.mark.parametrize("state", ["merged", "merging", {"value": "merged"}, ["merged"], None], ids=str)
async def test_does_not_merge_a_proposed_change(kind: str, node_id: str | None, state: object) -> None:
    """Infrahub merges the source branch when an update sets the state of its proposed change to ``merged``."""
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)a person reviews it and merges it in Infrahub.*Nothing was saved"):
        await node_upsert(ctx=_ctx(infrahub), kind=kind, id=node_id, data={"name": "new leaf", "state": state})

    assert infrahub.mutations == []


@pytest.mark.parametrize("state", ["closed", "canceled", "open"])
async def test_sets_the_other_states_of_a_proposed_change(state: str) -> None:
    infrahub = FakeInfrahub()

    await node_upsert(ctx=_ctx(infrahub), kind="CoreProposedChange", id=_NODE_ID, data={"state": state})

    assert infrahub.mutations == [("CoreProposedChangeUpdate", {"id": _NODE_ID, "state": {"value": state}})]


async def test_sets_the_state_of_another_kind_to_merged() -> None:
    infrahub = FakeInfrahub()

    await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, data={"name": "leaf-1", "state": "merged"})

    assert infrahub.mutations == [("DcimDeviceCreate", {"name": {"value": "leaf-1"}, "state": {"value": "merged"}})]


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
@pytest.mark.parametrize(
    "query",
    [
        pytest.param(f"mutation {{ {_MERGE} }}", id="merge"),
        pytest.param('mutation { DcimDeviceCreate(data: {name: {value: "leaf-2"}}) { ok } }', id="other-mutation"),
        pytest.param("mutation { " + "... { " * 199 + _MERGE + " }" * 200, id="199-levels"),
    ],
)
async def test_does_not_save_the_text_of_a_mutation(node_id: str | None, query: str) -> None:
    """Infrahub runs a stored query for a generator, and for a request to its API."""
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)'query' is refused.*text of a GraphQL mutation.*Nothing was saved"):
        await node_upsert(
            ctx=_ctx(infrahub), kind="CoreGraphQLQuery", id=node_id, data={"name": "leaf-1", "query": query}
        )

    assert infrahub.mutations == []


async def test_saves_the_text_of_a_query() -> None:
    infrahub = FakeInfrahub()
    query = "query { DcimDevice { count } } # replaces a mutation"

    await node_upsert(ctx=_ctx(infrahub), kind="CoreGraphQLQuery", data={"name": "devices", "query": query})

    assert infrahub.mutations == [("CoreGraphQLQueryCreate", {"name": {"value": "devices"}, "query": {"value": query}})]


_OTHER_MUTATION = f"}}}}) {{ ok }} {_MERGE} z: X(data: {{a: {{b"


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
@pytest.mark.parametrize(
    "data",
    [
        pytest.param({"settings": {f"a: 1{_OTHER_MUTATION}": 1}}, id="key"),
        pytest.param({"settings": {"mtu": {f"a: 1{_OTHER_MUTATION}": 1}}}, id="nested-key"),
        pytest.param({"settings": [{f"a: 1{_OTHER_MUTATION}": 1}]}, id="key-in-list"),
        pytest.param({"settings": {"mtu": f"$a{_OTHER_MUTATION}"}}, id="value"),
        pytest.param({"vlans": [f"$a]{_OTHER_MUTATION}"]}, id="value-in-list"),
        pytest.param({"vlans": [["10", f"$a]]{_OTHER_MUTATION}"]]}, id="value-in-nested-list"),
        pytest.param({"state": {f"a: 1{_OTHER_MUTATION}": 1}}, id="object-for-a-text"),
        pytest.param({"settings": {"max-mtu": 9000}}, id="key-with-hyphen"),
        pytest.param({"settings": {"": 1}}, id="empty-key"),
        pytest.param({"settings": {"mtu\n": 1}}, id="key-with-line-break"),
    ],
)
async def test_refuses_a_value_that_infrahub_would_read_as_graphql(node_id: str | None, data: dict[str, Any]) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)The value of '(settings|vlans|state)' contains.*Nothing was saved"):
        await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, id=node_id, data={"name": "leaf-1", **data})

    assert infrahub.mutations == []


@pytest.mark.parametrize("name", ["id", "hfid"])
async def test_refuses_the_id_of_a_node_in_the_data_of_a_new_node(name: str) -> None:
    """The agent wants to update a node, and a new one would be a second node."""
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)Nothing was saved.*as a parameter of node_upsert"):
        await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, data={"name": "leaf-1", name: f"$a{_OTHER_MUTATION}"})

    assert infrahub.mutations == []


@pytest.mark.parametrize("name", ["data", "node", "branch", "kind", "timeout", "unknown"])
async def test_reports_a_name_that_is_not_a_field_of_the_new_node(name: str) -> None:
    """The SDK gives a meaning to some of these names, and could write their value into the mutation."""
    infrahub = FakeInfrahub()

    result = await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, data={"name": "leaf-1", name: f"$a{_OTHER_MUTATION}"})

    assert infrahub.mutations == [("DcimDeviceCreate", {"name": {"value": "leaf-1"}})]
    assert result["skipped_attributes"] == [name]


async def test_saves_an_attribute_named_node() -> None:
    """CoreNumberPool has a mandatory attribute with this name, to which the SDK gives another meaning."""
    infrahub = FakeInfrahub()

    await node_upsert(ctx=_ctx(infrahub), kind="CoreNumberPool", data={"name": "vlans", "node": "DcimDevice"})

    assert infrahub.mutations == [
        ("CoreNumberPoolCreate", {"name": {"value": "vlans"}, "node": {"value": "DcimDevice"}})
    ]


async def test_saves_objects_and_lists() -> None:
    infrahub = FakeInfrahub()
    settings = {"mtu": 9000, "dns": ["10.0.0.1", 'say "hi" } $x'], "_nested": {"on": True, "none": None}}
    data = {"name": "$leaf } {", "settings": settings, "vlans": ["10", "a-b"]}

    await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, data=data)

    assert infrahub.mutations == [("DcimDeviceCreate", {name: {"value": value} for name, value in data.items()})]


_TEXT = f'$a]) {{ count }} }} mutation M {{ {_MERGE} }} query Q {{ DcimDevice(ids: ["x"'
_KEY = f"a: 1}}) {{ count }} }} mutation M {{ {_MERGE} }} query Q {{ DcimDevice(settings__value: {{b"


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
@pytest.mark.parametrize("name", ["value", "tags"], ids=["cardinality-one", "cardinality-many"])
@pytest.mark.parametrize(
    "peer",
    [
        pytest.param(f"$a{_OTHER_MUTATION}", id="text"),
        pytest.param(f"{_DEVICE}__$a{_OTHER_MUTATION}", id="hfid"),
        pytest.param(f"{_DEVICE}(ids: [1]) {{ count }} }} mutation M {{ {_MERGE} }} query Q {{ X__leaf-1", id="kind"),
        pytest.param([f"$a{_OTHER_MUTATION}"], id="list"),
        pytest.param([_NODE_ID, f"{_DEVICE}__{_TEXT}"], id="hfid-in-list"),
        pytest.param({"id": f"$a{_OTHER_MUTATION}"}, id="object"),
        pytest.param({f"a: 1{_OTHER_MUTATION}": 1}, id="key"),
    ],
)
async def test_refuses_a_peer_that_infrahub_would_read_as_graphql(node_id: str | None, name: str, peer: object) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)Nothing was saved") as raised:
        await node_upsert(ctx=_ctx(infrahub), kind=_DEVICE, id=node_id, data={"name": "leaf-1", name: peer})

    assert "not found" not in str(raised.value)  # the agent could create a second peer
    assert infrahub.mutations == []
    assert not any("Merge" in document for document in infrahub.documents)


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        pytest.param(node_upsert, {"id": _TEXT, "data": {"state": "up"}}, id="upsert-id"),
        pytest.param(node_upsert, {"hfid": ["leaf-1", _TEXT], "data": {"state": "up"}}, id="upsert-hfid"),
        pytest.param(node_delete, {"id": _TEXT}, id="delete-id"),
        pytest.param(node_delete, {"hfid": [_TEXT]}, id="delete-hfid"),
        pytest.param(search_nodes, {"branch": "leaf", "query": f" {_TEXT}"}, id="search"),
        pytest.param(get_nodes, {"branch": "leaf", "filters": {"state__value": _TEXT}}, id="filter"),
        pytest.param(get_nodes, {"branch": "leaf", "filters": {"state__values": ["up", _TEXT]}}, id="filter-list"),
        pytest.param(get_nodes, {"branch": "leaf", "filters": {"settings__value": {_KEY: 1}}}, id="filter-key"),
    ],
)
async def test_refuses_a_text_that_the_sdk_writes_unquoted(
    tool: Callable[..., Awaitable[Any]], arguments: dict[str, Any]
) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"not accepted here"):
        await tool(ctx=_ctx(infrahub), kind=_DEVICE, **arguments)

    assert infrahub.documents == []


async def test_refuses_a_human_friendly_id_that_the_sdk_writes_unquoted() -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"a part of a human-friendly ID cannot start with '\$'"):
        await find_paths(ctx=_ctx(infrahub), source=f"{_DEVICE}__{_TEXT}", destination=_NODE_ID)

    assert infrahub.documents == []


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        pytest.param(search_nodes, {"query": "10$"}, id="search"),
        pytest.param(get_nodes, {"filters": {"state__value": 'a"$'}}, id="filter"),
        pytest.param(get_nodes, {"filters": {"settings__value": {"mtu": [1, "x$"]}}}, id="object"),
    ],
)
async def test_accepts_the_other_texts(tool: Callable[..., Awaitable[Any]], arguments: dict[str, Any]) -> None:
    infrahub = FakeInfrahub()

    await tool(ctx=_ctx(infrahub), kind=_DEVICE, branch="leaf", **arguments)

    assert infrahub.documents
