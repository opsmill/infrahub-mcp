"""Check how get_branch_diff updates the diff of a branch, and how it returns the changed nodes.

``FakeInfrahub`` executes each GraphQL document against a part of Infrahub's schema, so a
wrong field, argument or variable in a document fails the test.
"""

from __future__ import annotations

import asyncio
import json
import random
from contextlib import asynccontextmanager
from operator import itemgetter
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import ToolError
from graphql import build_schema, graphql_sync
from infrahub_sdk.exceptions import BranchNotFoundError, GraphQLError, ServerNotResponsiveError

from infrahub_mcp import infrahub_tasks, mcp_tasks
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.mcp_tasks import InfrahubTasksExtension
from infrahub_mcp.session_branch import resolve_session_branch
from infrahub_mcp.tools.long_running import get_branch_diff
from infrahub_mcp.tools.long_running import mcp as long_running_mcp
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from infrahub_mcp.context import AppContext

_SCHEMA = build_schema("""
type Query {
  DiffTree(
    branch: String, filters: DiffTreeQueryFilters, include_parents: Boolean, limit: Int, offset: Int
  ): DiffTree
  InfrahubTask(ids: [String], limit: Int, log_limit: Int): Tasks!
}
type Mutation {
  DiffUpdate(data: DiffUpdateInput!, wait_until_completion: Boolean): DiffUpdateMutation
}

input DiffUpdateInput { branch: String! }
type DiffUpdateMutation { ok: Boolean task: TaskInfo }
type TaskInfo { id: String }

type Tasks { edges: [TaskNodes!]! }
type TaskNodes { node: TaskNode }
type TaskNode { id: String! title: String! workflow: String state: String branch: String logs: TaskLogEdge }
type TaskLogEdge { edges: [TaskLogNodes!]! }
type TaskLogNodes { node: TaskLog }
type TaskLog { message: String! severity: String! }

enum DiffAction { ADDED REMOVED UNCHANGED UPDATED }
input DiffTreeQueryFilters { status: IncExclFilterStatusOptions }
input IncExclFilterStatusOptions { excludes: [DiffAction] includes: [DiffAction] }
type DiffTree {
  to_time: String! num_added: Int! num_updated: Int! num_removed: Int! num_conflicts: Int!
  num_untracked_diff_changes: Int nodes: [DiffNode!]
}
type DiffNode {
  uuid: String! kind: String! label: String! status: DiffAction! contains_conflict: Boolean!
  attributes: [DiffAttribute!]! relationships: [DiffRelationship!]!
}
type DiffAttribute { name: String! status: DiffAction! contains_conflict: Boolean! properties: [DiffProperty!] }
type DiffProperty { property_type: String! status: DiffAction! previous_value: String new_value: String }
type DiffRelationship {
  name: String! status: DiffAction! contains_conflict: Boolean! elements: [DiffSingleRelationship!]!
}
type DiffSingleRelationship {
  status: DiffAction! peer_id: String! peer_label: String contains_conflict: Boolean!
}
""")

_BRANCH = "feature"
_COMPUTED_AT = "2026-01-01T00:00:00+00:00"
_OUTAGE = ServerNotResponsiveError(url="http://infrahub.test/graphql", timeout=60)


