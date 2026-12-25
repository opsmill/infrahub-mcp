"""Integration: node_upsert sets relationships, and leaves the other peers of a node in place."""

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


async def _create_tag(client: Client) -> tuple[str, str]:
    """Create a tag on the session branch, and return its ID and its reference by human-friendly ID."""
    name = f"tag-{uuid4().hex[:8]}"
    result = await client.call_tool("node_upsert", {"kind": "BuiltinTag", "data": {"name": name}})
    return result.data["id"], f"BuiltinTag__{name}"


async def _peers(client: InfrahubClient, widget: dict[str, Any]) -> tuple[str | None, set[str]]:
    """Return the peer of ``main_tag`` and the peers of ``tags``, as Infrahub stores them."""
    node: Any = await client.get(
        kind=WIDGET_KIND, id=widget["id"], branch=widget["branch"], include=["tags"], populate_store=False
    )
    return node.main_tag.id, set(node.tags.peer_ids)


async def test_update_adds_to_many_peers_and_replaces_one_peer(
    session_client: Client, infrahub_client: InfrahubClient
) -> None:
    blue, blue_ref = await _create_tag(session_client)
    red, red_ref = await _create_tag(session_client)
    green, _ = await _create_tag(session_client)

    data: dict[str, Any] = {"name": f"widget-{uuid4().hex[:8]}", "main_tag": blue_ref, "tags": [blue, red_ref]}
    widget = (await session_client.call_tool("node_upsert", {"kind": WIDGET_KIND, "data": data})).data
    assert await _peers(infrahub_client, widget) == (blue, {blue, red})

    update = {"kind": WIDGET_KIND, "hfid": [data["name"]], "data": {"main_tag": red, "tags": green, "color": "blue"}}
    await session_client.call_tool("node_upsert", update)
    await session_client.call_tool("node_upsert", update)
    assert await _peers(infrahub_client, widget) == (red, {blue, red, green})


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param("BuiltinTag__missing", id="human-friendly-id"),
        pytest.param("18f477da-77aa-4e2f-b3c4-9d8e7f6a5b41", id="id"),
        pytest.param("CoreStandardGroup__missing", id="other-kind"),
    ],
)
async def test_unknown_peer_leaves_the_node_unchanged(
    session_client: Client, infrahub_client: InfrahubClient, missing: str
) -> None:
    blue, _ = await _create_tag(session_client)
    data = {"name": f"widget-{uuid4().hex[:8]}", "color": "red", "tags": [blue]}
    widget = (await session_client.call_tool("node_upsert", {"kind": WIDGET_KIND, "data": data})).data

    with pytest.raises(ToolError, match=rf"(?s)'tags'.*{missing}.*Nothing was saved"):
        await session_client.call_tool(
            "node_upsert", {"kind": WIDGET_KIND, "id": widget["id"], "data": {"color": "blue", "tags": [blue, missing]}}
        )

    node: Any = await infrahub_client.get(kind=WIDGET_KIND, id=widget["id"], branch=widget["branch"])
    assert node.color.value == "red"
