"""A stand-in for the part of Infrahub that serves events, for the tests of ``infrahub_events`` and ``mcp_events``.

``FakeInfrahub`` answers the HTTP requests of the real SDK client. The GraphQL types and the
filters are those of Infrahub 1.12.7, so a query that Infrahub would refuse fails here too.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
from operator import itemgetter
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, UUID, uuid5

import httpx
from graphql import build_schema

from tests.unit.conftest import execute_document

if TYPE_CHECKING:
    from collections.abc import Callable

    from infrahub_sdk.types import HTTPMethod

ADDRESS = "http://infrahub.test"
NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
ACCOUNT_ID = str(UUID(int=0xACC))
DEVICE = "InfraDevice"
SITE = "InfraSite"
GENERIC = "InfraEndpoint"
INTERFACE = "InfraInterface"

_INTERFACE_FIELDS = """
  id: String!
  event: String!
  branch: String
  account_id: String
  occurred_at: DateTime!
  level: Int!
  primary_node: RelatedNode
  related_nodes: [RelatedNode!]!
  has_children: Boolean!
  parent_id: String
"""
_SCHEMA = build_schema(
    f"""
scalar DateTime
scalar GenericScalar
enum DiffAction {{ ADDED REMOVED UPDATED UNCHANGED }}
enum EventSortOrder {{ ASC DESC }}
type RelatedNode {{ id: String! kind: String! }}
type InfrahubMutatedAttribute {{
  name: String! action: DiffAction! value: String kind: String! value_previous: String
}}
type InfrahubMutatedRelationship {{ name: String! action: DiffAction! peer: RelatedNode! }}
interface EventNodeInterface {{ {_INTERFACE_FIELDS} }}
type NodeMutatedEvent implements EventNodeInterface {{
  {_INTERFACE_FIELDS}
  payload: GenericScalar!
  attributes: [InfrahubMutatedAttribute!]!
  relationships: [InfrahubMutatedRelationship!]!
}}
type BranchCreatedEvent implements EventNodeInterface {{ {_INTERFACE_FIELDS} created_branch: String! }}
type BranchRebasedEvent implements EventNodeInterface {{ {_INTERFACE_FIELDS} rebased_branch: String! }}
type BranchMergedEvent implements EventNodeInterface {{ {_INTERFACE_FIELDS} source_branch: String! }}
type ProposedChangeMergedEvent implements EventNodeInterface {{
  {_INTERFACE_FIELDS} merged_by_account_id: String! merged_by_account_name: String!
}}
type ProposedChangeReviewEvent implements EventNodeInterface {{
  {_INTERFACE_FIELDS} reviewer_account_id: String! reviewer_account_name: String! reviewer_decision: String!
}}
type StandardEvent implements EventNodeInterface {{ {_INTERFACE_FIELDS} payload: GenericScalar! }}
type EventNodes {{ node: EventNodeInterface }}
type Events {{ edges: [EventNodes!]! count: Int! }}
type Branch {{
  id: String! name: String! description: String origin_branch: String branched_from: String is_default: Boolean
  sync_with_git: Boolean has_schema_changes: Boolean graph_version: Int status: String
}}
type Query {{
  Branch: [Branch!]!
  InfrahubEvent(
    limit: Int event_type: [String!] primary_node__ids: [String!] related_node__ids: [String!]
    since: DateTime until: DateTime branches: [String!] order: EventSortOrder = DESC
  ): Events!
}}
"""
)
_GRAPHQL_TYPES = {
    "infrahub.node.created": "NodeMutatedEvent",
    "infrahub.node.updated": "NodeMutatedEvent",
    "infrahub.node.deleted": "NodeMutatedEvent",
    "infrahub.branch.created": "BranchCreatedEvent",
    "infrahub.branch.rebased": "BranchRebasedEvent",
    "infrahub.branch.merged": "BranchMergedEvent",
    "infrahub.proposed_change.merged": "ProposedChangeMergedEvent",
    "infrahub.proposed_change.approved": "ProposedChangeReviewEvent",
    "infrahub.proposed_change.rejected": "ProposedChangeReviewEvent",
}


def ago(seconds: float) -> datetime:
    """Return the time ``seconds`` before ``NOW``."""
    return NOW - timedelta(seconds=seconds)


def new_id(number: int) -> str:
    """Return the ID of a node, the same one for each call with this number."""
    return str(UUID(int=number))


def _schema_node(kind: str) -> dict[str, Any]:
    return {"namespace": "Infra", "name": kind.removeprefix("Infra"), "attributes": [], "relationships": []}


class FakeInfrahub:
    """Infrahub with events, a schema for each branch, and the failures that a test sets.

    Events with the same time are returned in the opposite order by each new query, because
    Infrahub does not define their order. An event with a storage time is returned from this time
    on, for a test that sets ``now``.
    """

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.now: datetime | None = None
        self.generics = {GENERIC: [DEVICE, INTERFACE]}
        self.kinds = [DEVICE, INTERFACE, SITE]
        self.branches = ["main", "feature"]
        # Variables of each query of the events, and number of each other request.
        self.queries: list[dict[str, Any]] = []
        self.requests: Counter[str] = Counter()
        self.tokens: list[str | None] = []
        self.failure: Callable[[str], httpx.Response | Exception | None] = lambda _: None

    def add(self, event_type: str, time: datetime, **fields: Any) -> str:
        """Store an event, at the time ``stored`` if it is given, and return its ID."""
        event_id = str(uuid5(NAMESPACE_URL, f"{ADDRESS}/{len(self.events)}"))
        defaults = {
            "branch": "main",
            "account_id": ACCOUNT_ID,
            "primary_node": None,
            "related_nodes": [],
            "attributes": [],
            "relationships": [],
            "stored": time,
        }
        self.events.append(
            {
                **defaults,
                "__typename": _GRAPHQL_TYPES.get(event_type, "StandardEvent"),
                "id": event_id,
                "event": event_type,
                "occurred_at": time,
                **fields,
            }
        )
        return event_id

    def add_node_event(
        self,
        time: datetime,
        *,
        kind: str = DEVICE,
        event_type: str = "infrahub.node.created",
        node_id: str = new_id(1),
        **fields: Any,
    ) -> str:
        """Store an event about a node, and return its ID."""
        return self.add(event_type, time, primary_node={"id": node_id, "kind": kind}, **fields)

    async def __call__(
        self,
        url: str,
        method: HTTPMethod,
        headers: dict[str, Any],
        timeout: int,  # noqa: ASYNC109
        payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Answer a request of the SDK."""
        path = urlsplit(url).path
        self.tokens.append(headers.get("X-INFRAHUB-KEY"))
        failure = self.failure(path)
        if isinstance(failure, Exception):
            raise failure
        request = httpx.Request(method.value, url)
        if failure is not None:
            return httpx.Response(failure.status_code, content=failure.content, request=request)
        if path.startswith("/graphql"):
            assert payload is not None
            return httpx.Response(200, json=self._graphql(payload), request=request)
        self.requests[path] += 1
        (branch,) = parse_qs(urlsplit(url).query)["branch"]
        if branch not in self.branches:
            return httpx.Response(400, json={"errors": [{"message": f"Branch: {branch} not found."}]}, request=request)
        return httpx.Response(200, json=self._schema(), request=request)

    def _schema(self) -> dict[str, Any]:
        """Return the answer of ``/api/schema``, which also has the hash that ``/api/schema/summary`` returns."""
        return {
            "main": f"hash-{sorted(self.kinds)}-{self.generics}",
            "nodes": [
                {**_schema_node(kind), "inherit_from": [name for name, kinds in self.generics.items() if kind in kinds]}
                for kind in self.kinds
            ],
            "generics": [{**_schema_node(name), "used_by": kinds} for name, kinds in self.generics.items()],
        }

    def _graphql(self, payload: dict[str, Any]) -> dict[str, Any]:
        resolvers = {"InfrahubEvent": self._resolve_events, "Branch": self._resolve_branches}
        result = execute_document(_SCHEMA, payload["query"], resolvers, variables=payload.get("variables"))
        if result.errors:
            errors = [{"message": error.message, "extensions": {"http_status": 500}} for error in result.errors]
            return {"data": None, "errors": errors}
        return {"data": result.data}

    def _resolve_branches(self, _info: Any) -> list[dict[str, Any]]:
        self.requests["branches"] += 1
        return [
            {
                "id": name,
                "name": name,
                "is_default": name == "main",
                "sync_with_git": False,
                "has_schema_changes": False,
                "branched_from": NOW.isoformat(),
                "status": "OPEN",
            }
            for name in self.branches
        ]

    def _resolve_events(self, _info: Any, *, order: str, limit: int = 10, **filters: Any) -> dict[str, Any]:
        if limit > 50:
            msg = "The parameter 'limit' can't be above 50"
            raise ValueError(msg)
        self.queries.append({"limit": limit, **filters})
        found = [
            event
            for event in self.events
            if _matches(event, filters) and (self.now is None or max(event["stored"], event["occurred_at"]) <= self.now)
        ]
        if len(self.queries) % 2:
            found.reverse()
        found.sort(key=itemgetter("occurred_at"), reverse=order == "DESC")
        return {
            "count": len(found),
            "edges": [{"node": {**event, "occurred_at": event["occurred_at"].isoformat()}} for event in found[:limit]],
        }


def _matches(event: dict[str, Any], filters: dict[str, Any]) -> bool:
    primary_node = event["primary_node"] or {}
    related_ids = {node["id"] for node in event["related_nodes"]}
    since, until = (datetime.fromisoformat(filters[name]) if name in filters else None for name in ("since", "until"))
    return (
        (since is None or event["occurred_at"] >= since)
        and (until is None or event["occurred_at"] <= until)
        and event["event"] in filters.get("event_type", [event["event"]])
        and event["branch"] in filters.get("branches", [event["branch"]])
        and primary_node.get("id") in filters.get("primary_node__ids", [primary_node.get("id")])
        and ("related_node__ids" not in filters or bool(related_ids & set(filters["related_node__ids"])))
    )
