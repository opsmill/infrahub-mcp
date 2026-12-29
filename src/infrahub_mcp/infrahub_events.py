"""Infrahub events: read what Infrahub stores about each change, from a position that the caller keeps.

Infrahub records an event for each change (``InfrahubEvent`` in GraphQL), such as a node that was
created or a proposed change that was merged, and deletes it after some days. This module reads the
events in the order in which they happened. ``Cursor`` is the position between two reads.

Three properties of Infrahub decide how it reads them:

- Infrahub stores an event up to about five seconds after it happened, so a later event can be
  readable before an earlier one. The events of the last ``SETTLE_TIME`` are left for the next read.
- Several events can have the same time, and Infrahub does not always return them in the same order.
  A cursor is therefore a time and the IDs of the events of that time that were already handled.
- One query returns at most 50 events, sorted by time.
"""

from __future__ import annotations

from base64 import b64decode, urlsafe_b64encode
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict

from infrahub_mcp.infrahub_tasks import edges

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from infrahub_sdk.client import InfrahubClient

SETTLE_TIME = timedelta(seconds=15)
# The most that Infrahub returns in one query.
PAGE_SIZE = 50
# Limits the work of one read. The next read continues from its cursor.
MAX_PAGES = 10
# A cursor of a client that reads regularly is newer than this, and Infrahub keeps its events for days.
_CHECK_RETENTION_AFTER = timedelta(hours=1)
# When more than a page of events have the same time, their order can change from one page to the next, so that
# no page has one of them. Reading them again with another page size finds it. If the last size does not, the
# read says that an event may be missing.
_SAME_TIME_PAGE_SIZES = range(PAGE_SIZE, 20, -3)
_TICK = timedelta(microseconds=1)

# Never the value of an attribute: Infrahub does not check here that the account can view the node.
_EVENTS_QUERY = """
query Events(
  $event_type: [String!]
  $branches: [String!]
  $primary_node__ids: [String!]
  $related_node__ids: [String!]
  $since: DateTime
  $until: DateTime
  $limit: Int
  $offset: Int
) {
  InfrahubEvent(
    event_type: $event_type
    branches: $branches
    primary_node__ids: $primary_node__ids
    related_node__ids: $related_node__ids
    since: $since
    until: $until
    order: ASC
    limit: $limit
    offset: $offset
  ) {
    count
    edges {
      node {
        id
        occurred_at
        branch
        account_id
        primary_node { id kind }
        ... on NodeMutatedEvent { attributes { name } relationships { name } }
        ... on BranchCreatedEvent { branch_name: created_branch }
        ... on BranchRebasedEvent { branch_name: rebased_branch }
        ... on BranchMergedEvent { branch_name: source_branch }
        ... on ProposedChangeMergedEvent { account_name: merged_by_account_name }
        ... on ProposedChangeReviewEvent { account_name: reviewer_account_name }
        ... on StandardEvent { related_nodes { id kind } }
      }
    }
  }
}
"""
_COUNT_QUERY = """
query StoredEvents($until: DateTime) {
  InfrahubEvent(until: $until) { count }
}
"""

# Values of the arguments of ``InfrahubEvent`` that select events: ``event_type``, ``branches``,
# ``primary_node__ids`` and ``related_node__ids``.
type EventFilters = dict[str, list[str]]


class Cursor(BaseModel):
    """Position in the events: all those before ``time`` were handled, and those at ``time`` that ``seen`` names."""

    model_config = ConfigDict(frozen=True)

    version: Literal[1] = 1
    time: AwareDatetime
    seen: frozenset[str] = frozenset()

    def encode(self) -> str:
        """Return the cursor as a text that a client gives back unchanged."""
        return urlsafe_b64encode(self.model_dump_json().encode()).decode()

    @classmethod
    def decode(cls, text: str) -> Cursor | None:
        """Return the cursor of ``text``, or ``None`` when ``encode`` of this version did not write it."""
        try:
            return cls.model_validate_json(b64decode(text, altchars=b"-_", validate=True))
        except ValueError:
            return None

    def after(self, event: StoredEvent) -> Cursor:
        """Return the position once ``event``, the next one in the order of time, was handled."""
        seen = self.seen if event.time == self.time else frozenset[str]()
        return Cursor(time=event.time, seen=seen | {event.id})


@dataclass(frozen=True)
class StoredEvent:
    """One event of Infrahub, with the fields that Infrahub returned for it."""

    id: str
    time: datetime
    fields: dict[str, Any]


@dataclass(frozen=True)
class EventRead[T]:
    """The selected events of one read, and the position after them.

    ``has_more`` tells that the next read can start at once. ``truncated`` tells that events
    between the previous position and this one may be missing.
    """

    events: list[T]
    cursor: Cursor
    has_more: bool = False
    truncated: bool = False


@dataclass(frozen=True)
class _Page:
    events: list[StoredEvent]
    after: Cursor
    is_last: bool = False
    is_complete: bool = True