class FakeInfrahub:
    """Stands in for ``InfrahubClient``, with one branch whose stored diff has ``nodes``.

    ``nodes=None`` means that Infrahub never computed the diff. ``writes_during_updates``
    is the number of updates during which somebody changes the branch. ``task_state=None`` means
    that Infrahub deleted the task of the update. A test can set ``update_errors`` and
    ``page_errors``: the errors of the next requests to update the diff and to read a page, where
    ``None`` stands for an answer.
    """

    def __init__(
        self,
        nodes: list[dict[str, Any]] | None = None,
        *,
        untracked_changes: int = 0,
        writes_during_updates: int = 0,
        task_state: str | None = "COMPLETED",
        task_log: tuple[str, ...] = (),
    ) -> None:
        self.branch = MagicMock()
        self.branch.all = AsyncMock(return_value={"main": SimpleNamespace(name="main", is_default=True)})
        self.branch.create = AsyncMock(side_effect=self._create_branch)
        self.updates: list[dict[str, Any]] = []
        self.update_errors: list[Exception | None] = []
        self.pages_read = 0
        self.page_errors: list[Exception | None] = []
        self._branches = {_BRANCH, "main"}
        self._nodes = nodes
        self._untracked_changes = untracked_changes
        self._writes_during_updates = writes_during_updates
        self._task_state = task_state
        self._task_log = task_log

    def _create_branch(self, *, branch_name: str, **_: Any) -> None:
        self._branches.add(branch_name)

    def _check_branch(self, branch: str) -> None:
        if branch not in self._branches:
            raise BranchNotFoundError(identifier=branch)

    async def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, branch_name: str | None = None
    ) -> dict[str, Any]:
        root = {"DiffTree": self._diff_tree, "DiffUpdate": self._diff_update, "InfrahubTask": self._tasks}
        result = graphql_sync(_SCHEMA, query, root, variable_values=variables)
        if result.errors:
            raise result.errors[0].original_error or result.errors[0]
        assert result.data is not None
        return result.data

    def _diff_update(self, _info: Any, data: dict[str, Any], *, wait_until_completion: bool = True) -> dict[str, Any]:
        self._check_branch(data["branch"])
        if self.update_errors and (error := self.update_errors.pop(0)) is not None:
            raise error
        self.updates.append({"branch": data["branch"], "waits": wait_until_completion})
        if self._task_state == "COMPLETED":
            self._untracked_changes = 1 if len(self.updates) <= self._writes_during_updates else 0
        return {"ok": True, "task": {"id": f"task-{len(self.updates)}"}}

    def _tasks(self, _info: Any, ids: list[str], **_: Any) -> dict[str, Any]:
        if self._task_state is None:
            return {"edges": []}
        logs = {"edges": [{"node": {"message": line, "severity": "error"}} for line in self._task_log]}
        task = {"title": "Update diff", "workflow": "diff-update", "state": self._task_state, "logs": logs}
        return {"edges": [{"node": {"id": task_id, **task}} for task_id in ids]}

    def _diff_tree(
        self,
        _info: Any,
        *,
        branch: str,
        limit: int,
        include_parents: bool = True,
        offset: int = 0,
        filters: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        self._check_branch(branch)
        # Only the query for a page has filters.
        if filters and self.page_errors and (error := self.page_errors.pop(0)) is not None:
            raise error
        if self._nodes is None:
            return None
        excluded = filters["status"]["excludes"] if filters else []
        changed = sorted((node for node in self._nodes if node["status"] not in excluded), key=itemgetter("uuid"))
        page = changed[offset : offset + limit]
        if offset and not page:
            return None
        if include_parents:
            page += [node for node in self._nodes if node["status"] == "UNCHANGED"]
        # Infrahub keeps the nodes of a page in a set.
        random.Random(offset).shuffle(page)
        self.pages_read += bool(filters)
        actions = [node["status"] for node in self._nodes]
        return {
            "to_time": _COMPUTED_AT,
            "num_added": actions.count("ADDED"),
            "num_updated": actions.count("UPDATED"),
            "num_removed": actions.count("REMOVED"),
            "num_conflicts": sum(node["contains_conflict"] for node in self._nodes),
            "num_untracked_diff_changes": self._untracked_changes,
            "nodes": page,
        }


class SilentInfrahub(FakeInfrahub):
    """Receives a request and never answers it: the queries that contain ``unanswered``, or ``default-branch``."""

    def __init__(self, unanswered: str) -> None:
        super().__init__([_node("a")])
        self.received = asyncio.Event()
        self.dropped = False
        self._unanswered = unanswered
        if unanswered == "default-branch":
            self.branch.all = AsyncMock(side_effect=self._hold)

    async def _hold(self) -> None:
        self.received.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.dropped = True

    async def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, branch_name: str | None = None
    ) -> dict[str, Any]:
        if self._unanswered in query:
            await self._hold()
        return await super().execute_graphql(query, variables, branch_name)


def _property(
    old: str | None, new: str | None, *, status: str = "UPDATED", property_type: str = "HAS_VALUE"
) -> dict[str, Any]:
    return {"property_type": property_type, "status": status, "previous_value": old, "new_value": new}


def _attribute(
    name: str, *properties: dict[str, Any], status: str = "UPDATED", conflict: bool = False
) -> dict[str, Any]:
    return {"name": name, "status": status, "contains_conflict": conflict, "properties": list(properties)}


