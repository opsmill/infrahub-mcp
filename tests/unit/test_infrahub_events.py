"""Tests for the reading of Infrahub's events from a cursor, with the real SDK client and a stand-in for Infrahub."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from infrahub_sdk import Config, InfrahubClient

from infrahub_mcp.infrahub_events import (
    MAX_PAGES,
    PAGE_SIZE,
    SETTLE_TIME,
    Cursor,
    EventRead,
    StoredEvent,
    read_events,
    start_cursor,
)
from tests.unit.fake_infrahub_events import ADDRESS, DEVICE, INTERFACE, NOW, SITE, FakeInfrahub, ago

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_TICK = timedelta(microseconds=1)
_FILTERS = {"event_type": ["infrahub.node.created"]}
_MANY = 2 * PAGE_SIZE + 20


@pytest.fixture
def infrahub() -> FakeInfrahub:
    return FakeInfrahub()


def _client(infrahub: FakeInfrahub) -> InfrahubClient:
    return InfrahubClient(config=Config(address=ADDRESS, requester=infrahub))


async def _event_id(event: StoredEvent) -> str | None:  # noqa: RUF029
    return event.id


def _of_kind(kind: str) -> Callable[[StoredEvent], Awaitable[str | None]]:
    async def select(event: StoredEvent) -> str | None:  # noqa: RUF029
        return event.id if event.fields["primary_node"]["kind"] == kind else None

    return select


async def _read(infrahub: FakeInfrahub, cursor: Cursor, *, now: datetime = NOW, **options: Any) -> EventRead[str]:
    options = {"select": _event_id, **options}
    return await read_events(_client(infrahub), _FILTERS, cursor, now=now, **options)


async def _read_all(infrahub: FakeInfrahub, cursor: Cursor, **options: Any) -> tuple[list[str], list[EventRead[str]]]:
    """Read as a client does, until nothing more is ready, and return the events and each read.

    Each cursor goes through its text, as the client gives it back.
    """
    reads: list[EventRead[str]] = []
    while not reads or reads[-1].has_more:
        assert len(reads) < 200, "the reads do not end"
        read = await _read(infrahub, cursor, **options)
        decoded = Cursor.decode(read.cursor.encode())
        assert decoded is not None
        assert (decoded.time, len(decoded.seen)) >= (
            cursor.time,
            len(cursor.seen) if decoded.time == cursor.time else 0,
        )
        cursor = decoded
        reads.append(read)
    return [event for read in reads for event in read.events], reads


class TestCursor:
    @pytest.mark.parametrize("seen", [frozenset[str](), frozenset({"a", "b"})])
    def test_text_gives_the_same_cursor(self, seen: frozenset[str]) -> None:
        cursor = Cursor(time=NOW + _TICK, seen=seen)

        assert Cursor.decode(cursor.encode()) == cursor

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("", id="empty"),
            pytest.param("not a cursor!", id="not-base64"),
            pytest.param("é", id="not-ascii"),
            pytest.param("bm90IGpzb24=", id="not-json"),
            pytest.param("W10=", id="json-list"),
            pytest.param("e30=", id="without-a-time"),
            pytest.param("eyJ0aW1lIjoiMjAyNi0wMS0xMFQxMjowMDowMCJ9", id="time-without-a-zone"),
            pytest.param("eyJ2ZXJzaW9uIjoyLCJ0aW1lIjoiMjAyNi0wMS0xMFQxMjowMDowMFoifQ==", id="unknown-version"),
        ],
    )
    def test_other_text_is_not_a_cursor(self, text: str) -> None:
        assert Cursor.decode(text) is None

    async def test_starts_now(self, infrahub: FakeInfrahub) -> None:
        cursor = await start_cursor(_client(infrahub), _FILTERS, now=NOW)

        assert cursor == Cursor(time=NOW)
        assert len(infrahub.queries) == 1


class TestQuery:
    async def test_filters_are_variables_of_the_query(self, infrahub: FakeInfrahub) -> None:
        filters = {**_FILTERS, "branches": ["feature"], "primary_node__ids": ["n-1"], "related_node__ids": ["n-2"]}

        await read_events(_client(infrahub), filters, Cursor(time=ago(60)), now=NOW, select=_event_id)

        assert infrahub.queries == [
            {
                **filters,
                "since": ago(60).isoformat(),
                "until": ago(15).isoformat(),
                "limit": PAGE_SIZE,
            }
        ]

    async def test_never_asks_for_the_value_of_an_attribute(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(60), attributes=[{"name": "password", "action": "UPDATED", "value": "secret"}])
        fields: list[dict[str, Any]] = []

        async def keep(event: StoredEvent) -> bool:  # noqa: RUF029
            fields.append(event.fields)
            return True

        await _read(infrahub, Cursor(time=ago(60)), select=keep)

        assert fields[0]["attributes"] == [{"name": "password"}]


class TestOrder:
    async def test_reads_each_event_once_in_the_order_of_time(self, infrahub: FakeInfrahub) -> None:
        added = [infrahub.add_node_event(ago(3000 - number)) for number in range(_MANY)]

        events, reads = await _read_all(infrahub, Cursor(time=ago(3000)))

        assert events == added
        assert len(reads) == 1
        assert not reads[0].truncated

    async def test_moves_in_a_quiet_period(self, infrahub: FakeInfrahub) -> None:
        read = await _read(infrahub, Cursor(time=ago(60)))

        assert read == EventRead(events=[], cursor=Cursor(time=ago(15) + _TICK))

    async def test_event_just_after_the_period_is_in_the_next_read(self, infrahub: FakeInfrahub) -> None:
        last, next_one = infrahub.add_node_event(ago(15)), infrahub.add_node_event(ago(15) + _TICK)

        first = await _read(infrahub, Cursor(time=ago(60)))
        second = await _read(infrahub, first.cursor, now=NOW + timedelta(seconds=30))

        assert first.events == [last]
        assert second.events == [next_one]

    async def test_event_that_is_readable_late_is_not_lost(self, infrahub: FakeInfrahub) -> None:
        """Infrahub stores an event up to about five seconds after it happened."""
        now, step = NOW, timedelta(seconds=5)
        early = infrahub.add_node_event(NOW - timedelta(seconds=2))
        late = infrahub.events.pop()
        first = await _read(infrahub, Cursor(time=ago(30)), now=now)
        infrahub.events.append(late)

        reads = [first]
        for number in range(1, 6):
            reads.append(await _read(infrahub, reads[-1].cursor, now=now + number * step))

        assert first.events == []
        assert [event for read in reads for event in read.events] == [early]


class TestSameTime:
    @pytest.mark.parametrize("max_events", [None, 1, 2, 7, PAGE_SIZE])
    async def test_across_the_end_of_a_page(self, infrahub: FakeInfrahub, max_events: int | None) -> None:
        before = [infrahub.add_node_event(ago(3000 - number)) for number in range(PAGE_SIZE - 3)]
        same = [infrahub.add_node_event(ago(100)) for _ in range(10)]
        after = [infrahub.add_node_event(ago(90 - number)) for number in range(5)]

        events, reads = await _read_all(infrahub, Cursor(time=ago(3000)), max_events=max_events)

        assert events[: len(before)] == before
        assert sorted(events[len(before) : -len(after)]) == sorted(same)
        assert events[-len(after) :] == after
        assert all(max_events is None or len(read.events) <= max_events for read in reads)

    @pytest.mark.parametrize("max_events", [None, 1, 30])
    async def test_one_less_than_a_page(self, infrahub: FakeInfrahub, max_events: int | None) -> None:
        same = [infrahub.add_node_event(ago(100)) for _ in range(PAGE_SIZE - 1)]
        after = infrahub.add_node_event(ago(90))

        events, reads = await _read_all(infrahub, Cursor(time=ago(200)), max_events=max_events)

        assert sorted(events[:-1]) == sorted(same)
        assert events[-1] == after
        assert not any(read.truncated for read in reads)

    @pytest.mark.parametrize("count", [PAGE_SIZE, _MANY])
    @pytest.mark.parametrize("max_events", [None, 1, 30])
    async def test_page_with_one_time_is_reported(
        self, infrahub: FakeInfrahub, count: int, max_events: int | None
    ) -> None:
        """No query can return the rest of these events, so the read continues after them."""
        same = {infrahub.add_node_event(ago(100)) for _ in range(count)}
        after = infrahub.add_node_event(ago(90))

        events, reads = await _read_all(infrahub, Cursor(time=ago(200)), max_events=max_events)

        assert events[-1] == after
        assert len(events) == len(set(events)) > PAGE_SIZE
        assert set(events[:-1]) <= same
        assert any(read.truncated for read in reads)


class TestLimits:
    async def test_stops_at_max_events_in_a_page_with_other_events(self, infrahub: FakeInfrahub) -> None:
        kinds = [SITE, DEVICE, SITE, DEVICE, SITE, SITE, DEVICE, SITE, DEVICE, SITE]
        added = [infrahub.add_node_event(ago(100 - number), kind=kind) for number, kind in enumerate(kinds)]
        devices = [event for event, kind in zip(added, kinds, strict=True) if kind == DEVICE]

        events, reads = await _read_all(infrahub, Cursor(time=ago(200)), select=_of_kind(DEVICE), max_events=2)

        assert events == devices
        assert [(len(read.events), read.has_more) for read in reads] == [(2, True), (2, False)]

    async def test_has_no_more_when_only_other_events_follow(self, infrahub: FakeInfrahub) -> None:
        device = infrahub.add_node_event(ago(100))
        infrahub.add_node_event(ago(90), kind=SITE)

        read = await _read(infrahub, Cursor(time=ago(200)), select=_of_kind(DEVICE), max_events=1)

        assert read == EventRead(events=[device], cursor=Cursor(time=ago(15) + _TICK))

    async def test_continues_after_the_last_page_without_a_selected_event(self, infrahub: FakeInfrahub) -> None:
        count = MAX_PAGES * PAGE_SIZE + 10
        for number in range(count):
            infrahub.add_node_event(ago(3000 - number), kind=INTERFACE)
        device = infrahub.add_node_event(ago(20))

        first = await _read(infrahub, Cursor(time=ago(3000)), select=_of_kind(DEVICE))
        queries = len(infrahub.queries)
        second = await _read(infrahub, first.cursor, select=_of_kind(DEVICE))

        assert (first.events, first.has_more) == ([], True)
        assert queries == MAX_PAGES
        assert first.cursor.time > ago(3000 - (MAX_PAGES - 1) * PAGE_SIZE)
        assert (second.events, second.has_more) == ([device], False)


class TestStart:
    @pytest.mark.parametrize("cursor", [Cursor(time=NOW), Cursor(time=ago(15) + _TICK), Cursor(time=ago(10))], ids=str)
    async def test_does_not_query_before_the_events_are_stored(self, infrahub: FakeInfrahub, cursor: Cursor) -> None:
        infrahub.add_node_event(ago(12))

        read = await _read(infrahub, cursor)

        assert read == EventRead(events=[], cursor=cursor)
        assert infrahub.queries == []

    async def test_skips_events_older_than_the_maximum_age(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(301))
        event = infrahub.add_node_event(ago(300))

        read = await _read(infrahub, Cursor(time=ago(900)), max_age_ms=300_000)

        assert (read.events, read.truncated) == ([event], True)

    @pytest.mark.parametrize("max_age_ms", [900_000, 10**30])
    async def test_maximum_age_before_the_cursor_skips_nothing(self, infrahub: FakeInfrahub, max_age_ms: int) -> None:
        event = infrahub.add_node_event(ago(900))

        read = await _read(infrahub, Cursor(time=ago(900)), max_age_ms=max_age_ms)

        assert (read.events, read.truncated) == ([event], False)

    @pytest.mark.parametrize("max_age_ms", [0, 10_000])
    async def test_maximum_age_shorter_than_the_settle_time(self, infrahub: FakeInfrahub, max_age_ms: int) -> None:
        assert timedelta(milliseconds=max_age_ms) < SETTLE_TIME

        read = await _read(infrahub, Cursor(time=ago(60)), max_age_ms=max_age_ms)

        assert read == EventRead(events=[], cursor=Cursor(time=ago(max_age_ms / 1000)), truncated=True)

    @pytest.mark.parametrize(
        ("oldest", "truncated"),
        [
            pytest.param([ago(86_400 * 3)], False, id="older-event-is-stored"),
            pytest.param([ago(86_400)], True, id="oldest-event-is-later"),
            pytest.param([], True, id="no-event-is-stored"),
        ],
    )
    async def test_reports_that_infrahub_deleted_the_events_after_an_old_cursor(
        self, infrahub: FakeInfrahub, oldest: list[datetime], truncated: bool
    ) -> None:
        # Any event tells how far back Infrahub keeps them, whatever its type.
        for time in oldest:
            infrahub.add("infrahub.branch.created", time, created_branch="feature")
        event = infrahub.add_node_event(ago(60))

        read = await _read(infrahub, Cursor(time=ago(86_400 * 2)))

        assert (read.events, read.truncated) == ([event], truncated)

    async def test_does_not_check_the_oldest_event_for_a_recent_cursor(self, infrahub: FakeInfrahub) -> None:
        read = await _read(infrahub, Cursor(time=ago(3600)))

        assert not read.truncated
        assert len(infrahub.queries) == 1
