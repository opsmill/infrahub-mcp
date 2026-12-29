"""Integration: an agent that subscribes to a change in Infrahub is told about it, and only about it.

The unit tests answer as the code of Infrahub reads. Only these tests can show that a real Infrahub
stores each event, selects and orders the events as the server expects, and that a new version did
not change the fields. The server returns an event about 15 seconds after the change.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest

from tests.integration._util import Subscription, require_infrahub
from tests.integration.fixtures.seed import WIDGET_KIND

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastmcp import Client
    from infrahub_sdk import InfrahubClient

pytestmark = [pytest.mark.integration]

# The query of the events has an order since this version.
_EVENTS_VERSION = (1, 6)
_TAG_KIND = "BuiltinTag"
_BURST = 120


def _new_name() -> str:
    return f"events-{uuid4().hex}"


@pytest.fixture(autouse=True)
async def _infrahub_with_events(infrahub_client: InfrahubClient) -> None:
    await require_infrahub(infrahub_client, _EVENTS_VERSION)


@pytest.fixture
async def account_id(infrahub_client: InfrahubClient) -> str:
    """Return the ID of the account that makes the changes in these tests."""
    return (await infrahub_client.get_user())["AccountProfile"]["id"]


@pytest.fixture
async def merged_tag(infrahub_client: InfrahubClient) -> AsyncIterator[str]:
    """Return the name of a tag that a test merges into the default branch, and delete this tag there."""
    name = _new_name()
    yield name
    for tag in await infrahub_client.filters(kind=_TAG_KIND, name__value=name):
        await tag.delete()


async def _create(client: InfrahubClient, kind: str, branch: str | None = None, **data: Any) -> Any:
    node = await client.create(kind=kind, branch=branch, data={"name": _new_name(), **data})
    await node.save()
    return node


async def test_each_change_of_a_node_is_reported_without_a_value(
    mcp_client: Client, infrahub_client: InfrahubClient, test_branch: str, account_id: str
) -> None:
    created, updated, deleted, created_on_main = [
        await Subscription.start(mcp_client, f"infrahub.node.{change}", kind=WIDGET_KIND, branch=branch)
        for change, branch in (
            ("created", test_branch),
            ("updated", test_branch),
            ("deleted", test_branch),
            ("created", "main"),
        )
    ]
    old_color, new_color = _new_name(), _new_name()
    tag = await _create(infrahub_client, _TAG_KIND, test_branch)
    widget = await _create(infrahub_client, WIDGET_KIND, test_branch, color=old_color)
    widget.color.value = new_color
    widget.main_tag = tag
    await widget.save()
    await widget.delete()

    node = {"node_id": widget.id, "kind": WIDGET_KIND, "branch": test_branch, "account_id": account_id}
    assert await deleted.wait_for(node_id=widget.id) == [node]
    assert await created.wait_for(node_id=widget.id) == [node]
    assert await updated.wait_for(node_id=widget.id) == [
        {**node, "attributes": ["color"], "relationships": ["main_tag"]}
    ]
    await created_on_main.poll()
    assert created_on_main.events == []
    payloads = "".join(event.model_dump_json() for event in (*created.events, *updated.events, *deleted.events))
    assert not [value for value in (widget.name.value, old_color, new_color, tag.name.value) if value in payloads]


async def test_generic_selects_the_kinds_that_inherit_from_it(
    mcp_client: Client, infrahub_client: InfrahubClient, test_branch: str
) -> None:
    subscription = await Subscription.start(mcp_client, "infrahub.node.created", kind="CoreGroup", branch=test_branch)
    await _create(infrahub_client, _TAG_KIND, test_branch)
    group = await _create(infrahub_client, "CoreStandardGroup", test_branch)

    events = await subscription.wait_for(node_id=group.id)
    assert [(event["node_id"], event["kind"]) for event in events] == [(group.id, "CoreStandardGroup")]


async def test_node_id_selects_the_events_of_one_node(
    mcp_client: Client, infrahub_client: InfrahubClient, test_branch: str
) -> None:
    other, watched = [await _create(infrahub_client, WIDGET_KIND, test_branch, color="red") for _ in range(2)]
    subscription = await Subscription.start(
        mcp_client, "infrahub.node.updated", kind=WIDGET_KIND, branch=test_branch, node_id=watched.id
    )
    for widget in (other, watched):
        widget.color.value = "blue"
        await widget.save()

    events = await subscription.wait_for(node_id=watched.id)
    assert [event["node_id"] for event in events] == [watched.id]


async def test_related_node_id_selects_the_changes_of_a_relationship_with_this_peer(
    mcp_client: Client, infrahub_client: InfrahubClient, test_branch: str
) -> None:
    tag, other_tag = [await _create(infrahub_client, _TAG_KIND, test_branch) for _ in range(2)]
    created, updated = [
        await Subscription.start(
            mcp_client, f"infrahub.node.{change}", kind=WIDGET_KIND, branch=test_branch, related_node_id=tag.id
        )
        for change in ("created", "updated")
    ]
    await _create(infrahub_client, WIDGET_KIND, test_branch, main_tag=other_tag.id)
    widget = await _create(infrahub_client, WIDGET_KIND, test_branch, main_tag=tag.id)
    # The tag is still a peer of the widget, but this change does not name it.
    widget.color.value = "blue"
    await widget.save()
    widget.main_tag = other_tag
    await widget.save()

    assert [event["node_id"] for event in await created.wait_for(node_id=widget.id)] == [widget.id]
    changes = [(event["attributes"], event["relationships"]) for event in await updated.wait_for(node_id=widget.id)]
    assert changes == [([], ["main_tag"])]


async def test_rebase_and_merge_report_the_changes_of_the_branch_again(
    mcp_client: Client, infrahub_client: InfrahubClient, account_id: str, merged_tag: str
) -> None:
    branch = _new_name()
    created, rebased, merged = [
        await Subscription.start(mcp_client, f"infrahub.branch.{change}", branch=branch)
        for change in ("created", "rebased", "merged")
    ]
    on_main = await Subscription.start(mcp_client, "infrahub.node.created", kind=_TAG_KIND)
    await infrahub_client.branch.create(branch_name=branch, sync_with_git=False)
    try:
        on_branch = await Subscription.start(mcp_client, "infrahub.node.created", kind=_TAG_KIND, branch=branch)
        tag = await _create(infrahub_client, _TAG_KIND, branch, name=merged_tag)
        await infrahub_client.branch.rebase(branch_name=branch)
        await infrahub_client.branch.merge(branch_name=branch)

        for subscription in (merged, rebased, created):
            assert await subscription.wait_for(branch=branch) == [{"branch": branch, "account_id": account_id}]
        assert await on_main.wait_for(node_id=tag.id) == [
            {"node_id": tag.id, "kind": _TAG_KIND, "branch": "main", "account_id": account_id}
        ]
        # The rebase happened before the merge, so its events can be read by now. It repeats this change on the branch.
        await on_branch.poll()
        assert [(event.data["node_id"], event.data["branch"]) for event in on_branch.events] == [(tag.id, branch)] * 2
    finally:
        await infrahub_client.branch.delete(branch_name=branch)


async def test_agent_is_told_when_a_person_merges_its_proposed_change(
    session_client: Client, infrahub_client: InfrahubClient, account_id: str, merged_tag: str
) -> None:
    data = {"name": merged_tag}
    tag = (await session_client.call_tool("node_upsert", {"kind": _TAG_KIND, "data": data})).data
    proposed_change = (await session_client.call_tool("propose_changes", {"title": merged_tag})).data
    subscription = await Subscription.start(
        session_client, "infrahub.proposed_change.merged", proposed_change_id=proposed_change["id"]
    )

    # No tool of the server merges a proposed change, so this is the request of the person who reviews it.
    await infrahub_client.execute_graphql(
        query="mutation ($id: String!) { CoreProposedChangeMerge(data: {id: $id}) { ok } }",
        variables={"id": proposed_change["id"]},
    )

    assert await subscription.wait_for(proposed_change_id=proposed_change["id"]) == [
        {"proposed_change_id": proposed_change["id"], "account_id": account_id, "account_name": "admin"}
    ]
    query = f'query {{ {_TAG_KIND}(ids: ["{tag["id"]}"]) {{ edges {{ node {{ name {{ value }} }} }} }} }}'
    merged = (await session_client.call_tool("query_graphql", {"query": query, "branch": "main"})).data
    assert merged == {_TAG_KIND: {"edges": [{"node": {"name": {"value": merged_tag}}}]}}


async def test_agent_is_told_when_a_person_closes_its_proposed_change(
    session_client: Client, infrahub_client: InfrahubClient, account_id: str
) -> None:
    kind = "CoreProposedChange"
    title = _new_name()
    await session_client.call_tool("node_upsert", {"kind": _TAG_KIND, "data": {"name": title}})
    proposed_change = (await session_client.call_tool("propose_changes", {"title": title})).data
    # No event type is only about a closed proposed change, so the agent subscribes to the changes of this node.
    subscription = await Subscription.start(
        session_client, "infrahub.node.updated", kind=kind, node_id=proposed_change["id"]
    )

    await infrahub_client.execute_graphql(
        query='mutation ($id: String!) { CoreProposedChangeUpdate(data: {id: $id, state: {value: "closed"}}) { ok } }',
        variables={"id": proposed_change["id"]},
    )

    node = {"node_id": proposed_change["id"], "kind": kind, "branch": "main", "account_id": account_id}
    change = {**node, "attributes": ["state"], "relationships": []}
    assert change in await subscription.wait_for(attributes=["state"])


async def test_burst_of_changes_is_reported_completely_once_and_in_order(
    mcp_client: Client, infrahub_client: InfrahubClient, test_branch: str
) -> None:
    during = await Subscription.start(mcp_client, "infrahub.node.created", kind=_TAG_KIND, branch=test_branch)
    after, in_small_polls = during.copy(), during.copy()

    async def create_tags() -> list[str]:
        tags = await asyncio.gather(*(_create(infrahub_client, _TAG_KIND, test_branch) for _ in range(_BURST)))
        last = await _create(infrahub_client, _TAG_KIND, test_branch)
        return [*(tag.id for tag in tags), last.id]

    # The subscription polls while Infrahub still receives changes and stores their events.
    creation = asyncio.create_task(create_tags())
    while not creation.done():
        await during.poll()
        await asyncio.sleep(0.5)
    node_ids = await creation
    await during.wait_for(node_id=node_ids[-1])

    reported = [event.data["node_id"] for event in during.events]
    assert sorted(reported) == sorted(node_ids)
    assert reported[-1] == node_ids[-1]
    times = [event.timestamp for event in during.events]
    assert times == sorted(times)

    # One poll reads several pages, and a cursor can be exactly at the time of an event.
    assert (await after.poll()).has_more is False
    while (await in_small_polls.poll(max_events=7)).has_more:
        pass
    assert after.events == in_small_polls.events == during.events