def _relationship(
    name: str, peers: dict[str, str], *, status: str = "UPDATED", in_conflict: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Build a relationship; ``peers`` maps the ID of each peer to what happened to it."""
    elements = [
        {"peer_id": peer, "peer_label": peer.upper(), "status": action, "contains_conflict": peer in in_conflict}
        for peer, action in peers.items()
    ]
    return {"name": name, "status": status, "contains_conflict": bool(in_conflict), "elements": elements}


def _node(
    node_id: str,
    *attributes: dict[str, Any],
    status: str = "UPDATED",
    conflict: bool = False,
    relationships: tuple[dict[str, Any], ...] = (),
) -> dict[str, Any]:
    return {
        "uuid": node_id,
        "kind": "InfraDevice",
        "label": f"Device {node_id}",
        "status": status,
        "contains_conflict": conflict,
        "attributes": list(attributes),
        "relationships": list(relationships),
    }


def _ctx(client: FakeInfrahub, *, read_only: bool = False) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = make_app_context(
        client=client, config=ServerConfig(auth_mode="none", read_only=read_only)
    )
    ctx.request_context.session._connection.session_id = "s-1"  # noqa: SLF001
    ctx.info = AsyncMock()
    ctx.error = AsyncMock()
    ctx.report_progress = AsyncMock()
    return ctx


async def _walk(ctx: MagicMock, *, limit: int = 50) -> list[list[dict[str, Any]]]:
    """Read the whole diff as an agent does, and return the nodes of each page."""
    pages: list[list[dict[str, Any]]] = []
    offset: int | None = 0
    while offset is not None:
        result = await get_branch_diff(ctx=ctx, branch=_BRANCH, limit=limit, offset=offset)
        assert result["nodes"], f"empty page at offset {offset}"
        pages.append(result["nodes"])
        offset = result["next_offset"]
    return pages


class TestBranch:
    async def test_defaults_to_the_session_branch(self) -> None:
        client = FakeInfrahub([_node("a")])
        ctx = _ctx(client)
        session_branch = await resolve_session_branch(ctx)

        result = await get_branch_diff(ctx=ctx)

        assert result["branch"] == session_branch
        assert client.updates == [{"branch": session_branch, "waits": False}]
        assert [node["id"] for node in result["nodes"]] == ["a"]

    async def test_without_session_branch_asks_for_the_name_of_the_branch(self) -> None:
        client = FakeInfrahub([_node("a")])

        with pytest.raises(ToolError, match=r"(?s)This session has no session branch.*pass the name of the branch"):
            await get_branch_diff(ctx=_ctx(client))

        client.branch.create.assert_not_awaited()

    async def test_default_branch_is_rejected(self) -> None:
        """Infrahub accepts it, and computes a diff of the default branch with itself."""
        client = FakeInfrahub([_node("a")])

        with pytest.raises(ToolError, match="'main' is the default branch"):
            await get_branch_diff(ctx=_ctx(client), branch="main")

        assert client.updates == []

    @pytest.mark.parametrize("refresh", [True, False])
    async def test_unknown_branch_says_where_to_find_the_names(self, refresh: bool) -> None:
        with pytest.raises(ToolError, match=r"(?s)'typo'.*infrahub://branches"):
            await get_branch_diff(ctx=_ctx(FakeInfrahub([_node("a")])), branch="typo", refresh=refresh)

    async def test_other_graphql_error_keeps_its_reason(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeInfrahub()
        denied = GraphQLError(errors=[], message="You are not allowed to do that")
        monkeypatch.setattr(client, "execute_graphql", AsyncMock(side_effect=denied))

        with pytest.raises(ToolError, match="You are not allowed to do that"):
            await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)


class TestPages:
    @pytest.mark.parametrize("page", [{"limit": 0}, {"limit": 201}, {"offset": -1}], ids=str)
    async def test_impossible_page_is_refused(self, page: dict[str, int]) -> None:
        """Only a call through an MCP client checks the input schema of the tool."""
        client = FakeInfrahub([_node("a")])
        config = ServerConfig(auth_mode="none")

        @asynccontextmanager
        async def lifespan(_server: FastMCP) -> AsyncGenerator[AppContext]:
            yield make_app_context(client=client, config=config)

        server = FastMCP("test", lifespan=lifespan)
        server.add_extension(InfrahubTasksExtension(config))
        server.mount(long_running_mcp)

        async with Client(server) as mcp_client:
            with pytest.raises(ToolError, match=r"limit|offset"):
                await mcp_client.call_tool("get_branch_diff", {"branch": _BRANCH, **page})

        assert client.updates == []

    @pytest.mark.parametrize(
        ("count", "limit", "page_sizes"),
        [(7, 3, [3, 3, 1]), (6, 3, [3, 3]), (3, 3, [3]), (3, 1, [1, 1, 1])],
    )
    async def test_walk_returns_every_changed_node_once(self, count: int, limit: int, page_sizes: list[int]) -> None:
        node_ids = [f"node-{number}" for number in range(count)]
        unchanged = _node("node-1-parent", status="UNCHANGED")
        client = FakeInfrahub([unchanged, *(_node(node_id) for node_id in reversed(node_ids))])

        pages = await _walk(_ctx(client), limit=limit)

        assert [node["id"] for page in pages for node in page] == node_ids
        assert [len(page) for page in pages] == page_sizes

    async def test_long_changes_make_shorter_pages_without_losing_nodes(self) -> None:
        node_ids = [f"node-{number:02}" for number in range(40)]
        attributes = [_attribute(f"text_{number}", _property("a" * 450, "b" * 450)) for number in range(3)]
        client = FakeInfrahub([_node(node_id, *attributes) for node_id in node_ids])

        pages = await _walk(_ctx(client), limit=50)

        assert [node["id"] for page in pages for node in page] == node_ids
        assert len(pages) > 1
        assert max(len(json.dumps(page)) for page in pages) < 41_000

    async def test_node_larger_than_the_character_limit_is_returned_alone(self) -> None:
        huge = _node("b", *(_attribute(f"text_{n}", _property("a" * 450, "b" * 450)) for n in range(60)))
        client = FakeInfrahub([_node("a"), huge, _node("c")])

        pages = await _walk(_ctx(client))

        assert [[node["id"] for node in page] for page in pages] == [["a"], ["b"], ["c"]]
        assert len(pages[1][0]["attributes"]) == 60

    async def test_offset_past_the_end_is_not_taken_for_a_missing_diff(self) -> None:
        """Infrahub gives the same answer as for a branch without a diff."""
        result = await get_branch_diff(ctx=_ctx(FakeInfrahub([_node("a")])), branch=_BRANCH, offset=1)

        assert result["nodes"] == []
        assert result["next_offset"] is None
        assert result["message"] == "There is no changed node after this offset."


class TestNodeChanges:
    async def test_node_has_its_identity_and_action(self) -> None:
        nodes = [_node("a", status="ADDED"), _node("b", status="REMOVED"), _node("c")]

        result = await get_branch_diff(ctx=_ctx(FakeInfrahub(nodes)), branch=_BRANCH)

        assert result["nodes"] == [
            {"id": "a", "kind": "InfraDevice", "label": "Device a", "action": "added"},
            {"id": "b", "kind": "InfraDevice", "label": "Device b", "action": "removed"},
            {"id": "c", "kind": "InfraDevice", "label": "Device c", "action": "updated"},
        ]
        assert result["summary"] == {
            "added": 1,
            "updated": 1,
            "removed": 1,
            "conflicts": 0,
            "computed_at": _COMPUTED_AT,
            "up_to_date": True,
        }

    @pytest.mark.parametrize(
        ("attribute", "change"),
        [
            pytest.param(
                _attribute("x", _property("False", "True", property_type="IS_PROTECTED"), _property("red", "blue")),
                {"old": "red", "new": "blue"},
                id="value-and-property",
            ),
            pytest.param(_attribute("x", _property(None, "blue")), {"old": None, "new": "blue"}, id="added"),
            pytest.param(_attribute("x", _property("blue", "NULL")), {"old": "blue", "new": None}, id="null-value"),
            pytest.param(
                _attribute("x", _property("a" * 500, "b" * 501)),
                {"old": "a" * 500, "new": "b" * 500 + "… (501 characters)"},
                id="long-value",
            ),
            pytest.param(
                _attribute(
                    "x",
                    _property("red", "red", status="UNCHANGED"),
                    _property("False", "True", property_type="IS_PROTECTED"),
                    _property(None, "account-1", property_type="HAS_OWNER"),
                ),
                {"changed_properties": ["IS_PROTECTED", "HAS_OWNER"]},
                id="only-other-properties",
            ),
            pytest.param(
                _attribute("x", _property("red", "blue"), conflict=True),
                {"old": "red", "new": "blue", "conflict": True},
                id="conflict",
            ),
        ],
    )
    async def test_attribute_change(self, attribute: dict[str, Any], change: dict[str, Any]) -> None:
        result = await get_branch_diff(ctx=_ctx(FakeInfrahub([_node("a", attribute)])), branch=_BRANCH)

        assert result["nodes"][0]["attributes"] == {"x": change}

    async def test_derived_and_unchanged_attributes_are_left_out(self) -> None:
        derived = [_attribute(name, _property("a", "b")) for name in ("display_label", "human_friendly_id")]
        unchanged = _attribute("role", _property("leaf", "leaf", status="UNCHANGED"), status="UNCHANGED")
        nodes = [
            _node("a", *derived, unchanged, _attribute("name", _property("a", "b"))),
            _node("b", *derived, unchanged),
        ]

        result = await get_branch_diff(ctx=_ctx(FakeInfrahub(nodes)), branch=_BRANCH)

        assert result["nodes"][0]["attributes"] == {"name": {"old": "a", "new": "b"}}
        assert "attributes" not in result["nodes"][1]

    async def test_relationships_list_the_changed_peers(self) -> None:
        node = _node(
            "a",
            relationships=(
                _relationship("interfaces", {"eth0": "REMOVED", "eth1": "UNCHANGED", "eth2": "ADDED"}),
                _relationship("site", {"paris": "UNCHANGED"}, status="UNCHANGED"),
            ),
        )

        result = await get_branch_diff(ctx=_ctx(FakeInfrahub([node])), branch=_BRANCH)

        assert result["nodes"][0]["relationships"] == {
            "interfaces": [
                {"peer_id": "eth0", "peer": "ETH0", "action": "removed"},
                {"peer_id": "eth2", "peer": "ETH2", "action": "added"},
            ]
        }

    async def test_conflict_is_flagged_on_the_peers_that_have_it_which_come_first(self) -> None:
        peers = {"oslo": "REMOVED", "paris": "ADDED", "quito": "REMOVED", "rome": "UPDATED"}
        site = _relationship("site", peers, in_conflict=("paris", "rome"))
        client = FakeInfrahub([_node("a", conflict=True, relationships=(site,))])

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert result["nodes"][0]["relationships"] == {
            "site": [
                {"peer_id": "paris", "peer": "PARIS", "action": "added", "conflict": True},
                {"peer_id": "rome", "peer": "ROME", "action": "updated", "conflict": True},
                {"peer_id": "oslo", "peer": "OSLO", "action": "removed"},
                {"peer_id": "quito", "peer": "QUITO", "action": "removed"},
            ]
        }

    @pytest.mark.parametrize(
        ("count", "omitted"),
        [
            pytest.param(50, None, id="longest-complete-list"),
            pytest.param(51, {"members": 1}, id="one-too-many"),
            pytest.param(4000, {"members": 3950}, id="thousands"),
        ],
    )
    async def test_only_fifty_peers_are_listed_and_the_others_are_counted(
        self, count: int, omitted: dict[str, int] | None
    ) -> None:
        peers = {f"device-{number}": "ADDED" for number in range(count)}
        members = _relationship("members", {"unchanged-device": "UNCHANGED", **peers})
        subscribers = _relationship("subscribers", {"alice": "ADDED"})
        client = FakeInfrahub([_node("group", relationships=(members, subscribers))])

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        (group,) = result["nodes"]
        assert [peer["peer_id"] for peer in group["relationships"]["members"]] == list(peers)[:50]
        assert [peer["peer_id"] for peer in group["relationships"]["subscribers"]] == ["alice"]
        assert group.get("omitted_peers") == omitted

    async def test_peers_in_conflict_are_not_among_the_omitted_ones(self) -> None:
        peers = {f"device-{number}": "ADDED" for number in range(60)}
        members = _relationship("members", peers, in_conflict=("device-58", "device-59"))
        client = FakeInfrahub([_node("group", conflict=True, relationships=(members,))])

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        listed = [peer["peer_id"] for peer in result["nodes"][0]["relationships"]["members"]]
        assert listed == ["device-58", "device-59", *(f"device-{number}" for number in range(48))]
        assert result["nodes"][0]["omitted_peers"] == {"members": 10}

    async def test_conflicts_are_flagged_on_the_node_and_in_the_summary(self) -> None:
        client = FakeInfrahub([_node("a", conflict=True), _node("b")])

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert [node.get("conflict", False) for node in result["nodes"]] == [True, False]
        assert result["summary"]["conflicts"] == 1


class TestRefresh:
    @pytest.mark.parametrize(
        ("writes_during_updates", "updates", "up_to_date"),
        [(0, 1, True), (1, 2, True), (2, 3, True), (9, 3, False)],
    )
    async def test_updates_again_when_the_branch_changed_during_the_update(
        self, writes_during_updates: int, updates: int, up_to_date: bool
    ) -> None:
        client = FakeInfrahub([_node("a")], writes_during_updates=writes_during_updates)

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert client.updates == [{"branch": _BRANCH, "waits": False}] * updates
        assert result["summary"]["up_to_date"] is up_to_date
        assert ("message" in result) is not up_to_date

    @pytest.mark.parametrize("task_state", ["FAILED", "CRASHED", "CANCELLED"])
    async def test_failed_update_raises_its_reason_instead_of_the_old_diff(self, task_state: str) -> None:
        client = FakeInfrahub(
            [_node("a")],
            untracked_changes=1,
            task_state=task_state,
            task_log=("Finished in state Failed('Neo4j is out of memory')",),
        )

        with pytest.raises(ToolError, match=r"(?s)could not compute.*Neo4j is out of memory.*refresh=false"):
            await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert len(client.updates) == 1
        assert client.pages_read == 0

    async def test_failed_update_without_log_raises_its_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(infrahub_tasks, "_LOG_DELAY_SECONDS", 0)
        client = FakeInfrahub([_node("a")], task_state="CRASHED")

        with pytest.raises(ToolError, match="could not compute the diff of branch 'feature': CRASHED"):
            await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

    async def test_reads_the_stored_diff_when_the_task_of_the_update_was_deleted(self) -> None:
        client = FakeInfrahub([_node("a")], untracked_changes=1, task_state=None)

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert [node["id"] for node in result["nodes"]] == ["a"]
        assert result["summary"]["up_to_date"] is False
        assert len(client.updates) == 1

    async def test_update_longer_than_the_wait_returns_its_task(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)
        client = FakeInfrahub([_node("a")], untracked_changes=1, task_state="RUNNING")

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert result["finished"] is False
        assert result["task_id"] == "task-1"
        assert "nodes" not in result
        assert "refresh=false" in result["message"]
        assert len(client.updates) == 1
        assert client.pages_read == 0

    @pytest.mark.parametrize(
        ("read_only", "arguments"),
        [(True, {}), (False, {"refresh": False}), (False, {"offset": 1})],
        ids=["read-only-server", "refresh-false", "next-page"],
    )
    async def test_reads_the_stored_diff_without_updating_it(self, read_only: bool, arguments: dict[str, Any]) -> None:
        client = FakeInfrahub([_node("a"), _node("b")], untracked_changes=2)

        result = await get_branch_diff(ctx=_ctx(client, read_only=read_only), branch=_BRANCH, **arguments)

        assert client.updates == []
        assert result["nodes"][-1]["id"] == "b"
        assert result["summary"]["up_to_date"] is False
        assert "the latest changes are missing" in result["message"]

    async def test_missing_diff_is_not_taken_for_a_branch_without_changes(self) -> None:
        result = await get_branch_diff(ctx=_ctx(FakeInfrahub(None), read_only=True), branch=_BRANCH)

        assert result["summary"] is None
        assert "its changes are not known" in result["message"]

    async def test_branch_without_changes_has_an_empty_diff(self) -> None:
        result = await get_branch_diff(ctx=_ctx(FakeInfrahub([])), branch=_BRANCH)

        assert result["nodes"] == []
        assert result["next_offset"] is None
        assert result["summary"]["up_to_date"] is True
        assert "message" not in result


class TestInfrahubDoesNotAnswer:
    @pytest.mark.parametrize("refresh", [True, False])
    async def test_diff_that_is_not_returned_in_time_is_not_finished(
        self, monkeypatch: pytest.MonkeyPatch, *, refresh: bool
    ) -> None:
        """Infrahub does not answer while it computes the diff of the same branch for another caller."""
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)
        monkeypatch.setattr(mcp_tasks, "_LAST_ANSWER_SECONDS", 0.05)
        client = SilentInfrahub("DiffTree")

        async with asyncio.timeout(5):
            result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH, refresh=refresh)

        assert result["finished"] is False
        assert "another caller" in result["message"]
        assert client.dropped

    @pytest.mark.parametrize(
        ("unanswered", "refresh"),
        [
            pytest.param("default-branch", True, id="default-branch"),
            pytest.param("DiffUpdate", True, id="update-of-the-diff"),
            pytest.param("DiffTree", True, id="check-after-the-update"),
            pytest.param("DiffTree", False, id="page"),
        ],
    )
    async def test_pending_request_is_dropped_when_the_server_stops(self, unanswered: str, refresh: bool) -> None:
        client = SilentInfrahub(unanswered)
        ctx = _ctx(client)

        async with asyncio.timeout(5):
            call = asyncio.create_task(get_branch_diff(ctx=ctx, branch=_BRANCH, refresh=refresh))
            await client.received.wait()
            ctx.request_context.lifespan_context.stopping.set()
            with pytest.raises(ToolError, match=r"The MCP server is stopping\. Call the tool again when it is back"):
                await call

        assert client.dropped

    async def test_page_is_read_again_after_an_outage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "_RETRY_SECONDS", 0.001)
        client = FakeInfrahub([_node("a")])
        client.page_errors = [_OUTAGE, KeyError("data")]

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert result["finished"] is True
        assert [node["id"] for node in result["nodes"]] == ["a"]
        assert len(client.updates) == 1

    async def test_page_that_comes_too_late_is_not_taken_for_a_missing_diff(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)
        client = FakeInfrahub([_node("a")])
        client.page_errors = [_OUTAGE]
        ctx = _ctx(client)

        late = await get_branch_diff(ctx=ctx, branch=_BRANCH)
        called_again = await get_branch_diff(ctx=ctx, branch=_BRANCH, refresh=False)

        assert late == {
            "branch": _BRANCH,
            "finished": False,
            "message": (
                "Infrahub did not return the diff in time: it is overloaded, or it is computing this diff for "
                "another caller. "
                "Call get_branch_diff again with refresh=false and the same offset."
            ),
        }
        assert called_again["finished"] is True
        assert [node["id"] for node in called_again["nodes"]] == ["a"]
        assert len(client.updates) == 1

    async def test_page_that_waits_for_another_computation_of_the_diff_is_not_an_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Infrahub answers the query for a page only after the diffs that it is computing for other callers."""
        monkeypatch.setattr(mcp_tasks, "_MAX_OUTAGE_SECONDS", 0.0)
        client = FakeInfrahub([_node("a")])
        client.page_errors = [ServerNotResponsiveError(url="http://infrahub/graphql", timeout=60)]

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH, refresh=False)

        assert result["finished"] is False
        assert "computing this diff for another caller" in result["message"]

    async def test_outage_during_a_second_update_returns_the_diff_of_the_first_one(self) -> None:
        client = FakeInfrahub([_node("a")], writes_during_updates=1)
        client.update_errors = [None, _OUTAGE]

        result = await get_branch_diff(ctx=_ctx(client), branch=_BRANCH)

        assert [node["id"] for node in result["nodes"]] == ["a"]
        assert result["summary"]["up_to_date"] is False
        assert "the latest changes are missing" in result["message"]

    @pytest.mark.parametrize("refresh", [True, False], ids=["update-of-the-diff", "page"])
    async def test_unusable_first_answer_gives_a_readable_error(self, refresh: bool) -> None:
        client = FakeInfrahub([_node("a")])
        client.update_errors = [KeyError("data")]
        client.page_errors = [KeyError("data")]

        with pytest.raises(ToolError, match=r"Infrahub gave no usable answer \(KeyError\)"):
            await get_branch_diff(ctx=_ctx(client), branch=_BRANCH, refresh=refresh)
