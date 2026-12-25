"""Check how run_generator finds a generator, checks its targets, and starts it at most once.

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
)

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.middleware import WRITE_TAG
from infrahub_mcp.session_branch import get_session_branch, resolve_session_branch
from infrahub_mcp.tools.generators import mcp as generators_mcp
from infrahub_mcp.tools.generators import run_generator
from infrahub_mcp.tools.gql import query_graphql
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from infrahub_mcp.context import AppContext

_SCHEMA = build_schema("""
type Query {
  CoreGeneratorDefinition(ids: [ID], name__value: String): PaginatedCoreGeneratorDefinition!
  InfrahubTask(related_node__ids: [String], limit: Int): Tasks!
}
type Mutation {
  CoreGeneratorDefinitionRun(
    data: GeneratorDefinitionRequestRunInput!, wait_until_completion: Boolean
  ): GeneratorDefinitionRequestRun
}

type PaginatedCoreGeneratorDefinition { edges: [EdgedCoreGeneratorDefinition!]! }
type EdgedCoreGeneratorDefinition { node: CoreGeneratorDefinition }
type CoreGeneratorDefinition { id: String! name: TextAttribute targets: NestedEdgedCoreGroup! }
type TextAttribute { value: String }
type NestedEdgedCoreGroup { node: CoreGroup }
type CoreGroup { display_label: String members(ids: [ID], limit: Int): NestedPaginatedCoreNode! }
type NestedPaginatedCoreNode { count: Int! edges: [NestedEdgedCoreNode!] }
type NestedEdgedCoreNode { node: CoreNode }
type CoreNode { id: String }

input GeneratorDefinitionRequestRunInput { id: String nodes: [String!] }
type GeneratorDefinitionRequestRun { ok: Boolean task: TaskInfo }
type TaskInfo { id: String }

type Tasks { edges: [TaskNodes!]! }
type TaskNodes { node: TaskNode }
type TaskNode { id: String! state: String branch: String created_at: String! }
""")

_FABRIC_ID = "18f477d5-bcbf-5a00-35ca-c51dc732138c"
_RACK_ID = "18f477d6-464d-eaab-35ce-c51ddf0f4089"
_URL = "http://infrahub.invalid/graphql"


class FakeInfrahub:
    """Stands in for ``InfrahubClient``, and records the runs that it was asked to start."""

    def __init__(self, *definitions: dict[str, Any], run_error: Exception | None = None) -> None:
        self.branch = MagicMock()
        self.branch.create = AsyncMock()
        self.branch.get = AsyncMock(return_value=SimpleNamespace(status=BranchStatus.OPEN))
        self.runs: list[dict[str, Any]] = []
        self._definitions = definitions
        self._run_error = run_error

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

    def _find(self, _info: Any, ids: list[str] | None = None, name__value: str | None = None) -> dict[str, Any]:
        found = [
            definition
            for definition in self._definitions
            if (ids is None or definition["id"] in ids)
            and (name__value is None or definition["name"]["value"] == name__value)
        ]
        return {"edges": [{"node": definition} for definition in found]}

    def _run(self, info: Any, data: dict[str, Any], *, wait_until_completion: bool = True) -> dict[str, Any]:
        self.runs.append({"branch": info.context, "data": data, "waits": wait_until_completion})
        if self._run_error is not None:
            raise self._run_error
        return {"ok": True, "task": {"id": f"task-{len(self.runs)}"}}

    def _tasks(self, _info: Any, related_node__ids: list[str], limit: int) -> dict[str, Any]:
        tasks = [
            {"id": f"task-{number}", "state": "RUNNING", "branch": run["branch"], "created_at": "2026-01-01T00:00:00Z"}
            for number, run in enumerate(self.runs, start=1)
            if run["data"]["id"] in related_node__ids
        ]
        return {"edges": [{"node": task} for task in tasks[:limit]]}


def _definition(
    name: str = "fabric", definition_id: str = _FABRIC_ID, *, members: tuple[str, ...] | None = ("leaf-1", "leaf-2")
) -> dict[str, Any]:
    """Build a generator definition; ``members=None`` gives it no group of targets."""

    def find_members(_info: Any, ids: list[str] | None = None, limit: int | None = None) -> dict[str, Any]:
        found = [member for member in members or () if ids is None or member in ids]
        return {"count": len(found), "edges": [{"node": {"id": member}} for member in found[:limit]]}

    group = None if members is None else {"display_label": "fabric switches", "members": find_members}
    return {"id": definition_id, "name": {"value": name}, "targets": {"node": group}}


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

    with pytest.raises(ToolError, match=rf"(?s)No generator '{generator}'.*CoreGeneratorDefinition"):
        await run_generator(ctx=_ctx(client), generator=generator)

    assert client.runs == []


async def test_ambiguous_name_returns_the_ids_to_choose_from() -> None:
    client = FakeInfrahub(_definition(definition_id=_FABRIC_ID), _definition(definition_id=_RACK_ID))

    with pytest.raises(ToolError, match=f"{_FABRIC_ID}, {_RACK_ID}"):
        await run_generator(ctx=_ctx(client), generator="fabric")

    assert client.runs == []


@pytest.mark.parametrize("members", [(), None], ids=["empty-group", "no-group"])
@pytest.mark.parametrize("target_node_ids", [None, ["leaf-1"]], ids=["all-targets", "one-target"])
async def test_generator_without_target_does_not_start(
    members: tuple[str, ...] | None, target_node_ids: list[str] | None
) -> None:
    client = FakeInfrahub(_definition(members=members))

    with pytest.raises(ToolError, match="has no target"):
        await run_generator(ctx=_ctx(client), generator="fabric", target_node_ids=target_node_ids)

    assert client.runs == []


async def test_names_the_nodes_outside_the_group_and_does_not_start() -> None:
    """Infrahub ignores such a node, and reports a run for no node as a success."""
    client = FakeInfrahub(_definition(members=("leaf-1", "leaf-2")))

    with pytest.raises(ToolError, match=r"(?s): spine-1, spine-2\. The generator did not run.*'fabric switches'"):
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

    found = await query_graphql(ctx=ctx, query=message.partition("query_graphql: ")[2])
    assert [edge["node"]["id"] for edge in found["InfrahubTask"]["edges"]] == ["task-1"]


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
    (tool,) = await generators_mcp.list_tools()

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
    assert {"wait_for_task", "wait_for_proposed_change_checks", "get_branch_diff"} <= set(tools)
