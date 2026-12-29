"""Integration: find a generator and its targets, run it on the session branch, and read its result.

The generator comes from a Git repository that the test gives to Infrahub, so an Infrahub worker
really clones the repository and runs the code.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from fastmcp.exceptions import ToolError
from infrahub_sdk import Config, InfrahubClient
from infrahub_sdk.testing.repository import GitRepo

from tests.integration._util import Subscription, require_infrahub, run_as_task
from tests.integration.conftest import ADMIN_TOKEN
from tests.integration.fixtures.seed import WIDGET_KIND

if TYPE_CHECKING:
    from fastmcp import Client

pytestmark = [pytest.mark.integration]

_GENERATOR = "tag-from-widget"
_GROUP = "CoreStandardGroup__widgets"
_REPOSITORY = Path(__file__).parent / "fixtures" / "generator_repository"
# Before this version, the message of a failed generator does not name the nodes.
_NODE_NAMES_VERSION = (1, 12)


@pytest.fixture(scope="module")
def alpha_id(seeded_infrahub: dict[str, Any], remote_repositories: Path) -> str:
    """Import the generator with one target on the default branch, and return the ID of this target."""
    alpha = str(seeded_infrahub["widget_ids"]["alpha"])

    async def import_generator() -> None:
        client = InfrahubClient(address=seeded_infrahub["address"], config=Config(api_token=ADMIN_TOKEN))
        group = await client.create(kind="CoreStandardGroup", name="widgets", members=[alpha])
        await group.save()
        repository = GitRepo(
            name="generators", src_directory=_REPOSITORY, dst_directory=remote_repositories, shared=True
        )
        await repository.add_to_infrahub(client)
        assert await repository.wait_for_sync_to_complete(client, interval=2, retries=60)

    with pytest.MonkeyPatch.context() as monkeypatch:
        # Without it, the commit is signed when the Git configuration of the developer asks for signed commits.
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        asyncio.run(import_generator())
    return alpha


async def _run_generator(client: Client, **arguments: Any) -> dict[str, Any]:
    started = (await client.call_tool("run_generator", {"generator": _GENERATOR, **arguments})).data
    task = await run_as_task(client, "wait_for_task", {"task_id": started["task_id"]})
    assert task["finished"] is True
    assert task["branch"] == started["branch"]
    return task


async def test_generator_runs_for_a_target_that_was_added_in_the_session(
    session_client: Client, infrahub_client: InfrahubClient, alpha_id: str
) -> None:
    listed = (await session_client.call_tool("get_generators", {})).data
    (generator,) = listed["generators"]
    assert listed["branch"] == "main"
    assert generator["name"] == _GENERATOR
    assert generator["description"] is None
    assert generator["query"] == "widget_by_name"
    assert generator["parameters"] == {"name": "name__value"}
    assert (generator["target_group"], generator["target_count"]) == ("widgets", 1)

    name = f"widget-{uuid4().hex[:8]}"
    data = {"name": name, "color": "green", "member_of_groups": [_GROUP]}
    widget = (await session_client.call_tool("node_upsert", {"kind": WIDGET_KIND, "data": data})).data

    found = (await session_client.call_tool("get_generators", {"generator": _GENERATOR})).data
    assert found["branch"] == widget["branch"]
    assert found["total_count"] == 2
    assert {target["id"]: (target["label"], target["kind"]) for target in found["targets"]} == {
        alpha_id: ("alpha", WIDGET_KIND),
        widget["id"]: (name, WIDGET_KIND),
    }

    task = await _run_generator(session_client, target_node_ids=[widget["id"]])
    assert task["state"] == "COMPLETED", task

    diff = await run_as_task(session_client, "get_branch_diff", {})
    tags = [(node["label"], node["action"]) for node in diff["nodes"] if node["kind"] == "BuiltinTag"]
    assert tags == [(f"generated-{name}", "added")]
    assert await infrahub_client.filters(kind="BuiltinTag", name__value=f"generated-{name}") == []


async def test_failed_generator_returns_the_reason_for_each_node(
    session_client: Client, infrahub_client: InfrahubClient, alpha_id: str
) -> None:
    await require_infrahub(infrahub_client, _NODE_NAMES_VERSION)
    name = f"widget-{uuid4().hex[:8]}"
    widget = await session_client.call_tool(
        "node_upsert", {"kind": WIDGET_KIND, "data": {"name": name, "member_of_groups": _GROUP}}
    )

    task = await _run_generator(session_client)

    assert task["state"] == "FAILED"
    assert f"{name} has no color" in task["message"]
    created = await infrahub_client.filters(kind="BuiltinTag", name__value="generated-alpha", branch=task["branch"])
    assert len(created) == 1, f"the generator did not run for {alpha_id}"
    assert widget.data["branch"] == task["branch"]


@pytest.mark.parametrize(("color", "result"), [("green", "passed"), (None, "failed")], ids=["passed", "failed"])
@pytest.mark.usefixtures("alpha_id")
async def test_agent_is_told_the_result_of_a_validator(
    session_client: Client, infrahub_client: InfrahubClient, color: str | None, result: str
) -> None:
    """The checks of a proposed change run the generator, which fails for a widget without a color."""
    await require_infrahub(infrahub_client, _NODE_NAMES_VERSION)
    definition = await infrahub_client.get(kind="CoreGeneratorDefinition", name__value=_GENERATOR)
    await session_client.call_tool(
        "node_upsert",
        {"kind": "CoreGeneratorDefinition", "id": definition.id, "data": {"execute_in_proposed_change": True}},
    )
    name = f"widget-{uuid4().hex[:8]}"
    widget = {"name": name, "color": color, "member_of_groups": _GROUP}
    await session_client.call_tool("node_upsert", {"kind": WIDGET_KIND, "data": widget})
    proposed_change = (await session_client.call_tool("propose_changes", {"title": name})).data["id"]
    subscription = await Subscription.start(
        session_client, f"infrahub.validator.{result}", proposed_change_id=proposed_change
    )

    kind = "CoreGeneratorValidator"
    events = await subscription.wait_for(validator_kind=kind)
    assert {event["proposed_change_id"] for event in events} == {proposed_change}
    # The other validators send events too: the one of the repository also passes.
    assert [event["validator_kind"] for event in events].count(kind) == 1
    checks = await run_as_task(
        session_client, "wait_for_proposed_change_checks", {"proposed_change_id": proposed_change}
    )
    assert checks["result"] == result, checks


async def test_generator_does_not_run_for_a_node_outside_its_group(
    session_client: Client, seeded_infrahub: dict[str, Any], alpha_id: str
) -> None:
    beta_id = seeded_infrahub["widget_ids"]["beta"]

    with pytest.raises(ToolError, match=rf"(?s)not targets.*: {beta_id}\. The generator did not run"):
        await session_client.call_tool(
            "run_generator", {"generator": _GENERATOR, "target_node_ids": [alpha_id, beta_id]}
        )


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_generators", {}),
        ("get_nodes", {"kind": WIDGET_KIND}),
        ("query_graphql", {"query": "{ CoreGroup { count } }"}),
        ("get_branch_diff", {}),
    ],
    ids=["get_generators", "get_nodes", "query_graphql", "get_branch_diff"],
)
async def test_unknown_branch_is_an_error_that_the_agent_can_correct(
    session_client: Client, tool: str, arguments: dict[str, Any]
) -> None:
    with pytest.raises(ToolError, match=r"(?s)does-not-exist.*infrahub://branches"):
        await session_client.call_tool(tool, {**arguments, "branch": "does-not-exist"})
