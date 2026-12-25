"""Check how the tools find a generator and its targets, and that run_generator starts it at most once.

``FakeInfrahub`` executes each GraphQL document against a part of Infrahub's schema, so a
wrong field, argument or variable in a document fails the test.
"""

from __future__ import annotations

import json
import os
import subprocess  # noqa: S404 - runs the server in a child process to test startup config
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from graphql import build_schema, graphql_sync
from httpx import RemoteProtocolError
from infrahub_sdk.branch import BranchStatus
from infrahub_sdk.exceptions import (
    GraphQLError,
    JsonDecodeError,
    ServerNotReachableError,
    ServerNotResponsiveError,
    URLNotFoundError,
)

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.middleware import WRITE_TAG
from infrahub_mcp.session_branch import get_session_branch, resolve_session_branch
from infrahub_mcp.tools.generators import get_generators, run_generator
from infrahub_mcp.tools.generators import mcp as generators_mcp
from infrahub_mcp.tools.generators import write_mcp as generators_write_mcp
from infrahub_mcp.tools.gql import query_graphql
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from infrahub_mcp.context import AppContext

_SCHEMA = build_schema("""
type Query {
  CoreGeneratorDefinition(
    ids: [ID], name__value: String, limit: Int, offset: Int
  ): PaginatedCoreGeneratorDefinition!
  InfrahubTask(related_node__ids: [String], workflow: [String], state: [StateType], limit: Int): Tasks!
}
type Mutation {
  CoreGeneratorDefinitionRun(
    data: GeneratorDefinitionRequestRunInput!, wait_until_completion: Boolean
  ): GeneratorDefinitionRequestRun
}

type PaginatedCoreGeneratorDefinition { count: Int! edges: [EdgedCoreGeneratorDefinition!]! }
type EdgedCoreGeneratorDefinition { node: CoreGeneratorDefinition }
type CoreGeneratorDefinition {
  id: String!
  name: TextAttribute
  description: TextAttribute
  parameters: JSONAttribute
  query: NestedEdgedCoreGraphQLQuery!
  targets: NestedEdgedCoreGroup!
}
scalar GenericScalar
type TextAttribute { value: String }
type JSONAttribute { value: GenericScalar }
type NestedEdgedCoreGraphQLQuery { node: CoreGraphQLQuery }
type CoreGraphQLQuery { name: TextAttribute }
type NestedEdgedCoreGroup { node: CoreGroup }
type CoreGroup {
  id: String
  display_label: String
  members(ids: [ID], limit: Int, offset: Int): NestedPaginatedCoreNode!
}
type NestedPaginatedCoreNode { count: Int! edges: [NestedEdgedCoreNode!] }
type NestedEdgedCoreNode { node: CoreNode }
interface CoreNode { id: String display_label: String }
type DcimDevice implements CoreNode { id: String display_label: String }

input GeneratorDefinitionRequestRunInput { id: String nodes: [String!] }
type GeneratorDefinitionRequestRun { ok: Boolean task: TaskInfo }
type TaskInfo { id: String }

type Tasks { edges: [TaskNodes!]! }
type TaskNodes { node: TaskNode }
type TaskNode { id: String! state: StateType branch: String created_at: String! parameters: GenericScalar }
enum StateType { SCHEDULED PENDING RUNNING COMPLETED FAILED CANCELLED CRASHED PAUSED CANCELLING }
""")

_FABRIC_ID = "18f477d5-bcbf-5a00-35ca-c51dc732138c"
_RACK_ID = "18f477d6-464d-eaab-35ce-c51ddf0f4089"
_GROUP_ID = "18f477d9-5e21-4c7b-8d10-3f9b2c6a1e55"
_URL = "http://infrahub.invalid/graphql"


