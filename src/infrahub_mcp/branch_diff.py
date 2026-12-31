"""The diff of a branch: ask Infrahub to compute it, then read it one page at a time.

Infrahub stores the diff between a branch and the default branch. ``DiffUpdate`` adds
the changes made since the last computation, in an Infrahub task. ``DiffTree`` reads
the stored diff, which can be out of date.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from operator import itemgetter
from typing import TYPE_CHECKING, Any

from infrahub_sdk.exceptions import ServerNotResponsiveError

from infrahub_mcp.infrahub_tasks import COMPLETED, TaskState, follow_task

if TYPE_CHECKING:
    from infrahub_sdk.client import InfrahubClient

    from infrahub_mcp.mcp_tasks import Wait

# Claude Code saves a longer result to a file instead of reading it.
_MAX_PAGE_CHARACTERS = 40_000
_MAX_VALUE_LENGTH = 500
# A page cannot be shorter than one node, and a group can have thousands of changed members.
_MAX_PEERS = 50
# Changes made while Infrahub computes the diff are missing from it.
_MAX_UPDATES = 3

_VALUE = "HAS_VALUE"
_UNCHANGED = "UNCHANGED"
_NULL = "NULL"
# Infrahub derives these from the other attributes of the node.
_DERIVED_ATTRIBUTES = frozenset({"display_label", "human_friendly_id"})

_DIFF_UPDATE_MUTATION = """
mutation UpdateBranchDiff($branch: String!) {
  DiffUpdate(data: { branch: $branch }, wait_until_completion: false) { ok task { id } }
}
"""

_DIFF_PENDING_QUERY = """
query BranchDiffPending($branch: String) {
  DiffTree(branch: $branch, limit: 1, include_parents: false) { num_untracked_diff_changes }
}
"""

_DIFF_PAGE_QUERY = """
query BranchDiffPage($branch: String, $limit: Int, $offset: Int, $filters: DiffTreeQueryFilters) {
  DiffTree(branch: $branch, limit: $limit, offset: $offset, include_parents: false, filters: $filters) {
    to_time num_added num_updated num_removed num_conflicts num_untracked_diff_changes
    nodes {
      uuid kind label status contains_conflict
      attributes {
        name status contains_conflict
        properties { property_type status previous_value new_value }
      }
      relationships {
        name status
        elements { status peer_id peer_label contains_conflict }
      }
    }
  }
}
"""


class DiffNotReadError(Exception):
    """Infrahub did not return the diff in time."""


@dataclass(frozen=True)
class DiffPage:
    """One page of the diff that Infrahub has stored for a branch."""

    summary: dict[str, Any]
    nodes: list[dict[str, Any]]
    next_offset: int | None


async def update_diff(wait: Wait, client: InfrahubClient, branch: str) -> TaskState | None:
    """Ask Infrahub to compute the diff of ``branch`` until it includes every change made on it.

    Returns the last task that computed the diff: still running when ``wait`` is over,
    or in a failed state when Infrahub could not compute the diff.
    """
    task: TaskState | None = None
    for _ in range(_MAX_UPDATES):
        data = await wait.query(client, _DIFF_UPDATE_MUTATION, {"branch": branch})
        if data is None:
            break
        task = await follow_task(wait, client, data["DiffUpdate"]["task"]["id"])
        if task is None or task.state != COMPLETED:
            break
        pending = await wait.query(client, _DIFF_PENDING_QUERY, {"branch": branch})
        if not pending or not pending["DiffTree"] or not pending["DiffTree"]["num_untracked_diff_changes"]:
            break
    return task


def _value(raw: str | None) -> str | None:
    if raw is None or raw == _NULL:
        return None
    return raw if len(raw) <= _MAX_VALUE_LENGTH else f"{raw[:_MAX_VALUE_LENGTH]}… ({len(raw)} characters)"


def _attribute_change(attribute: dict[str, Any]) -> dict[str, Any]:
    """Return the old and new value of an attribute, or the names of its other changed properties."""
    changed = [item for item in attribute["properties"] if item["status"] != _UNCHANGED]
    change: dict[str, Any] = {}
    for item in changed:
        if item["property_type"] == _VALUE:
            change = {"old": _value(item["previous_value"]), "new": _value(item["new_value"])}
    if not change:
        change = {"changed_properties": [item["property_type"] for item in changed]}
    if attribute["contains_conflict"]:
        change["conflict"] = True
    return change


def _peer_change(element: dict[str, Any]) -> dict[str, Any]:
    change = {"peer_id": element["peer_id"], "peer": element["peer_label"], "action": element["status"].lower()}
    return change | {"conflict": True} if element["contains_conflict"] else change


def _peer_changes(elements: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the changed peers of a relationship, with the peers in conflict first."""
    peers = [_peer_change(element) for element in elements if element["status"] != _UNCHANGED]
    return sorted(peers, key=lambda peer: "conflict" not in peer)