async def _query(  # noqa: PLR0913  # pylint: disable=too-many-arguments
    client: InfrahubClient,
    filters: EventFilters,
    *,
    since: datetime,
    until: datetime,
    limit: int = PAGE_SIZE,
    offset: int = 0,
) -> tuple[list[StoredEvent], int]:
    """Return one page of the events from ``since`` to ``until``, both included, and the number of all of them."""
    period = {"since": since.isoformat(), "until": until.isoformat()}
    data = await client.execute_graphql(
        query=_EVENTS_QUERY, variables={**filters, **period, "limit": limit, "offset": offset}
    )
    events = [
        StoredEvent(id=node["id"], time=datetime.fromisoformat(node["occurred_at"]), fields=node)
        for node in edges(data, "InfrahubEvent")
    ]
    return events, data["InfrahubEvent"]["count"]


async def _read_same_time(
    client: InfrahubClient, filters: EventFilters, time: datetime
) -> tuple[list[StoredEvent], bool]:
    """Return all the events of ``time``, which are more than a page, and whether none is missing."""
    found: dict[str, StoredEvent] = {}
    for limit in _SAME_TIME_PAGE_SIZES:
        offset, count = 0, 1
        while offset < count:
            events, count = await _query(client, filters, since=time, until=time, limit=limit, offset=offset)
            found |= {event.id: event for event in events}
            offset += limit
        if len(found) >= count:
            return list(found.values()), True
    return list(found.values()), False


async def _next_page(client: InfrahubClient, filters: EventFilters, cursor: Cursor, until: datetime) -> _Page:
    """Read the next events after ``cursor``.

    The position after them is always later than ``cursor``, so the caller cannot read the same page for ever.
    """
    events, _ = await _query(client, filters, since=cursor.time, until=until)
    if len(events) < PAGE_SIZE:
        return _Page(events=events, after=Cursor(time=until + _TICK), is_last=True)
    last = events[-1].time
    if last > cursor.time:
        # More events can have the time of the last one, so the next page starts at that time again.
        return _Page(events=events, after=Cursor(time=last, seen=frozenset(e.id for e in events if e.time == last)))
    events, is_complete = await _read_same_time(client, filters, cursor.time)
    return _Page(events=events, after=Cursor(time=cursor.time + _TICK), is_complete=is_complete)


async def _stores_events_until(client: InfrahubClient, time: datetime) -> bool:
    data = await client.execute_graphql(query=_COUNT_QUERY, variables={"until": time.isoformat()})
    return data["InfrahubEvent"]["count"] > 0


async def start_cursor(client: InfrahubClient, filters: EventFilters, *, now: datetime) -> Cursor:
    """Return the position at ``now``, for a caller that wants only the events from now on.

    The query returns nothing useful, but it fails when Infrahub cannot answer it, for example
    because its version is too old. On a later read, that failure would look like an outage.
    """
    await _query(client, filters, since=now, until=now)
    return Cursor(time=now)


async def read_events[T](  # noqa: PLR0913  # pylint: disable=too-many-arguments
    client: InfrahubClient,
    filters: EventFilters,
    cursor: Cursor,
    *,
    now: datetime,
    select: Callable[[StoredEvent], Awaitable[T | None]],
    max_age_ms: int | None = None,
    max_events: int | None = None,
) -> EventRead[T]:
    """Read the events after ``cursor`` that match ``filters``, and keep those that ``select`` does not refuse.

    ``select`` returns ``None`` for an event that the caller does not want. The read stops at
    ``max_events`` selected events, or after ``MAX_PAGES`` pages, and the next one continues there.
    Events older than ``max_age_ms`` milliseconds are skipped.
    """
    until = now - SETTLE_TIME
    truncated = False
    age = now - cursor.time
    # A ``timedelta`` cannot hold every number that a client can send, so the ages are compared as numbers.
    if max_age_ms is not None and age / timedelta(milliseconds=1) > max_age_ms:
        cursor, truncated = Cursor(time=now - timedelta(milliseconds=max_age_ms)), True
    elif age > _CHECK_RETENTION_AFTER:
        # Infrahub deletes its oldest events first. When none is as old as the cursor, later ones may be gone too.
        truncated = not await _stores_events_until(client, cursor.time)

    selected: list[T] = []
    for _ in range(MAX_PAGES):
        # Also true just after the first read: a query up to ``until`` would then move the cursor backwards.
        if cursor.time > until:
            return EventRead(events=selected, cursor=cursor, truncated=truncated)
        page = await _next_page(client, filters, cursor, until)
        truncated = truncated or not page.is_complete
        for event in page.events:
            if event.time == cursor.time and event.id in cursor.seen:
                continue
            if (item := await select(event)) is not None:
                if len(selected) == max_events:
                    return EventRead(events=selected, cursor=cursor, has_more=True, truncated=truncated)
                selected.append(item)
            cursor = cursor.after(event)
        cursor = page.after
        if page.is_last:
            return EventRead(events=selected, cursor=cursor, truncated=truncated)
    return EventRead(events=selected, cursor=cursor, has_more=True, truncated=truncated)
