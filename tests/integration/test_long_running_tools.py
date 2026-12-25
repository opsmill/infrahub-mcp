"""Integration: the tools that wait for Infrahub, run as MCP tasks against a real task manager.

The tools depend on what Infrahub does not document: which tasks the checks of a proposed
change consist of, how a log line looks, how a conflict is stored, when the update time of an
attribute changes. The SDK double of the unit tests cannot show that a new Infrahub version
changed one of them.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from fastmcp_tasks import call_tool_task

from tests.integration.fixtures.seed import WIDGET_KIND

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from fastmcp import Client
    from infrahub_sdk import InfrahubClient

pytestmark = [pytest.mark.integration]

# The tools read the logs of a task with ``log_limit``.
_TASK_LOGS_VERSION = (1, 3)
# Infrahub starts the same tasks for the checks since this version; older versions were not compared.
_CHECKS_VERSION = (1, 8)

# Without it, checks that never end would use the whole time of the CI job.
_MAX_WAIT_SECONDS = 300


async def _require_infrahub(client: InfrahubClient, minimum: tuple[int, int]) -> None:
    running = await client.get_version()
    major, minor = running.split(".")[:2]
    if (int(major), int(minor)) < minimum:
        pytest.skip(f"requires Infrahub {minimum[0]}.{minimum[1]} or later, this is {running}")


async def _run_as_task(client: Client, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    async with asyncio.timeout(_MAX_WAIT_SECONDS):
        handle = await call_tool_task(client, tool, arguments)
        return (await handle.result()).data


async def _upsert_widget(client: Client, node_id: str | None = None, **attributes: str) -> str:
    """Create or update a widget on the session branch, and return the name of the branch."""
    result = await client.call_tool("node_upsert", {"kind": WIDGET_KIND, "id": node_id, "data": attributes})
    return result.data["branch"]


async def _propose_changes(client: Client, title: str) -> str:
    """Propose the changes of the session branch, and return the ID of the proposed change."""
    return (await client.call_tool("propose_changes", {"title": title})).data["id"]


async def _wait_for_checks(client: Client, proposed_change_id: str, **arguments: str) -> dict[str, Any]:
    arguments["proposed_change_id"] = proposed_change_id
    return await _run_as_task(client, "wait_for_proposed_change_checks", arguments)


@pytest.fixture
async def session_client(mcp_client: Client, infrahub_client: InfrahubClient) -> AsyncIterator[Client]:
    """Return the MCP client, and delete the session branch that the test wrote to."""
    yield mcp_client
    branch = (await mcp_client.call_tool("get_session_info", {})).data["session_branch"]
    if branch is not None:
        await infrahub_client.branch.delete(branch_name=branch)


@pytest.fixture
async def main_widget(infrahub_client: InfrahubClient) -> AsyncIterator[str]:
    """Return the ID of a red widget on the default branch, which a test can change there."""
    widget = await infrahub_client.create(kind=WIDGET_KIND, name=f"widget-{uuid4().hex[:8]}", color="red")
    await widget.save()
    yield str(widget.id)
    await widget.delete()


async def test_branch_diff_includes_changes_made_after_the_first_diff(
    session_client: Client, infrahub_client: InfrahubClient, main_widget: str
) -> None:
    await _require_infrahub(infrahub_client, _TASK_LOGS_VERSION)

    branch = await _upsert_widget(session_client, name="added-widget", color="green")
    first = await _run_as_task(session_client, "get_branch_diff", {})
    assert first["branch"] == branch
    assert [(node["label"], node["action"]) for node in first["nodes"]] == [("added-widget", "added")]
    assert first["nodes"][0]["attributes"]["color"] == {"old": None, "new": "green"}

    await _upsert_widget(session_client, node_id=main_widget, color="yellow")
    second = await _run_as_task(session_client, "get_branch_diff", {})
    nodes = {node["id"]: node for node in second["nodes"]}
    assert len(nodes) == 2
    assert nodes[main_widget]["action"] == "updated"
    assert nodes[main_widget]["attributes"] == {"color": {"old": "red", "new": "yellow"}}
    assert second["summary"]["added"] == 1
    assert second["summary"]["updated"] == 1
    assert second["summary"]["up_to_date"] is True


async def test_wait_for_task_returns_the_final_state_of_a_started_task(
    session_client: Client, infrahub_client: InfrahubClient
) -> None:
    await _require_infrahub(infrahub_client, _TASK_LOGS_VERSION)

    branch = await _upsert_widget(session_client, name="added-widget", color="green")
    mutation = (
        f'mutation {{ DiffUpdate(data: {{branch: "{branch}"}}, wait_until_completion: false) {{ task {{ id }} }} }}'
    )
    started = await session_client.call_tool("mutate_graphql", {"query": mutation})

    task = await _run_as_task(session_client, "wait_for_task", {"task_id": started.data["DiffUpdate"]["task"]["id"]})
    assert task["finished"] is True
    assert task["state"] == "COMPLETED"
    assert task["workflow"] == "diff-update"
    assert task["branch"] == branch
    assert task["errors"] == []


async def test_checks_of_a_proposed_change_pass(session_client: Client, infrahub_client: InfrahubClient) -> None:
    await _require_infrahub(infrahub_client, _CHECKS_VERSION)

    await _upsert_widget(session_client, name="added-widget", color="green")
    proposed_change_id = await _propose_changes(session_client, "Add a widget")

    checks = await _wait_for_checks(session_client, proposed_change_id)
    assert checks["result"] == "passed", checks
    assert checks["failures"] == []
    assert checks["failed_tasks"] == []
    assert {"name": "Data Integrity", "state": "completed", "conclusion": "success"} in checks["validators"]


async def test_checks_started_again_return_the_result_of_the_new_run(
    session_client: Client, infrahub_client: InfrahubClient
) -> None:
    await _require_infrahub(infrahub_client, _CHECKS_VERSION)

    await _upsert_widget(session_client, name="added-widget", color="green")
    proposed_change_id = await _propose_changes(session_client, "Add a widget")
    first = await _wait_for_checks(session_client, proposed_change_id)

    mutation = (
        f'mutation {{ CoreProposedChangeRunCheck(data: {{id: "{proposed_change_id}", check_type: ALL}}) {{ ok }} }}'
    )
    await session_client.call_tool("mutate_graphql", {"query": mutation})
    second = await _wait_for_checks(session_client, proposed_change_id, previous_run_id=first["run_id"])
    assert second["result"] == "passed", second
    assert second["run_id"] != first["run_id"]
    assert second["started_at"] > first["started_at"]


async def test_only_a_changed_attribute_gets_a_new_update_time(
    infrahub_client: InfrahubClient, main_widget: str
) -> None:
    """The update times of a check tell whether its message is from an earlier run."""
    await _require_infrahub(infrahub_client, _CHECKS_VERSION)

    async def update_times() -> tuple[str, str]:
        data = await infrahub_client.execute_graphql(
            query="""query ($ids: [ID]) { TestingWidget(ids: $ids) {
                edges { node { name { updated_at } color { updated_at } } }
            } }""",
            variables={"ids": [main_widget]},
        )
        [edge] = data["TestingWidget"]["edges"]
        return edge["node"]["name"]["updated_at"], edge["node"]["color"]["updated_at"]

    created_name, created_color = await update_times()
    await infrahub_client.execute_graphql(
        query='mutation ($id: String!) { TestingWidgetUpdate(data: {id: $id, color: {value: "blue"}}) { ok } }',
        variables={"id": main_widget},
    )
    updated_name, updated_color = await update_times()

    assert created_name == created_color
    assert updated_name == created_name
    assert updated_color > created_color


async def test_checks_fail_on_a_data_conflict_until_a_branch_is_chosen(
    session_client: Client, infrahub_client: InfrahubClient, main_widget: str
) -> None:
    await _require_infrahub(infrahub_client, _CHECKS_VERSION)

    branch = await _upsert_widget(session_client, node_id=main_widget, color="green")
    await infrahub_client.execute_graphql(
        query='mutation ($id: String!) { TestingWidgetUpdate(data: {id: $id, color: {value: "blue"}}) { ok } }',
        variables={"id": main_widget},
    )
    proposed_change_id = await _propose_changes(session_client, "Paint a widget")

    checks = await _wait_for_checks(session_client, proposed_change_id)
    assert checks["result"] == "failed", checks
    [failure] = checks["failures"]
    assert failure["validator"] == "Data Integrity"
    assert f"'green' on {branch}" in failure["message"]
    assert "'blue' on main" in failure["message"]

    data = await infrahub_client.execute_graphql(
        query="""query ($branch: String) { DiffTree(branch: $branch) {
            nodes { uuid attributes { name conflict { uuid } } }
        } }""",
        variables={"branch": branch},
    )
    [conflict_id] = [
        attribute["conflict"]["uuid"]
        for node in data["DiffTree"]["nodes"]
        for attribute in node["attributes"]
        if attribute["conflict"]
    ]
    await infrahub_client.execute_graphql(
        query="""mutation ($id: String!) {
            ResolveDiffConflict(data: {conflict_id: $id, selected_branch: DIFF_BRANCH}) { ok }
        }""",
        variables={"id": conflict_id},
    )
    resolved = await _wait_for_checks(session_client, proposed_change_id)
    assert resolved["result"] == "passed", resolved
    assert resolved["failures"] == []


async def test_checks_name_the_branch_that_deleted_a_changed_node(
    session_client: Client, infrahub_client: InfrahubClient
) -> None:
    await _require_infrahub(infrahub_client, _CHECKS_VERSION)

    widget = await infrahub_client.create(kind=WIDGET_KIND, name=f"widget-{uuid4().hex[:8]}", color="red")
    await widget.save()
    branch = await _upsert_widget(session_client, node_id=str(widget.id), color="green")
    await widget.delete()
    proposed_change_id = await _propose_changes(session_client, "Paint a deleted widget")

    checks = await _wait_for_checks(session_client, proposed_change_id)
    assert checks["result"] == "failed", checks
    assert any(
        f"{widget.id}: removed on main, updated on {branch}" in failure["message"] for failure in checks["failures"]
    ), checks