def _node_change(node: dict[str, Any]) -> dict[str, Any]:
    """Return the changes of one node, in a shorter form than the GraphQL one."""
    change: dict[str, Any] = {
        "id": node["uuid"],
        "kind": node["kind"],
        "label": node["label"],
        "action": node["status"].lower(),
    }
    if node["contains_conflict"]:
        change["conflict"] = True
    attributes = {
        attribute["name"]: _attribute_change(attribute)
        for attribute in node["attributes"]
        if attribute["status"] != _UNCHANGED and attribute["name"] not in _DERIVED_ATTRIBUTES
    }
    if attributes:
        change["attributes"] = attributes
    relationships = {
        relationship["name"]: _peer_changes(relationship["elements"])
        for relationship in node["relationships"]
        if relationship["status"] != _UNCHANGED
    }
    if relationships:
        change["relationships"] = {name: peers[:_MAX_PEERS] for name, peers in relationships.items()}
    if omitted := {name: len(peers) - _MAX_PEERS for name, peers in relationships.items() if len(peers) > _MAX_PEERS}:
        change["omitted_peers"] = omitted
    return change


async def read_page(wait: Wait, client: InfrahubClient, branch: str, limit: int, offset: int) -> DiffPage | None:
    """Return the changed nodes of one page, which is shorter than ``limit`` when the changes are long.

    Returns ``None`` when Infrahub has no diff for the branch, or no node after ``offset``.

    Raises:
        DiffNotReadError: When Infrahub does not answer in time.
    """
    variables = {
        "branch": branch,
        "limit": limit + 1,
        "offset": offset,
        "filters": {"status": {"excludes": [_UNCHANGED]}},
    }
    try:
        data = await wait.query_until_answer(client, _DIFF_PAGE_QUERY, variables)
    except ServerNotResponsiveError as exc:
        # Infrahub does not answer this query while it computes the same diff for another caller.
        raise DiffNotReadError from exc
    if data is None:
        raise DiffNotReadError
    tree = data["DiffTree"]
    if tree is None:
        return None
    # Infrahub orders the pages by node ID, but not the nodes within a page.
    changed: list[dict[str, Any]] = tree["nodes"]
    changed.sort(key=itemgetter("uuid"))
    page: list[dict[str, Any]] = []
    size = 0
    for node in changed[:limit]:
        change = _node_change(node)
        size += len(json.dumps(change, ensure_ascii=False))
        if page and size > _MAX_PAGE_CHARACTERS:
            break
        page.append(change)
    return DiffPage(
        summary={
            "added": tree["num_added"],
            "updated": tree["num_updated"],
            "removed": tree["num_removed"],
            "conflicts": tree["num_conflicts"],
            "computed_at": tree["to_time"],
            "up_to_date": not tree["num_untracked_diff_changes"],
        },
        nodes=page,
        next_offset=offset + len(page) if len(page) < len(changed) else None,
    )
