"""Integration: an agent can close a proposed change, and no write tool merges it. The values that it saves stay data."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from fastmcp.exceptions import ToolError

from tests.integration.fixtures.seed import WIDGET_KIND

if TYPE_CHECKING:
    from fastmcp import Client
    from infrahub_sdk import InfrahubClient

pytestmark = [pytest.mark.integration]

_KIND = "CoreProposedChange"


async def test_objects_and_lists_are_saved(session_client: Client, infrahub_client: InfrahubClient) -> None:
    name = f"group-{uuid4().hex[:8]}"
    parameters = {"device": "leaf-1", "vlans": [10, 20], "nested": {"text": 'say "hi" } $x', "none": None}}
    query = {"name": name, "query": f"query {{ {WIDGET_KIND} {{ count }} }}"}
    stored = (await session_client.call_tool("node_upsert", {"kind": "CoreGraphQLQuery", "data": query})).data
    create = (
        f'mutation {{ CoreGraphQLQueryGroupCreate(data: {{name: {{value: "{name}"}}, query: {{id: "{stored["id"]}"}}}}) '
        "{ object { id } } }"
    )
    created = (await session_client.call_tool("mutate_graphql", {"query": create})).data
    group = created["CoreGraphQLQueryGroupCreate"]["object"]["id"]

    await session_client.call_tool(
        "node_upsert", {"kind": "CoreGraphQLQueryGroup", "id": group, "data": {"parameters": parameters}}
    )

    node: Any = await infrahub_client.get(kind="CoreGraphQLQueryGroup", id=group, branch=stored["branch"])
    assert node.parameters.value == parameters


async def test_agent_closes_a_proposed_change_but_does_not_merge_it(
    session_client: Client, infrahub_client: InfrahubClient
) -> None:
    name = f"widget-{uuid4().hex[:8]}"
    await session_client.call_tool("node_upsert", {"kind": WIDGET_KIND, "data": {"name": name}})
    proposed_change = (await session_client.call_tool("propose_changes", {"title": name})).data["id"]

    async def state() -> str:
        node: Any = await infrahub_client.get(kind=_KIND, id=proposed_change, populate_store=False)
        return node.state.value

    merges: list[tuple[str, dict[str, Any]]] = [
        ("mutate_graphql", {"query": f'mutation {{ {_KIND}Merge(data: {{id: "{proposed_change}"}}) {{ ok }} }}'}),
        *(
            (
                "mutate_graphql",
                {
                    "query": f'mutation {{ {_KIND}{action}(data: {{id: "{proposed_change}", state: {{value: "merged"}}}}) '
                    "{ ok } }"
                },
            )
            for action in ("Update", "Upsert")
        ),
        *(
            ("node_upsert", {"kind": kind, "id": proposed_change, "data": {"state": "merged"}})
            for kind in (_KIND, "CoreNode")
        ),
    ]
    merge = merges[0][1]["query"]
    for depth in (0, 201):
        nested = f"mutation {'{ ... ' * depth}{merge.removeprefix('mutation ')}{' }' * depth}"
        with pytest.raises(ToolError, match="do not save the text of a GraphQL mutation"):
            await session_client.call_tool(
                "node_upsert", {"kind": "CoreGraphQLQuery", "data": {"name": name, "query": nested}}
            )
    for tool, arguments in merges:
        with pytest.raises(ToolError, match="a person reviews it and merges it in Infrahub"):
            await session_client.call_tool(tool, arguments)
    assert await state() == "open"

    await session_client.call_tool("node_upsert", {"kind": _KIND, "id": proposed_change, "data": {"state": "closed"}})
    assert await state() == "closed"
    assert await infrahub_client.filters(kind=WIDGET_KIND, name__value=name, branch="main") == []
