"""Tests for the reading of Infrahub's events from a cursor, with the real SDK client and a stand-in for Infrahub."""

from __future__ import annotations

from datetime import datetime, timedelta
from random import Random
from typing import TYPE_CHECKING, Any

import pytest
from infrahub_sdk import Config, InfrahubClient

from infrahub_mcp.infrahub_events import (
    LATE_EVENTS,
    MAX_PAGES,
    MAX_SEEN,
    PAGE_SIZE,
    Cursor,
    EventRead,
    StoredEvent,
    UnreadableEventError,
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


def _from(time: datetime) -> Cursor:
    """Return the cursor of a caller that has every event before ``time``."""
    return Cursor(time=time, read_until=time)


async def _event_id(event: StoredEvent) -> str | None:  # noqa: RUF029
    return event.id


def _of_kind(kind: str) -> Callable[[StoredEvent], Awaitable[str | None]]:
    async def select(event: StoredEvent) -> str | None:  # noqa: RUF029
        return event.id if event.fields["primary_node"]["kind"] == kind else None

    return select


async def _read(infrahub: FakeInfrahub, cursor: Cursor, *, now: datetime = NOW, **options: Any) -> EventRead[str]:
    options = {"select": _event_id, **options}
    infrahub.now = now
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
        assert decoded == read.cursor
        cursor = decoded
        reads.append(read)
    return [event for read in reads for event in read.events], reads


class TestCursor:
    @pytest.mark.parametrize("position", [None, ago(3)])
    @pytest.mark.parametrize("seen", [{}, {"a": NOW - _TICK, "b": ago(1.234567)}])
    def test_text_gives_the_same_cursor(self, position: datetime | None, seen: dict[str, datetime]) -> None:
        cursor = Cursor(time=ago(120), read_until=NOW + _TICK, position=position, seen=seen)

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
            pytest.param(
                "eyJ0aW1lIjoiMjAyNi0wMS0xMFQxMjowMDowMCIsInJlYWRfdW50aWwiOiIyMDI2LTAxLTEwVDEyOjAwOjAwIn0=",
                id="time-without-a-zone",
            ),
            pytest.param(
                "eyJ2ZXJzaW9uIjoyLCJ0aW1lIjoxNzY4MDQ2NDAwLCJyZWFkX3VudGlsIjoxNzY4MDQ2NDAwfQ==", id="unknown-version"
            ),
        ],
    )
    def test_other_text_is_not_a_cursor(self, text: str) -> None:
        assert Cursor.decode(text) is None

    async def test_starts_now(self, infrahub: FakeInfrahub) -> None:
        cursor = await start_cursor(_client(infrahub), _FILTERS, now=NOW)

        assert cursor == _from(NOW)
        assert len(infrahub.queries) == 1


class TestQuery:
    async def test_filters_are_variables_of_the_query(self, infrahub: FakeInfrahub) -> None:
        filters = {**_FILTERS, "branches": ["feature"], "primary_node__ids": ["n-1"], "related_node__ids": ["n-2"]}

        await read_events(_client(infrahub), filters, _from(ago(60)), now=NOW, select=_event_id)

        assert infrahub.queries == [{**filters, "since": ago(60).isoformat(), "limit": PAGE_SIZE}]

    async def test_never_asks_for_the_value_of_an_attribute(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(60), attributes=[{"name": "password", "action": "UPDATED", "value": "secret"}])
        fields: list[dict[str, Any]] = []

        async def keep(event: StoredEvent) -> bool:  # noqa: RUF029
            fields.append(event.fields)
            return True

        await _read(infrahub, _from(ago(60)), select=keep)

        assert fields[0]["attributes"] == [{"name": "password"}]


class TestOrder:
    async def test_reads_each_event_once_in_the_order_of_time(self, infrahub: FakeInfrahub) -> None:
        added = [infrahub.add_node_event(ago(3000 - number)) for number in range(_MANY)]

        events, reads = await _read_all(infrahub, _from(ago(3000)))

        assert events == added
        assert len(reads) == 1
        assert not reads[0].truncated

    async def test_returns_an_event_as_soon_as_it_is_stored(self, infrahub: FakeInfrahub) -> None:
        event = infrahub.add_node_event(NOW)

        read = await _read(infrahub, _from(ago(60)))

        assert read.events == [event]
        assert (read.cursor.time, read.cursor.read_until, read.has_more) == (ago(60), NOW, False)

    async def test_sends_one_query_in_a_quiet_period(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(1))
        cursor = _from(ago(60))
        for poll in range(1, 10):
            cursor = (await _read(infrahub, cursor, now=NOW + poll * timedelta(seconds=30))).cursor

            assert len(infrahub.queries) == poll
        assert cursor == Cursor(time=cursor.read_until - LATE_EVENTS, read_until=NOW + timedelta(seconds=270))


