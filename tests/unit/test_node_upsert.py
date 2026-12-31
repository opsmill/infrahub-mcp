"""Check which mutations node_upsert sends for the attributes and relationships that an agent passes.

The tests use the real SDK client, with a requester that stands in for Infrahub, because the SDK
decides which fields a mutation contains.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastmcp.exceptions import ToolError
from graphql import FieldNode, OperationDefinitionNode, OperationType, parse, value_from_ast_untyped
from infrahub_sdk import Config, InfrahubClient
from infrahub_sdk.exceptions import JsonDecodeError, ServerNotReachableError, ServerNotResponsiveError

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.session_branch import get_session_branch
from infrahub_mcp.tools.write import mcp as write_mcp
from infrahub_mcp.tools.write import node_upsert
from tests.unit.conftest import make_app_context, make_request_context

if TYPE_CHECKING:
    from collections.abc import Callable

    from infrahub_sdk.types import HTTPMethod

_NODE_ID = "18f477d5-bcbf-5a00-35ca-c51dc732138c"
_SITE_ID = "18f477d6-464d-eaab-35ce-c51ddf0f4089"
_BLUE_ID = "18f477d7-1b1c-4d0c-9f55-5b0f7a2e8c33"
_RED_ID = "18f477d8-0a3f-4a58-b8a2-6c1c5a1d7e42"
_GROUP_ID = "18f477d9-5e21-4c7b-8d10-3f9b2c6a1e55"
_MISSING_ID = "18f477da-77aa-4e2f-b3c4-9d8e7f6a5b41"
_MISSING_HFID = "BuiltinTag__green"


def _relationship(
    name: str, peer: str, cardinality: str, *, kind: str = "Generic", read_only: bool = False
) -> dict[str, Any]:
    return {
        "kind": kind,
        "name": name,
        "peer": peer,
        "cardinality": cardinality,
        "identifier": f"device__{name}",
        "optional": True,
        "read_only": read_only,
    }


def _kind(namespace: str, name: str, relationships: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "namespace": namespace,
        "name": name,
        "human_friendly_id": ["name__value"],
        "attributes": [
            {"name": "name", "kind": "Text", "optional": False},
            {"name": "role", "kind": "Text", "optional": True},
            {"name": "serial", "kind": "Text", "optional": True, "read_only": True},
        ],
        "relationships": relationships,
        "hash": name,
    }


_SCHEMA = {
    "main": "hash",
    "nodes": [
        _kind(
            "Dcim",
            "Device",
            [
                _relationship("site", "LocationSite", "one"),
                _relationship("tags", "BuiltinTag", "many"),
                _relationship("member_of_groups", "CoreGroup", "many"),
                _relationship("history", "BuiltinTag", "many", read_only=True),
                _relationship("children", "DcimDevice", "many", kind="Hierarchy"),
            ],
        ),
        _kind("Core", "StandardGroup", []),
        _kind("Location", "Site", []),
        _kind("Builtin", "Tag", []),
    ],
    "generics": [
        {
            "namespace": namespace,
            "name": name,
            "attributes": [{"name": "name", "kind": "Text", "optional": False}],
            "relationships": [],
            "used_by": [used_by],
            "hash": name,
        }
        for namespace, name, used_by in (
            ("Dcim", "GenericDevice", "DcimDevice"),
            ("Core", "Group", "CoreStandardGroup"),
        )
    ],
    "profiles": [],
    "templates": [],
}

_NODES = {
    ("DcimDevice", "leaf-1"): _NODE_ID,
    ("LocationSite", "atl1"): _SITE_ID,
    ("BuiltinTag", "blue"): _BLUE_ID,
    ("BuiltinTag", "red"): _RED_ID,
    ("CoreStandardGroup", "leaves"): _GROUP_ID,
}
_GENERIC_OF = {"DcimDevice": "DcimGenericDevice", "CoreStandardGroup": "CoreGroup"}


def _accept(_mutation: str, _data: dict[str, Any]) -> bool:
    return False


class FakeInfrahub:
    """Answers the SDK client, and records the name and the input of each mutation.

    ``failure`` is raised in place of the answer to the requests that ``fails`` selects.
    """

    def __init__(
        self,
        refuses: Callable[[str, dict[str, Any]], bool] = _accept,
        *,
        fails: Callable[[str, dict[str, Any]], bool] = _accept,
        failure: Exception | None = None,
    ) -> None:
        self.mutations: list[tuple[str, dict[str, Any]]] = []
        self._refuses = refuses
        self._fails = fails
        self._failure = failure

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
        (operation,) = parse(payload["query"]).definitions
        assert isinstance(operation, OperationDefinitionNode)
        (field,) = operation.selection_set.selections
        assert isinstance(field, FieldNode)
        arguments = {
            argument.name.value: value_from_ast_untyped(argument.value, payload.get("variables"))
            for argument in field.arguments
        }
        name = field.name.value
        if operation.operation == OperationType.MUTATION:
            self.mutations.append((name, arguments["data"]))
        if self._failure is not None and self._fails(name, arguments.get("data", {})):
            raise self._failure
        if operation.operation == OperationType.QUERY:
            return httpx.Response(200, json={"data": {name: self._find(name, arguments)}}, request=request)
        if self._refuses(name, arguments["data"]):
            return httpx.Response(200, json={"errors": [{"message": "blue already has a device"}]}, request=request)
        stored = {"id": _NODE_ID, "name": {"value": "leaf-1"}, "role": {"value": "leaf"}}
        return httpx.Response(200, json={"data": {name: {"ok": True, "object": stored}}}, request=request)

    @staticmethod
    def _find(kind: str, arguments: dict[str, Any]) -> dict[str, Any]:
        found = [
            {
                "id": node_id,
                "display_label": name,
                "__typename": node_kind,
                "name": {"value": name},
                "role": {"value": "leaf"},
            }
            for (node_kind, name), node_id in _NODES.items()
            if kind in {node_kind, _GENERIC_OF.get(node_kind)}
            and (node_id in arguments.get("ids", []) or [name] == arguments.get("hfid"))
        ]
        return {"count": len(found), "edges": [{"node": node} for node in found]}


def _ctx(infrahub: FakeInfrahub) -> MagicMock:
    client = InfrahubClient(config=Config(address="http://infrahub.invalid", requester=infrahub))
    client.branch = MagicMock(create=AsyncMock())
    return make_request_context(make_app_context(client=client, config=ServerConfig(auth_mode="none")))


async def test_creates_a_node_with_its_peers_in_one_mutation() -> None:
    infrahub = FakeInfrahub()
    ctx = _ctx(infrahub)

    result = await node_upsert(
        ctx=ctx,
        kind="DcimDevice",
        data={"name": "leaf-1", "site": "LocationSite__atl1", "tags": [_BLUE_ID, "BuiltinTag__red"]},
    )

    assert infrahub.mutations == [
        (
            "DcimDeviceCreate",
            {"name": {"value": "leaf-1"}, "site": {"id": _SITE_ID}, "tags": [{"id": _BLUE_ID}, {"id": _RED_ID}]},
        )
    ]
    assert result["id"] == _NODE_ID
    assert result["branch"] == get_session_branch(ctx)
    assert "warning" not in result


async def test_update_adds_peers_without_sending_a_list_that_replaces_the_others() -> None:
    """Infrahub removes each peer that is missing from the list in an update mutation."""
    infrahub = FakeInfrahub()

    await node_upsert(
        ctx=_ctx(infrahub), kind="DcimDevice", id=_NODE_ID, data={"tags": ["BuiltinTag__blue", _BLUE_ID, _RED_ID]}
    )

    assert infrahub.mutations == [
        ("RelationshipAdd", {"id": _NODE_ID, "name": "tags", "nodes": [{"id": _BLUE_ID}, {"id": _RED_ID}]})
    ]


async def test_update_replaces_the_peer_of_a_relationship_of_cardinality_one() -> None:
    infrahub = FakeInfrahub()

    await node_upsert(
        ctx=_ctx(infrahub),
        kind="DcimDevice",
        hfid=["leaf-1"],
        data={"role": "spine", "site": "LocationSite__atl1", "tags": [_BLUE_ID]},
    )

    assert infrahub.mutations == [
        ("DcimDeviceUpdate", {"id": _NODE_ID, "role": {"value": "spine"}, "site": {"id": _SITE_ID}}),
        ("RelationshipAdd", {"id": _NODE_ID, "name": "tags", "nodes": [{"id": _BLUE_ID}]}),
    ]


async def test_update_adds_the_peers_of_each_relationship() -> None:
    infrahub = FakeInfrahub()

    await node_upsert(
        ctx=_ctx(infrahub),
        kind="DcimDevice",
        id=_NODE_ID,
        data={"tags": [_BLUE_ID], "member_of_groups": ["CoreStandardGroup__leaves"]},
    )

    assert infrahub.mutations == [
        ("RelationshipAdd", {"id": _NODE_ID, "name": "tags", "nodes": [{"id": _BLUE_ID}]}),
        ("RelationshipAdd", {"id": _NODE_ID, "name": "member_of_groups", "nodes": [{"id": _GROUP_ID}]}),
    ]


async def test_update_by_generic_sets_the_fields_of_the_concrete_kind() -> None:
    infrahub = FakeInfrahub()

    result = await node_upsert(
        ctx=_ctx(infrahub),
        kind="DcimGenericDevice",
        id=_NODE_ID,
        data={"role": "spine", "site": _SITE_ID},
    )

    assert infrahub.mutations == [
        ("DcimDeviceUpdate", {"id": _NODE_ID, "role": {"value": "spine"}, "site": {"id": _SITE_ID}})
    ]
    assert "warning" not in result


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
async def test_single_peer_is_accepted_for_a_relationship_of_cardinality_many(node_id: str | None) -> None:
    infrahub = FakeInfrahub()

    await node_upsert(ctx=_ctx(infrahub), kind="DcimDevice", id=node_id, data={"tags": _BLUE_ID})

    ((_, sent),) = infrahub.mutations
    assert sent["nodes" if node_id else "tags"] == [{"id": _BLUE_ID}]


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
@pytest.mark.parametrize(
    ("invalid", "reason"),
    [
        pytest.param({"site": None}, "(?s)'site'.*does not remove peers.*mutate_graphql", id="no-peer"),
        pytest.param({"tags": None}, "(?s)'tags'.*does not remove peers.*mutate_graphql", id="null-list"),
        pytest.param({"tags": []}, "(?s)'tags'.*does not remove peers.*mutate_graphql", id="empty-list"),
        pytest.param({"site": [_SITE_ID]}, "'site' takes one peer", id="list-for-one"),
        pytest.param({"tags": [{"id": _BLUE_ID}]}, "'tags' takes a list of peers", id="map"),
        pytest.param({"site": "atl1"}, "(?s)'site' to LocationSite.*'atl1' is neither", id="name"),
        pytest.param({"tags": [_BLUE_ID, _MISSING_HFID]}, f"'tags'.*{_MISSING_HFID}", id="missing-peer"),
        pytest.param({"tags": ["UnknownKind__blue"]}, "'tags'.*UnknownKind__blue", id="unknown-kind"),
        pytest.param({"tags": [_BLUE_ID, _MISSING_ID]}, f"'tags'.*matches {_MISSING_ID} on", id="missing-id"),
        pytest.param({"site": _MISSING_ID}, f"'site'.*matches {_MISSING_ID} on", id="missing-id-of-one"),
        pytest.param({"site": "BuiltinTag__blue"}, "'site'.*No LocationSite node.*BuiltinTag__blue", id="other-kind"),
        pytest.param({"history": [_BLUE_ID]}, "'history' is read-only", id="read-only"),
        pytest.param({"children": [_NODE_ID]}, "'children'.*Set `parent` on each child", id="children"),
        pytest.param({"name": None}, "'name' is mandatory", id="null-for-a-mandatory-attribute"),
    ],
)
async def test_wrong_value_is_refused_before_anything_is_saved(
    node_id: str | None, invalid: dict[str, Any], reason: str
) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=reason) as raised:
        await node_upsert(
            ctx=_ctx(infrahub), kind="DcimDevice", id=node_id, data={"name": "leaf-1", "role": "leaf"} | invalid
        )

    assert "Nothing was saved" in str(raised.value)
    assert infrahub.mutations == []


@pytest.mark.parametrize(
    ("refused", "saved"),
    [("tags", "role, site"), ("member_of_groups", "role, site, tags")],
    ids=["first-list", "second-list"],
)
async def test_error_names_the_fields_that_infrahub_saved_before_it_refused_a_peer(refused: str, saved: str) -> None:
    infrahub = FakeInfrahub(refuses=lambda _mutation, data: data.get("name") == refused)

    with pytest.raises(ToolError, match=rf"(?s)blue already has a device.*Already saved on the node: {saved}\."):
        await node_upsert(
            ctx=_ctx(infrahub),
            kind="DcimDevice",
            id=_NODE_ID,
            data={"tags": [_BLUE_ID], "role": "spine", "member_of_groups": [_GROUP_ID], "site": _SITE_ID},
        )


async def test_error_of_the_first_mutation_does_not_name_saved_fields() -> None:
    infrahub = FakeInfrahub(refuses=lambda mutation, _data: mutation == "DcimDeviceCreate")

    with pytest.raises(ToolError, match="blue already has a device") as raised:
        await node_upsert(ctx=_ctx(infrahub), kind="DcimDevice", data={"name": "leaf-1", "tags": [_BLUE_ID]})

    assert "Already saved" not in str(raised.value)


def _unreachable(cause: Exception) -> ServerNotReachableError:
    """Return the error that the SDK raises for ``cause``."""
    error = ServerNotReachableError(address="http://infrahub.invalid")
    error.__cause__ = cause
    return error


_CONNECTION_LOST = _unreachable(httpx.RemoteProtocolError("Server disconnected without sending a response."))
_NOT_CONNECTED = _unreachable(httpx.ConnectError("Connection refused"))


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_CONNECTION_LOST, id="connection-lost"),
        pytest.param(ServerNotResponsiveError(url="http://infrahub.invalid", timeout=60), id="timeout"),
        pytest.param(JsonDecodeError(content="<html>502 Bad Gateway</html>"), id="answer-of-a-proxy"),
        pytest.param(KeyError("data"), id="json-answer-of-a-proxy"),
    ],
)
async def test_lost_answer_to_a_create_leads_to_the_node_that_may_exist(failure: Exception) -> None:
    """A second call would create a second node."""
    infrahub = FakeInfrahub(fails=lambda name, _data: name == "DcimDeviceCreate", failure=failure)
    ctx = _ctx(infrahub)

    with pytest.raises(ToolError) as raised:
        await node_upsert(ctx=ctx, kind="DcimDevice", data={"name": "leaf-1", "tags": [_BLUE_ID]})

    branch = get_session_branch(ctx)
    assert str(raised.value) == (
        f"Infrahub did not confirm that it created the DcimDevice node ({type(failure).__name__}), "
        f"so the node may exist on branch '{branch}'.\n\n"
        "Remediation: Do not call node_upsert again yet, because it can create a second node. "
        f"Look for the node with get_nodes(kind='DcimDevice', branch='{branch}') and a filter on one of its values. "
        "If you find it, the creation is complete. "
        "If not, look again after one minute, and create the node only if there is still none."
    )
    assert len(infrahub.mutations) == 1


@pytest.mark.parametrize(
    ("unanswered", "known"),
    [
        pytest.param("role", "May or may not be saved: role, site.", id="first-mutation"),
        pytest.param(
            "tags", "Already saved on the node: role, site. May or may not be saved: tags.", id="second-mutation"
        ),
        pytest.param(
            "member_of_groups",
            "Already saved on the node: role, site, tags. May or may not be saved: member_of_groups.",
            id="last-mutation",
        ),
    ],
)
async def test_lost_answer_to_an_update_tells_what_is_saved(unanswered: str, known: str) -> None:
    infrahub = FakeInfrahub(
        fails=lambda _name, data: unanswered in data or data.get("name") == unanswered, failure=_CONNECTION_LOST
    )
    ctx = _ctx(infrahub)

    with pytest.raises(ToolError) as raised:
        await node_upsert(
            ctx=ctx,
            kind="DcimDevice",
            hfid=["leaf-1"],
            data={"tags": [_BLUE_ID], "role": "spine", "member_of_groups": [_GROUP_ID], "site": _SITE_ID},
        )

    assert str(raised.value) == (
        f"Infrahub did not confirm the whole update of the DcimDevice node {_NODE_ID} (ServerNotReachableError). "
        f"{known} No other field is saved.\n\n"
        f"Remediation: When Infrahub answers again, read the node on branch '{get_session_branch(ctx)}' with "
        f"query_graphql to learn which fields are saved, then call node_upsert with `id` '{_NODE_ID}' and only the "
        "fields that are not saved."
    )


async def test_mutation_that_was_not_sent_is_not_among_the_fields_that_may_be_saved() -> None:
    infrahub = FakeInfrahub(fails=lambda _name, data: data.get("name") == "tags", failure=_NOT_CONNECTED)

    with pytest.raises(ToolError) as raised:
        await node_upsert(
            ctx=_ctx(infrahub), kind="DcimDevice", id=_NODE_ID, data={"role": "spine", "tags": [_BLUE_ID]}
        )

    assert str(raised.value) == (
        f"Infrahub did not confirm the whole update of the DcimDevice node {_NODE_ID} (ServerNotReachableError). "
        "Already saved on the node: role. No other field is saved.\n\n"
        f"Remediation: When Infrahub answers again, call node_upsert with `id` '{_NODE_ID}' and only the fields that "
        "are not saved."
    )


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
@pytest.mark.parametrize(
    ("failing", "failure"),
    [
        pytest.param({"DcimDeviceCreate", "DcimDeviceUpdate"}, _NOT_CONNECTED, id="mutation-not-sent"),
        pytest.param({"BuiltinTag"}, _CONNECTION_LOST, id="lookup-of-a-peer"),
    ],
)
async def test_failure_before_a_mutation_is_sent_does_not_tell_that_something_may_be_saved(
    node_id: str | None, failing: set[str], failure: Exception
) -> None:
    """The error stays the same, so that it gets the message that it has in every tool."""
    infrahub = FakeInfrahub(fails=lambda name, _data: name in failing, failure=failure)

    with pytest.raises(ServerNotReachableError) as raised:
        await node_upsert(
            ctx=_ctx(infrahub), kind="DcimDevice", id=node_id, data={"name": "leaf-1", "tags": [_BLUE_ID]}
        )

    assert raised.value is failure


@pytest.mark.parametrize("node_id", [None, _NODE_ID], ids=["create", "update"])
async def test_fields_that_cannot_be_set_are_reported(node_id: str | None) -> None:
    infrahub = FakeInfrahub()

    result = await node_upsert(
        ctx=_ctx(infrahub),
        kind="DcimDevice",
        id=node_id,
        data={"role": "spine", "sites": _SITE_ID, "serial": "S1"},
    )

    assert result["skipped_attributes"] == ["sites", "serial"]
    assert "infrahub://schema/DcimDevice" in result["warning"]
    ((_, sent),) = infrahub.mutations
    assert not {"sites", "serial"} & set(sent)


@pytest.mark.parametrize("data", [{}, {"sites": _SITE_ID}], ids=["empty", "unknown-only"])
async def test_does_not_create_a_node_without_a_valid_field(data: dict[str, Any]) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match="no attribute or relationship of DcimDevice"):
        await node_upsert(ctx=_ctx(infrahub), kind="DcimDevice", data=data)

    assert infrahub.mutations == []


@pytest.mark.parametrize("identifier", [{"id": _NODE_ID}, {"hfid": ["leaf-1"]}], ids=["id", "hfid"])
async def test_identifier_among_the_data_does_not_create_a_second_node(identifier: dict[str, Any]) -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match=r"(?s)Nothing was saved.*pass `id` or `hfid` as a parameter"):
        await node_upsert(ctx=_ctx(infrahub), kind="DcimDevice", data={"role": "spine"} | identifier)

    assert infrahub.mutations == []


async def test_is_declared_as_a_write_that_removes_nothing() -> None:
    """Clients ask the user to confirm the call of a destructive tool."""
    (tool,) = [tool for tool in await write_mcp.list_tools() if tool.name == "node_upsert"]

    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is False


async def test_unknown_node_is_not_created() -> None:
    infrahub = FakeInfrahub()

    with pytest.raises(ToolError, match="omit both to create the node"):
        await node_upsert(ctx=_ctx(infrahub), kind="DcimDevice", hfid=["leaf-2"], data={"role": "spine"})

    assert infrahub.mutations == []