class FakeInfrahub:
    """Stands in for ``InfrahubClient``, and records the runs that it was asked to start."""

    def __init__(
        self, *definitions: dict[str, Any], run_error: Exception | None = None, returns_task: bool = True
    ) -> None:
        self.branch = MagicMock()
        self.branch.create = AsyncMock()
        self.branch.all = AsyncMock(return_value={"trunk": SimpleNamespace(name="trunk", is_default=True)})
        self.branch.get = AsyncMock(return_value=SimpleNamespace(status=BranchStatus.OPEN))
        self.runs: list[dict[str, Any]] = []
        self._definitions = definitions
        self._run_error = run_error
        self._returns_task = returns_task
        self.branches_read: list[str | None] = []
        self.worker_is_free = True

    async def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, branch_name: str | None = None
    ) -> dict[str, Any]:
        root = {
            "CoreGeneratorDefinition": self._find,
            "CoreGeneratorDefinitionRun": self._run,
            "InfrahubTask": self._tasks,
        }
        result = graphql_sync(_SCHEMA, query, root, context_value=branch_name, variable_values=variables)
        if result.errors:
            raise result.errors[0].original_error or result.errors[0]
        assert result.data is not None
        return result.data

    def _find(
        self,
        info: Any,
        ids: list[str] | None = None,
        name__value: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        self.branches_read.append(info.context)
        found = [
            definition
            for definition in self._definitions
            if (ids is None or definition["id"] in ids)
            and (name__value is None or definition["name"]["value"] == name__value)
        ]
        page = found[offset:][:limit]
        return {"count": len(found), "edges": [{"node": definition} for definition in page]}

    def _run(self, info: Any, data: dict[str, Any], *, wait_until_completion: bool = True) -> dict[str, Any]:
        self.runs.append({"branch": info.context, "data": data, "waits": wait_until_completion})
        if self._run_error is not None:
            raise self._run_error
        return {"ok": True, "task": {"id": f"task-{len(self.runs)}"} if self._returns_task else None}

    def _tasks(
        self,
        _info: Any,
        limit: int,
        related_node__ids: list[str] | None = None,
        workflow: list[str] | None = None,
        state: list[str] | None = None,
    ) -> dict[str, Any]:
        """Return the runs as Infrahub does: a run has no related node and no branch until a worker starts it."""
        run_state = "RUNNING" if self.worker_is_free else "SCHEDULED"
        tasks = [
            {
                "id": f"task-{number}",
                "state": run_state,
                "branch": run["branch"] if self.worker_is_free else None,
                "created_at": "2026-01-01T00:00:00Z",
                "parameters": {
                    "model": {
                        "generator_definition": {"definition_id": run["data"]["id"]},
                        "branch": run["branch"],
                    }
                },
            }
            for number, run in enumerate(self.runs, start=1)
            if (related_node__ids is None or (self.worker_is_free and run["data"]["id"] in related_node__ids))
            and (workflow is None or "request-generator-definition-run" in workflow)
            and (state is None or run_state in state)
        ]
        return {"edges": [{"node": task} for task in tasks[:limit]]}


def _definition(
    name: str = "fabric", definition_id: str = _FABRIC_ID, *, members: tuple[str, ...] | None = ("leaf-1", "leaf-2")
) -> dict[str, Any]:
    """Build a generator definition; ``members=None`` gives it no group of targets."""

    def find_members(
        _info: Any, ids: list[str] | None = None, limit: int | None = None, offset: int = 0
    ) -> dict[str, Any]:
        found = [member for member in members or () if ids is None or member in ids]
        nodes = [{"__typename": "DcimDevice", "id": member, "display_label": f"label of {member}"} for member in found]
        return {"count": len(found), "edges": [{"node": node} for node in nodes[offset:][:limit]]}

    group = None
    if members is not None:
        group = {"id": _GROUP_ID, "display_label": "fabric switches", "members": find_members}
    return {
        "id": definition_id,
        "name": {"value": name},
        "description": {"value": None},
        "parameters": {"value": {"device": "name__value"}},
        "query": {"node": {"name": {"value": f"{name}-query"}}},
        "targets": {"node": group},
    }


def _app_ctx(client: FakeInfrahub) -> AppContext:
    return make_app_context(client=client, config=ServerConfig(auth_mode="none"))


def _ctx(client: FakeInfrahub) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = _app_ctx(client)
    ctx.request_context.session._connection.session_id = "s-1"  # noqa: SLF001
    ctx.info = AsyncMock()
    ctx.warning = AsyncMock()
    ctx.error = AsyncMock()
    return ctx


@asynccontextmanager
async def _mcp_client(client: FakeInfrahub) -> AsyncGenerator[Client]:
    """Connect an MCP client, so that the input schema of the tool applies."""

    @asynccontextmanager
    async def lifespan(_server: FastMCP) -> AsyncGenerator[AppContext]:
        yield _app_ctx(client)

    server = FastMCP("test", lifespan=lifespan)
    server.mount(generators_mcp)
    server.mount(generators_write_mcp)
    async with Client(server) as mcp_client:
        yield mcp_client


@pytest.mark.parametrize("generator", ["fabric", _FABRIC_ID], ids=["name", "id"])
async def test_starts_the_generator_once_on_the_session_branch_without_waiting(generator: str) -> None:
    client = FakeInfrahub(_definition(), _definition("rack", _RACK_ID))
    ctx = _ctx(client)

    result = await run_generator(ctx=ctx, generator=generator)

    branch = get_session_branch(ctx)
    assert branch is not None
    assert client.runs == [{"branch": branch, "data": {"id": _FABRIC_ID}, "waits": False}]
    assert result == {
        "task_id": "task-1",
        "generator": "fabric",
        "generator_id": _FABRIC_ID,
        "branch": branch,
        "target_count": 2,
    }


async def test_runs_once_for_each_requested_target() -> None:
    client = FakeInfrahub(_definition(members=("leaf-1", "leaf-2", "leaf-3")))

    result = await run_generator(ctx=_ctx(client), generator="fabric", target_node_ids=["leaf-3", "leaf-1", "leaf-3"])

    assert [run["data"] for run in client.runs] == [{"id": _FABRIC_ID, "nodes": ["leaf-3", "leaf-1"]}]
    assert result["target_count"] == 2


@pytest.mark.parametrize("generator", ["spine", _RACK_ID], ids=["name", "id"])
async def test_unknown_generator_says_how_to_list_the_generators(generator: str) -> None:
    client = FakeInfrahub(_definition())

    with pytest.raises(ToolError, match=rf"(?s)No generator '{generator}'.*get_generators\(\)"):
        await run_generator(ctx=_ctx(client), generator=generator)

    assert client.runs == []


async def test_ambiguous_name_returns_the_ids_to_choose_from() -> None:
    client = FakeInfrahub(_definition(definition_id=_FABRIC_ID), _definition(definition_id=_RACK_ID))

    with pytest.raises(ToolError, match=f"{_FABRIC_ID}, {_RACK_ID}"):
        await run_generator(ctx=_ctx(client), generator="fabric")

    assert client.runs == []


@pytest.mark.parametrize(
    ("members", "reason"),
    [
        pytest.param((), f"'fabric switches' is empty.*node_upsert.*member_of_groups.*{_GROUP_ID}", id="empty-group"),
        pytest.param(None, "no group of targets.*infrahub.yml", id="no-group"),
    ],
)
@pytest.mark.parametrize("target_node_ids", [None, ["leaf-1"]], ids=["all-targets", "one-target"])
async def test_generator_without_target_does_not_start(
    members: tuple[str, ...] | None, reason: str, target_node_ids: list[str] | None
) -> None:
    client = FakeInfrahub(_definition(members=members))

    with pytest.raises(ToolError, match=f"(?s){reason}"):
        await run_generator(ctx=_ctx(client), generator="fabric", target_node_ids=target_node_ids)

    assert client.runs == []


async def test_names_the_nodes_outside_the_group_and_does_not_start() -> None:
    """Infrahub ignores such a node, and reports a run for no node as a success."""
    client = FakeInfrahub(_definition(members=("leaf-1", "leaf-2")))

    with pytest.raises(ToolError, match=r"(?s): spine-1, spine-2\. The generator did not run.*generator='fabric'\)"):
        await run_generator(ctx=_ctx(client), generator="fabric", target_node_ids=["leaf-1", "spine-1", "spine-2"])

    assert client.runs == []


async def test_empty_list_of_targets_is_rejected() -> None:
    """Infrahub would run the generator for no node, and report a success."""
    client = FakeInfrahub(_definition())

    async with _mcp_client(client) as mcp_client:
        with pytest.raises(ToolError, match="target_node_ids"):
            await mcp_client.call_tool("run_generator", {"generator": "fabric", "target_node_ids": []})

    assert client.runs == []


async def test_null_targets_run_the_generator_for_the_whole_group() -> None:
    client = FakeInfrahub(_definition())

    async with _mcp_client(client) as mcp_client:
        result = await mcp_client.call_tool("run_generator", {"generator": "fabric", "target_node_ids": None})

    assert result.data["target_count"] == 2
    assert [run["data"] for run in client.runs] == [{"id": _FABRIC_ID}]


@pytest.mark.parametrize(
    "error",
    [
        ServerNotResponsiveError(url=_URL, timeout=60),
        ServerNotReachableError(address=_URL),
        RemoteProtocolError("Server disconnected without sending a response."),
        JsonDecodeError(content="<html>502 Bad Gateway</html>", url=_URL),
        KeyError("data"),
    ],
    ids=lambda error: type(error).__name__,
)
async def test_lost_answer_leads_to_the_run_that_may_have_started(error: Exception) -> None:
    """A second call would start a second run, so the message must lead to the first one."""
    client = FakeInfrahub(_definition(), run_error=error)
    ctx = _ctx(client)

    with pytest.raises(ToolError, match="may have started") as raised:
        await run_generator(ctx=ctx, generator="fabric")

    message = str(raised.value)
    assert "Do not run it again" in message
    assert "retry" not in message.lower()
    assert "run_generator" not in message
    assert len(client.runs) == 1

    query = message.partition("query_graphql: ")[2]
    found = await query_graphql(ctx=ctx, query=query)
    assert [edge["node"]["id"] for edge in found["started"]["edges"]] == ["task-1"]

    client.worker_is_free = False
    found = await query_graphql(ctx=ctx, query=query)
    assert found["started"]["edges"] == []
    (waiting,) = [edge["node"] for edge in found["waiting"]["edges"]]
    assert waiting["id"] == "task-1"
    assert waiting["parameters"]["model"]["generator_definition"]["definition_id"] == _FABRIC_ID
    assert waiting["parameters"]["model"]["branch"] == get_session_branch(ctx)


async def test_missing_task_leads_to_the_run_that_may_have_started() -> None:
    client = FakeInfrahub(_definition(), returns_task=False)

    with pytest.raises(ToolError, match=r"(?s)did not return the ID of the task.*Do not run it again"):
        await run_generator(ctx=_ctx(client), generator="fabric")

    assert len(client.runs) == 1


async def test_lists_the_generators_with_what_they_need() -> None:
    client = FakeInfrahub(_definition(), _definition("rack", _RACK_ID, members=None))

    result = await get_generators(ctx=_ctx(client), branch="b")

    assert result == {
        "branch": "b",
        "generators": [
            {
                "id": _FABRIC_ID,
                "name": "fabric",
                "description": None,
                "query": "fabric-query",
                "parameters": {"device": "name__value"},
                "target_group": "fabric switches",
                "target_group_id": _GROUP_ID,
                "target_count": 2,
            },
            {
                "id": _RACK_ID,
                "name": "rack",
                "description": None,
                "query": "rack-query",
                "parameters": {"device": "name__value"},
                "target_group": None,
                "target_group_id": None,
                "target_count": 0,
            },
        ],
        "total_count": 2,
        "has_more": False,
    }


@pytest.mark.parametrize("generator", ["fabric", _FABRIC_ID], ids=["name", "id"])
async def test_lists_the_targets_of_one_generator_page_by_page(generator: str) -> None:
    client = FakeInfrahub(_definition(members=("leaf-1", "leaf-2", "leaf-3")), _definition("rack", _RACK_ID))
    ctx = _ctx(client)

    first = await get_generators(ctx=ctx, generator=generator, limit=2)
    second = await get_generators(ctx=ctx, generator=generator, limit=2, offset=2)

    assert first["generator"]["name"] == "fabric"
    assert first["targets"] == [
        {"id": "leaf-1", "label": "label of leaf-1", "kind": "DcimDevice"},
        {"id": "leaf-2", "label": "label of leaf-2", "kind": "DcimDevice"},
    ]
    assert (first["total_count"], first["has_more"]) == (3, True)
    assert [target["id"] for target in second["targets"]] == ["leaf-3"]
    assert (second["total_count"], second["has_more"]) == (3, False)


async def test_generators_are_listed_page_by_page() -> None:
    client = FakeInfrahub(_definition(), _definition("rack", _RACK_ID))

    result = await get_generators(ctx=_ctx(client), limit=1, offset=1)

    assert [generator["name"] for generator in result["generators"]] == ["rack"]
    assert (result["total_count"], result["has_more"]) == (2, False)


@pytest.mark.parametrize("members", [(), None], ids=["empty-group", "no-group"])
async def test_generator_without_target_has_an_empty_list_of_targets(members: tuple[str, ...] | None) -> None:
    result = await get_generators(ctx=_ctx(FakeInfrahub(_definition(members=members))), generator="fabric")

    assert (result["targets"], result["total_count"], result["has_more"]) == ([], 0, False)


async def test_reads_the_branch_on_which_run_generator_would_run() -> None:
    client = FakeInfrahub(_definition())
    ctx = _ctx(client)

    before = await get_generators(ctx=ctx)
    session_branch = await resolve_session_branch(ctx)
    after = await get_generators(ctx=ctx, generator="fabric")
    other = await get_generators(ctx=ctx, branch="other")

    assert [before["branch"], after["branch"], other["branch"]] == ["trunk", session_branch, "other"]
    assert client.branches_read == ["trunk", session_branch, "other"]


async def test_targets_of_an_unknown_generator_are_an_error() -> None:
    with pytest.raises(ToolError, match=r"(?s)No generator 'spine' exists on branch 'b'.*get_generators\(\)"):
        await get_generators(ctx=_ctx(FakeInfrahub(_definition())), generator="spine", branch="b")


async def test_unknown_branch_leads_to_the_list_of_branches() -> None:
    client = MagicMock()
    client.execute_graphql = AsyncMock(side_effect=URLNotFoundError(url="http://infrahub.invalid/graphql/gone"))

    with pytest.raises(ToolError, match=r"(?s)The branch 'gone' does not exist.*infrahub://branches"):
        await get_generators(ctx=_ctx(client), branch="gone")


@pytest.mark.parametrize("page", [{"limit": 0}, {"limit": 201}, {"offset": -1}], ids=str)
async def test_impossible_page_is_refused(page: dict[str, int]) -> None:
    """A page without a generator would announce more generators for ever."""
    client = FakeInfrahub(_definition())

    async with _mcp_client(client) as mcp_client:
        with pytest.raises(ToolError, match=r"limit|offset"):
            await mcp_client.call_tool("get_generators", page)

    assert client.branches_read == []


async def test_get_generators_is_declared_as_a_read() -> None:
    (tool,) = await generators_mcp.list_tools()

    assert WRITE_TAG not in tool.tags
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True


async def test_branch_merged_before_the_run_is_forgotten() -> None:
    error = GraphQLError(
        errors=[], message="Branch 'b' has been merged and is read-only. No modifications are allowed."
    )
    client = FakeInfrahub(_definition(), run_error=error)
    ctx = _ctx(client)
    branch = await resolve_session_branch(ctx)
    client.branch.get.side_effect = [
        SimpleNamespace(status=BranchStatus.OPEN),
        SimpleNamespace(status=BranchStatus.MERGED),
    ]

    with pytest.raises(ToolError, match=rf"(?s){branch}.*a fresh session branch will be created"):
        await run_generator(ctx=ctx, generator="fabric")

    assert get_session_branch(ctx) is None
    assert [run["branch"] for run in client.runs] == [branch]


async def test_other_graphql_error_keeps_the_session_branch_and_the_reason() -> None:
    client = FakeInfrahub(_definition(), run_error=GraphQLError(errors=[], message="You are not allowed to do that"))
    ctx = _ctx(client)

    with pytest.raises(ToolError, match="You are not allowed to do that"):
        await run_generator(ctx=ctx, generator="fabric")

    assert get_session_branch(ctx) is not None
    assert len(client.runs) == 1


async def test_is_declared_as_a_destructive_write_that_must_not_be_repeated() -> None:
    (tool,) = await generators_write_mcp.list_tools()

    assert WRITE_TAG in tool.tags
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is False
    assert tool.annotations.destructive_hint is True
    assert tool.annotations.idempotent_hint is False


_LIST_TOOLS = """
import asyncio, json
from fastmcp import Client
from infrahub_mcp.server import mcp

async def main():
    async with Client(mcp) as client:
        print(json.dumps([tool.name for tool in await client.list_tools()]))

asyncio.run(main())
"""


@pytest.mark.parametrize("read_only", [True, False])
def test_offered_only_by_a_writable_server(read_only: bool) -> None:
    # The server reads its configuration at import time, so each case needs a new interpreter.
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("INFRAHUB_")},
        "INFRAHUB_ADDRESS": "http://infrahub.invalid",
        "INFRAHUB_API_TOKEN": "unused",
        "INFRAHUB_MCP_ENV_FILE": "",
        "INFRAHUB_MCP_READ_ONLY": "true" if read_only else "false",
    }

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _LIST_TOOLS], env=env, capture_output=True, text=True, check=True, timeout=60
    )

    tools = json.loads(result.stdout.strip().splitlines()[-1])
    assert ("run_generator" in tools) is not read_only
    assert {"get_generators", "wait_for_task", "wait_for_proposed_change_checks", "get_branch_diff"} <= set(tools)