class TestLateEvent:
    """Infrahub can store an event up to two minutes after it happened, and later events before it."""

    @pytest.mark.parametrize("delay", [1, 31, 119, 120])
    @pytest.mark.parametrize("max_events", [None, 1])
    async def test_is_returned_once_after_it_is_stored(
        self, infrahub: FakeInfrahub, delay: int, max_events: int | None
    ) -> None:
        late = infrahub.add_node_event(NOW, stored=NOW + timedelta(seconds=delay))
        others = [infrahub.add_node_event(NOW + number * timedelta(seconds=10)) for number in range(1, 20)]
        cursor = _from(ago(5))
        found_at: dict[str, float] = {}
        for seconds in range(0, 400, 30):
            now, has_more = NOW + timedelta(seconds=seconds), True
            while has_more:
                read = await _read(infrahub, cursor, now=now, max_events=max_events)
                assert not found_at.keys() & set(read.events)
                assert not read.truncated
                found_at |= dict.fromkeys(read.events, seconds)
                cursor, has_more = read.cursor, read.has_more

        assert found_at.keys() == {late, *others}
        assert delay <= found_at[late] < delay + 30

    async def test_from_before_the_subscription_is_not_returned(self, infrahub: FakeInfrahub) -> None:
        cursor = await start_cursor(_client(infrahub), _FILTERS, now=NOW)
        infrahub.add_node_event(NOW - _TICK, stored=NOW + timedelta(seconds=10))
        event = infrahub.add_node_event(NOW, stored=NOW + timedelta(seconds=10))

        read = await _read(infrahub, cursor, now=NOW + timedelta(seconds=30))

        assert read.events == [event]

    async def test_is_returned_when_the_read_ends_long_after_its_start(self, infrahub: FakeInfrahub) -> None:
        """The read passed the time of the event before Infrahub stored it, and ends more than two minutes after it."""
        late = infrahub.add_node_event(NOW, stored=NOW + timedelta(seconds=119))
        others = [infrahub.add_node_event(NOW + number * _TICK) for number in range(1, 4)]
        first = await _read(infrahub, _from(ago(5)), now=NOW + timedelta(seconds=118), max_events=2)
        second = await _read(infrahub, first.cursor, now=NOW + timedelta(seconds=125), max_events=2)
        third = await _read(infrahub, second.cursor, now=NOW + timedelta(seconds=155))

        assert (first.events, first.has_more) == (others[:2], True)
        assert (second.events, second.has_more) == (others[2:], False)
        assert third.events == [late]

    async def test_long_read_does_not_make_the_next_one_long(self, infrahub: FakeInfrahub) -> None:
        """The next read leaves out the events that were more than two minutes old when this read passed them."""
        for number in range(2 * MAX_PAGES * PAGE_SIZE):
            infrahub.add_node_event(ago(3000 - number))
        cursor, polls = _from(ago(3000)), 0
        while not polls or cursor.position is not None:
            now = NOW + polls * timedelta(seconds=100)
            cursor = (await _read(infrahub, cursor, now=now)).cursor
            polls += 1

        assert polls == 3
        assert cursor == Cursor(time=now - LATE_EVENTS, read_until=now)

    @pytest.mark.parametrize(("max_events", "seed"), [(None, 0), (None, 1), (50, 2), (50, 3), (7, 4), (7, 5), (1, 6)])
    async def test_random_changes(self, infrahub: FakeInfrahub, max_events: int | None, seed: int) -> None:
        """Each event is returned once, whatever its delay, the time of the polls and the replica that answers."""
        random = Random(seed)
        # Each event happens in one of two bursts, or at any time from two minutes before the subscription.
        seconds = [random.uniform(burst, burst + 3) for burst in (60, 500) for _ in range(600)]
        seconds += [random.uniform(-120, 900) for _ in range(100)]
        # Whole milliseconds, so that some of them have the same time.
        times = [NOW + timedelta(milliseconds=round(1000 * number)) for number in seconds]
        devices = {}
        for time in times:
            kind = random.choices([DEVICE, SITE], [9, 1])[0]
            event_id = infrahub.add_node_event(time, kind=kind, stored=time + timedelta(seconds=random.uniform(0, 119)))
            if kind == DEVICE:
                devices[event_id] = time

        def clock_of_a_replica(now: datetime) -> datetime:
            # A clock that is ahead of Infrahub's would shorten the two minutes.
            return now - timedelta(seconds=random.choice([0, 2, 5]))

        client = _client(infrahub)
        now, end = NOW, max(times) + LATE_EVENTS
        cursor = start = await start_cursor(client, _FILTERS, now=clock_of_a_replica(now))
        events: list[str] = []
        polls_in_a_row = 0
        while not events or polls_in_a_row or now < end:
            now += timedelta(seconds=random.uniform(0, 0.5) if polls_in_a_row else random.choice([1, 30, 30, 60, 300]))
            infrahub.now = now
            read = await read_events(
                client,
                _FILTERS,
                cursor,
                now=clock_of_a_replica(now),
                select=_of_kind(DEVICE),
                max_events=max_events,
            )
            assert Cursor.decode(read.cursor.encode()) == read.cursor
            assert not read.truncated
            cursor = read.cursor
            events += read.events
            polls_in_a_row = polls_in_a_row + 1 if read.has_more else 0
            assert polls_in_a_row <= len(times), "the polls do not end"

        assert len(events) == len(set(events))
        assert set(events) == {event for event, time in devices.items() if time >= start.time}


