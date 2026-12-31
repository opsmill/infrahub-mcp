"""Infrahub events: read what Infrahub stores about each change, from a position that the caller keeps.

Infrahub records an event for each change (``InfrahubEvent`` in GraphQL), such as a node that was
created or a proposed change that was merged, and deletes it after some days. This module reads them
in the order in which they happened. ``Cursor`` is the position between two polls.

Infrahub does not store the events in this order. It stores most of them within five seconds. After a
merge of 3000 nodes, it stored the last ones 24 seconds after they happened (measured on 1.12.7), and
it needs longer when its task manager was stopped. An event can therefore appear before the position
of a caller. Two rules find it without a delay for the other events:

- A read returns all the events that Infrahub has stored.
- The next read starts again at the first time that was less than ``LATE_EVENTS`` ago when this one
  passed it. The cursor names the events from this time on that the caller already has.

A read can take several polls, because each poll has a limit. The cursor then also says where the
next poll continues.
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

# An event that Infrahub stores later than this after it happened can be missed.
LATE_EVENTS = timedelta(minutes=2)
# The most that Infrahub returns in one query.
PAGE_SIZE = 50
# Limits the work of one poll. The next poll continues from its cursor.
MAX_PAGES = 10
# Limits the length of a cursor.
MAX_SEEN = 1000
# This part of the ID of an event has 48 random bits, which is enough to recognize it in a cursor.
_SHORT_ID = slice(13)
# A cursor of a client that reads regularly is newer than this, and Infrahub keeps its events for days.
_CHECK_RETENTION_AFTER = timedelta(hours=1)
_TICK = timedelta(microseconds=1)

# Never the value of an attribute: Infrahub does not check here that the account can view the node.
_EVENTS_QUERY = """
query Events(
  $event_type: [String!]
  $branches: [String!]
  $primary_node__ids: [String!]
  $related_node__ids: [String!]
  $since: DateTime
  $limit: Int
) {
  InfrahubEvent(
    event_type: $event_type
    branches: $branches
    primary_node__ids: $primary_node__ids
    related_node__ids: $related_node__ids
    since: $since
    order: ASC
    limit: $limit
  ) {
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
    """Position of a caller in the events."""

    model_config = ConfigDict(frozen=True, ser_json_temporal="seconds")

    version: Literal[1] = 1
    # Start of the next read.
    time: AwareDatetime
    # Everything that Infrahub had stored up to here was read.
    read_until: AwareDatetime
    # Where the next poll continues a read that is not finished.
    position: AwareDatetime | None = None
    # Start of the ID, and time, of each event that the next polls find again and that the caller must not get again.
    seen: dict[str, AwareDatetime] = {}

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


@dataclass(frozen=True)
class StoredEvent:
    """One event of Infrahub, with the fields that Infrahub returned for it."""

    id: str
    time: datetime
    fields: dict[str, Any]


class UnreadableEventError(Exception):
    """An event does not have the fields that the caller needs."""


@dataclass(frozen=True)
class EventRead[T]:
    """The selected events of one poll, and the position after them.

    ``truncated`` tells that events between the previous position and this one may be missing.
    """

    events: list[T]
    cursor: Cursor
    truncated: bool = False

    @property
    def has_more(self) -> bool:
        """Return whether the read is not finished, so that the next poll can start at once."""
        return self.cursor.position is not None


async def _query(client: InfrahubClient, filters: EventFilters, *, since: datetime) -> list[StoredEvent]:
    """Return the first page of the events from ``since``, included, to the current time of Infrahub."""
    data = await client.execute_graphql(
        query=_EVENTS_QUERY, variables={**filters, "since": since.isoformat(), "limit": PAGE_SIZE}
    )
    return [
        StoredEvent(id=node["id"], time=datetime.fromisoformat(node["occurred_at"]), fields=node)
        for node in edges(data, "InfrahubEvent")
    ]


async def _stores_events_until(client: InfrahubClient, time: datetime) -> bool:
    data = await client.execute_graphql(query=_COUNT_QUERY, variables={"until": time.isoformat()})
    return data["InfrahubEvent"]["count"] > 0


async def start_cursor(client: InfrahubClient, filters: EventFilters, *, now: datetime) -> Cursor:
    """Return the position at ``now``, for a caller that wants only the events from now on.

    The query returns nothing useful, but it fails when Infrahub cannot answer it, for example
    because its version is too old. On a later poll, that failure would look like an outage.
    """
    await _query(client, filters, since=now)
    return Cursor(time=now, read_until=now)


async def _start_poll(
    client: InfrahubClient, cursor: Cursor, *, now: datetime, max_age_ms: int | None
) -> tuple[datetime, datetime, bool]:
    """Return the start of the next read, the position of this poll, and whether it misses events."""
    time, position = cursor.time, cursor.position or cursor.time
    if position <= time:
        # Each event before ``position`` was more than ``LATE_EVENTS`` old when this read passed it, so Infrahub had
        # stored it, or it was older than ``max_age_ms``. This is not certain once ``position`` is after ``time``:
        # ``time`` then stays until the read ends.
        time = max(time, now - LATE_EVENTS)
    # A ``timedelta`` cannot hold every number that a client can send, so the ages are compared as numbers.
    if max_age_ms is not None and (now - min(time, position)) / timedelta(milliseconds=1) > max_age_ms:
        oldest = now - timedelta(milliseconds=max_age_ms)
        # The next read starts at ``oldest`` or later too, or it would return the events that this poll leaves out.
        time, position = max(time, oldest), max(position, oldest)
        if oldest > cursor.read_until:
            return time, position, True
    # Infrahub deletes its oldest events first. When none is as old as the cursor, later ones may be gone too.
    is_old = now - cursor.read_until > _CHECK_RETENTION_AFTER
    return time, position, is_old and not await _stores_events_until(client, cursor.read_until)


def _after_page(events: list[StoredEvent], position: datetime) -> tuple[datetime | None, bool]:
    """Return the position of the next page, or ``None`` after the last page, and whether it misses events."""
    if len(events) < PAGE_SIZE:
        return None, False
    last = events[-1].time
    if last > position:
        # More events can have the time of the last one, so the next page starts with this time.
        return last, False
    # Infrahub gives each event its own time in microseconds, so a page of events with one time is not expected.
    # Their order is not fixed, so ``offset`` could return some of them twice and others never.
    return position + _TICK, True


def _end_poll(
    cursor: Cursor, seen: dict[str, datetime], *, time: datetime, position: datetime | None, now: datetime
) -> tuple[Cursor, bool]:
    """Return the cursor after a poll, and whether the next one misses events because ``seen`` was too long."""
    start = min(time, position or time)
    kept = sorted((event_time, short_id) for short_id, event_time in seen.items() if event_time >= start)
    if is_too_long := len(kept) > MAX_SEEN:
        # The next polls start after the events that are no longer named, or the caller would get them again.
        after_removed = kept[-MAX_SEEN - 1][0] + _TICK
        time = max(time, after_removed)
        position = position and max(position, after_removed)
    next_cursor = Cursor(
        time=time,
        read_until=max(cursor.read_until, position or now),
        position=position,
        seen={short_id: event_time for event_time, short_id in kept[-MAX_SEEN:]},
    )
    return next_cursor, is_too_long


async def read_events[T](  # noqa: PLR0913  # pylint: disable=too-many-arguments,too-many-locals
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

    ``select`` returns ``None`` for an event that the caller does not want, and raises
    ``UnreadableEventError`` for one that it cannot use. The poll stops at ``max_events`` selected
    events, or after ``MAX_PAGES`` pages. It skips the events that are older than ``max_age_ms``
    milliseconds, and no later poll returns them.
    """
    time, position, truncated = await _start_poll(client, cursor, now=now, max_age_ms=max_age_ms)
    seen = dict(cursor.seen)
    selected: list[T] = []

    def end(position: datetime | None) -> EventRead[T]:
        next_cursor, is_cut = _end_poll(cursor, seen, time=time, position=position, now=now)
        return EventRead(events=selected, cursor=next_cursor, truncated=truncated or is_cut)

    for _ in range(MAX_PAGES):
        events = await _query(client, filters, since=position)
        for event in events:
            if event.id[_SHORT_ID] in seen:
                continue
            try:
                item = await select(event)
            except UnreadableEventError:
                truncated = True
            else:
                if item is None:
                    continue
                if len(selected) == max_events:
                    return end(event.time)
                selected.append(item)
            seen[event.id[_SHORT_ID]] = event.time
        next_position, misses_events = _after_page(events, position)
        truncated = truncated or misses_events
        if next_position is None:
            return end(None)
        position = next_position
    return end(position)