class TestSeenEvents:
    async def test_names_only_the_events_that_the_next_poll_finds_again(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(121))
        event = infrahub.add_node_event(ago(119))
        infrahub.add_node_event(ago(30), kind=SITE)

        first = await _read(infrahub, _from(ago(3000)), select=_of_kind(DEVICE))
        second = await _read(infrahub, first.cursor, now=NOW + timedelta(seconds=30), select=_of_kind(DEVICE))

        assert first.cursor.seen == {event[:13]: ago(119)}
        assert second.cursor.seen == {}

    async def test_are_few_while_a_caller_reads_old_events(self, infrahub: FakeInfrahub) -> None:
        added = [infrahub.add_node_event(ago(3000 - number)) for number in range(_MANY)]

        events, reads = await _read_all(infrahub, _from(ago(3000)), max_events=7)

        assert events == added
        assert max(len(read.cursor.seen) for read in reads) == 0

    async def test_that_are_too_many_are_reported(self, infrahub: FakeInfrahub) -> None:
        """The cursor names the last ones only, so an event that is stored late before them would be missing."""
        added = [infrahub.add_node_event(ago(60) + number * _TICK) for number in range(MAX_SEEN + 200)]

        events, reads = await _read_all(infrahub, _from(ago(90)))
        quiet, quiet_reads = await _read_all(infrahub, reads[-1].cursor)

        assert events == added
        assert [read.truncated for read in reads] == [False, False, True]
        assert list(reads[-1].cursor.seen) == [event[:13] for event in added[200:]]
        assert reads[-1].cursor.time == ago(60) + 200 * _TICK
        assert (quiet, any(read.truncated for read in quiet_reads)) == ([], False)

    async def test_that_are_too_many_when_a_late_event_is_found_before_them(self, infrahub: FakeInfrahub) -> None:
        """The cursor has no place for the late event, so the next poll continues after its time."""
        added = [infrahub.add_node_event(ago(60) + number * _TICK) for number in range(MAX_SEEN)]
        late = {infrahub.add_node_event(ago(61)) for _ in range(2)}
        event = infrahub.add_node_event(ago(30))
        seen = {event[:13]: ago(60) + number * _TICK for number, event in enumerate(added)}
        cursor = Cursor(time=ago(90), read_until=ago(1), seen=seen)

        first = await _read(infrahub, cursor, max_events=1)
        events, reads = await _read_all(infrahub, first.cursor)

        assert late > set(first.events)
        assert (len(first.events), first.truncated, first.cursor.seen) == (1, True, seen)
        assert events == [event]
        assert len(reads[-1].cursor.seen) == MAX_SEEN

    async def test_include_an_event_that_the_caller_cannot_use(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(30))

        async def select(event: StoredEvent) -> str:  # noqa: RUF029
            raise UnreadableEventError(event.id)

        first = await _read(infrahub, _from(ago(60)), select=select)
        second = await _read(infrahub, first.cursor, select=select)

        assert (first.events, first.truncated) == ([], True)
        assert (second.events, second.truncated) == ([], False)


class TestSameTime:
    @pytest.mark.parametrize("max_events", [None, 1, 2, 7, PAGE_SIZE])
    async def test_across_the_end_of_a_page(self, infrahub: FakeInfrahub, max_events: int | None) -> None:
        before = [infrahub.add_node_event(ago(3000 - number)) for number in range(PAGE_SIZE - 3)]
        same = [infrahub.add_node_event(ago(200)) for _ in range(10)]
        after = [infrahub.add_node_event(ago(90 - number)) for number in range(5)]

        events, reads = await _read_all(infrahub, _from(ago(3000)), max_events=max_events)

        assert events[: len(before)] == before
        assert sorted(events[len(before) : -len(after)]) == sorted(same)
        assert events[-len(after) :] == after
        assert all(max_events is None or len(read.events) <= max_events for read in reads)

    @pytest.mark.parametrize("max_events", [None, 1, 30])
    async def test_one_less_than_a_page(self, infrahub: FakeInfrahub, max_events: int | None) -> None:
        same = [infrahub.add_node_event(ago(100)) for _ in range(PAGE_SIZE - 1)]
        after = infrahub.add_node_event(ago(90))

        events, reads = await _read_all(infrahub, _from(ago(200)), max_events=max_events)

        assert sorted(events[:-1]) == sorted(same)
        assert events[-1] == after
        assert not any(read.truncated for read in reads)

    @pytest.mark.parametrize("count", [PAGE_SIZE, _MANY])
    @pytest.mark.parametrize("max_events", [None, 1, 30])
    async def test_page_with_one_time_is_reported(
        self, infrahub: FakeInfrahub, count: int, max_events: int | None
    ) -> None:
        """No query returns the rest of these events for certain, so the read continues after them."""
        same = {infrahub.add_node_event(ago(100)) for _ in range(count)}
        after = infrahub.add_node_event(ago(90))

        events, reads = await _read_all(infrahub, _from(ago(200)), max_events=max_events)

        assert events[-1] == after
        assert len(events) == len(set(events)) > PAGE_SIZE
        assert set(events[:-1]) <= same
        assert any(read.truncated for read in reads)


class TestLimits:
    async def test_stops_at_max_events_in_a_page_with_other_events(self, infrahub: FakeInfrahub) -> None:
        kinds = [SITE, DEVICE, SITE, DEVICE, SITE, SITE, DEVICE, SITE, DEVICE, SITE]
        added = [infrahub.add_node_event(ago(100 - number), kind=kind) for number, kind in enumerate(kinds)]
        devices = [event for event, kind in zip(added, kinds, strict=True) if kind == DEVICE]

        events, reads = await _read_all(infrahub, _from(ago(200)), select=_of_kind(DEVICE), max_events=2)

        assert events == devices
        assert [(len(read.events), read.has_more) for read in reads] == [(2, True), (2, False)]

    async def test_has_no_more_when_only_other_events_follow(self, infrahub: FakeInfrahub) -> None:
        device = infrahub.add_node_event(ago(100))
        infrahub.add_node_event(ago(90), kind=SITE)

        read = await _read(infrahub, _from(ago(200)), select=_of_kind(DEVICE), max_events=1)

        assert (read.events, read.has_more) == ([device], False)

    async def test_continues_after_the_last_page_without_a_selected_event(self, infrahub: FakeInfrahub) -> None:
        count = MAX_PAGES * PAGE_SIZE + 10
        for number in range(count):
            infrahub.add_node_event(ago(3000 - number), kind=INTERFACE)
        device = infrahub.add_node_event(ago(20))

        first = await _read(infrahub, _from(ago(3000)), select=_of_kind(DEVICE))
        queries = len(infrahub.queries)
        second = await _read(infrahub, first.cursor, select=_of_kind(DEVICE))

        assert (first.events, first.has_more) == ([], True)
        assert queries == MAX_PAGES
        assert (second.events, second.has_more) == ([device], False)


class TestStart:
    async def test_skips_events_older_than_the_maximum_age(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(301))
        event = infrahub.add_node_event(ago(300))

        read = await _read(infrahub, _from(ago(900)), max_age_ms=300_000)

        assert (read.events, read.truncated) == ([event], True)

    @pytest.mark.parametrize("max_age_ms", [900_000, 10**30])
    async def test_maximum_age_before_the_cursor_skips_nothing(self, infrahub: FakeInfrahub, max_age_ms: int) -> None:
        event = infrahub.add_node_event(ago(900))

        read = await _read(infrahub, _from(ago(900)), max_age_ms=max_age_ms)

        assert (read.events, read.truncated) == ([event], False)

    async def test_maximum_age_of_zero_returns_nothing(self, infrahub: FakeInfrahub) -> None:
        infrahub.add_node_event(ago(1))

        read = await _read(infrahub, _from(ago(60)), max_age_ms=0)

        assert (read.events, read.truncated) == ([], True)

    @pytest.mark.parametrize("max_events", [None, 1])
    async def test_maximum_age_longer_than_the_poll_interval_leaves_out_only_late_events(
        self, infrahub: FakeInfrahub, max_events: int | None
    ) -> None:
        events = [infrahub.add_node_event(NOW + timedelta(seconds=seconds)) for seconds in range(1, 300, 7)]
        infrahub.add_node_event(NOW + timedelta(seconds=2), stored=NOW + timedelta(seconds=70))
        cursor = _from(NOW)
        found: list[str] = []
        for seconds in range(30, 330, 30):
            now, has_more = NOW + timedelta(seconds=seconds), True
            while has_more:
                read = await _read(infrahub, cursor, now=now, max_age_ms=40_000, max_events=max_events)
                assert not read.truncated
                found += read.events
                cursor, has_more = read.cursor, read.has_more
                now += timedelta(milliseconds=100)

        assert found == events

    async def test_maximum_age_in_a_read_of_late_events_is_not_a_gap(self, infrahub: FakeInfrahub) -> None:
        late = [infrahub.add_node_event(ago(60)), infrahub.add_node_event(ago(50))]
        cursor = Cursor(time=ago(90), read_until=ago(1))

        first = await _read(infrahub, cursor, max_events=1)
        second = await _read(infrahub, first.cursor, max_age_ms=40_000)

        assert (first.events, first.has_more) == (late[:1], True)
        assert (second.events, second.truncated) == ([], False)

    @pytest.mark.parametrize("max_events", [None, 1])
    @pytest.mark.parametrize(
        ("read_until", "truncated"),
        [pytest.param(ago(60), True, id="not-read-yet"), pytest.param(ago(20), False, id="stored-late")],
    )
    async def test_event_older_than_the_maximum_age_is_not_returned_later(
        self, infrahub: FakeInfrahub, read_until: datetime, truncated: bool, max_events: int | None
    ) -> None:
        """The next poll of a client that sends no maximum age reads the last two minutes again."""
        infrahub.add_node_event(ago(50))
        recent = [infrahub.add_node_event(ago(seconds)) for seconds in (40, 30, 10)]

        limited = await _read(
            infrahub, Cursor(time=ago(60), read_until=read_until), max_age_ms=40_000, max_events=max_events
        )
        events, reads = await _read_all(infrahub, limited.cursor, now=NOW + timedelta(seconds=30))
        reads.append(await _read(infrahub, reads[-1].cursor, now=NOW + timedelta(seconds=60)))

        assert limited.truncated == truncated
        assert limited.events + events == recent
        assert reads[-1].events == []
        assert not any(read.truncated for read in reads)

    async def test_maximum_age_in_the_rest_of_a_read_applies_to_all_its_events(self, infrahub: FakeInfrahub) -> None:
        """The read has passed the limit, but not the time at which the next read starts."""
        early = [infrahub.add_node_event(ago(seconds)) for seconds in (90, 30, 20)]
        first = await _read(infrahub, _from(ago(100)), max_events=2)
        infrahub.add_node_event(ago(60), stored=NOW + timedelta(seconds=1))
        late = infrahub.add_node_event(ago(35), stored=NOW + timedelta(seconds=1))

        second = await _read(infrahub, first.cursor, now=NOW + timedelta(seconds=1), max_age_ms=40_000)
        third = await _read(infrahub, second.cursor, now=NOW + timedelta(seconds=30))

        assert (first.events, first.has_more) == (early[:2], True)
        assert (second.events, second.has_more, second.truncated) == (early[2:], False, False)
        assert (third.events, third.truncated) == ([late], False)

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

        read = await _read(infrahub, _from(ago(86_400 * 2)))

        assert (read.events, read.truncated) == ([event], truncated)

    async def test_does_not_check_the_oldest_event_for_a_recent_cursor(self, infrahub: FakeInfrahub) -> None:
        read = await _read(infrahub, Cursor(time=ago(3600) - LATE_EVENTS, read_until=ago(3600)))

        assert not read.truncated
        assert len(infrahub.queries) == 1

    async def test_checks_the_oldest_event_from_one_hour_on(self, infrahub: FakeInfrahub) -> None:
        read = await _read(infrahub, _from(ago(3601)))

        assert read.truncated
        assert len(infrahub.queries) == 2
