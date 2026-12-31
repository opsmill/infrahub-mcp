"""Tests for the MCP events of Infrahub, through a FastMCP server and its clients.

``_connect`` builds a server as ``infrahub_mcp.server`` does. The real SDK client sends its requests
to ``FakeInfrahub``, and ``Clock`` replaces the time, so a test decides how old each event is.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp_events import EventsClientExtension, list_events, poll_events_mcp
from infrahub_sdk import Config, InfrahubClient
from infrahub_sdk.exceptions import ServerNotReachableError, ServerNotResponsiveError
from mcp import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS

from infrahub_mcp import mcp_events, schema_cache
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.connection import MISSING_TOKEN_MSG
from infrahub_mcp.context import AppContext, publish_app_context
from infrahub_mcp.infrahub_events import LATE_EVENTS, Cursor
from infrahub_mcp.mcp_events import InfrahubEventsExtension
from infrahub_mcp.middleware import configure_middleware
from infrahub_mcp.server import mcp as infrahub_mcp_server
from tests.unit import fake_infrahub_events
from tests.unit.conftest import make_app_context, serve_http
from tests.unit.fake_infrahub_events import (
    ACCOUNT_ID,
    ADDRESS,
    DEVICE,
    GENERIC,
    INTERFACE,
    NOW,
    SITE,
    FakeInfrahub,
    ago,
    new_id,
)

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable

    from fastmcp_events.models import PollEventsResult

_FORBIDDEN = -32024
_UNAVAILABLE = -32002
_CREATED = "infrahub.node.created"
_UPDATED = "infrahub.node.updated"
_MERGED = "infrahub.branch.merged"
_DEVICE_ID, _SITE_ID, _CHANGE_ID, _VALIDATOR_ID = (new_id(number) for number in range(1, 5))
_DEVICE_NODE = {"id": _DEVICE_ID, "kind": DEVICE}
_CHANGE_NODE = {"id": _CHANGE_ID, "kind": "CoreProposedChange"}
_VALIDATOR_NODE = {"id": _VALIDATOR_ID, "kind": "CoreArtifactValidator"}
_POLL_INTERVAL = 30
_EVENT_TYPES = [
    "infrahub.branch.created",
    "infrahub.branch.merged",
    "infrahub.branch.rebased",
    "infrahub.node.created",
    "infrahub.node.deleted",
    "infrahub.node.updated",
    "infrahub.proposed_change.approved",
    "infrahub.proposed_change.merged",
    "infrahub.proposed_change.rejected",
    "infrahub.validator.failed",
    "infrahub.validator.passed",
]
_OUTAGES = [
    pytest.param(ServerNotReachableError(address=ADDRESS), id="unreachable"),
    pytest.param(ServerNotResponsiveError(url=f"{ADDRESS}/graphql", timeout=60), id="no-answer"),
    pytest.param(httpx.Response(502, text="<html>Bad gateway</html>"), id="proxy-error"),
    pytest.param(
        httpx.Response(200, json={"errors": [{"message": "No answer", "extensions": {"http_status": 503}}]}),
        id="error-of-infrahub",
    ),
    pytest.param(httpx.Response(200, json={"errors": [{"message": "No\nanswer"}]}), id="error-before-infrahub-1.10"),
]


class Clock:
    """The time of the server, which moves only when the test says so."""

    def __init__(self) -> None:
        self.now = NOW

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(mcp_events, "_now", lambda: clock.now)
    monkeypatch.setattr(schema_cache, "_now", lambda: clock.now.timestamp())  # noqa: PLW0108
    return clock


@pytest.fixture
def infrahub(monkeypatch: pytest.MonkeyPatch) -> FakeInfrahub:
    """Answer the requests of every SDK client, also of those that the passthrough modes create."""
    infrahub = FakeInfrahub()
    for name in ("INFRAHUB_API_TOKEN", "INFRAHUB_USERNAME", "INFRAHUB_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("INFRAHUB_ADDRESS", ADDRESS)
    monkeypatch.setattr(InfrahubClient, "_default_request_method", infrahub)
    return infrahub


def _server(config: ServerConfig) -> FastMCP:
    client = None if config.auth_mode == "token-passthrough" else InfrahubClient(config=Config(address=ADDRESS))
    app_ctx = make_app_context(client=client, config=config)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncGenerator[AppContext]:
        publish_app_context(app_ctx)
        yield app_ctx

    server = FastMCP("test", lifespan=lifespan)
    configure_middleware(server, config)
    server.add_extension(InfrahubEventsExtension(config))
    return server


class Subscription:
    """Polls one event type as a client does: each poll continues from the cursor of the previous one."""

    def __init__(self, client: Client, clock: Clock, name: str, **arguments: Any) -> None:
        self._client = client
        self._clock = clock
        self._name = name
        self._arguments = arguments
        self.cursor: str | None = None

    async def poll(self, **options: Any) -> PollEventsResult:
        """Send one poll, and keep its cursor."""
        result = await poll_events_mcp(self._client, self._name, self._arguments, cursor=self.cursor, **options)
        self.cursor = result.cursor
        return result

    async def start(self) -> None:
        """Send the first poll, one minute ago."""
        self._clock.advance(-60)
        result = await self.poll()
        self._clock.advance(60)
        assert (result.events, result.truncated, result.has_more) == ([], False, False)


@asynccontextmanager
async def _connect(clock: Clock, config: ServerConfig | None = None) -> AsyncGenerator[Callable[..., Subscription]]:
    """Yield a function that makes a subscription of a client in this process."""
    async with Client(_server(config or ServerConfig()), extensions=[EventsClientExtension()]) as client:
        yield lambda name, **arguments: Subscription(client, clock, name, **arguments)


def _ids(result: PollEventsResult) -> list[str]:
    return [event.event_id for event in result.events]


def _cursor(time: datetime) -> str:
    """Return the cursor of a client that polled at ``time``, a long time after it subscribed."""
    return Cursor(time=time - LATE_EVENTS, read_until=time).encode()


class TestEventTypes:
    @pytest.mark.parametrize("read_only", [False, True])
    async def test_lists_each_event_type_with_its_arguments(self, infrahub: FakeInfrahub, read_only: bool) -> None:
        server = _server(ServerConfig(read_only=read_only))
        async with Client(server, extensions=[EventsClientExtension()]) as client:
            events = {event.name: event for event in await list_events(client)}

        assert list(events) == _EVENT_TYPES
        assert {name.split(".")[1]: set(event.input_schema["properties"]) for name, event in events.items()} == {
            "branch": {"branch"},
            "node": {"kind", "branch", "node_id", "related_node_id"},
            "proposed_change": {"proposed_change_id"},
            "validator": {"proposed_change_id"},
        }
        for name, event in events.items():
            assert event.delivery == ["poll"]
            assert event.description
            assert event.input_schema.get("required", []) == (["kind"] if ".node." in name else [])
            assert all(argument["description"] for argument in event.input_schema["properties"].values())
        assert infrahub.requests.total() == 0

    @pytest.mark.usefixtures("infrahub")
    async def test_infrahub_mcp_server_offers_them(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("INFRAHUB_API_TOKEN", "token")
        async with Client(infrahub_mcp_server, extensions=[EventsClientExtension()]) as client:
            events = await list_events(client)

        assert [event.name for event in events] == _EVENT_TYPES


class TestPayload:
    @pytest.mark.parametrize(
        ("name", "arguments", "stored", "data"),
        [
            pytest.param(
                _CREATED,
                {"kind": DEVICE},
                {"primary_node": _DEVICE_NODE, "attributes": [{"name": "name", "action": "ADDED", "value": "atl1"}]},
                {"node_id": _DEVICE_ID, "kind": DEVICE, "branch": "main", "account_id": ACCOUNT_ID},
                id="node-created",
            ),
            pytest.param(
                _UPDATED,
                {"kind": DEVICE},
                {
                    "primary_node": _DEVICE_NODE,
                    "attributes": [
                        {"name": "status", "action": "UPDATED", "value": "active", "value_previous": "planned"},
                        {"name": "role", "action": "UPDATED", "value": "leaf", "value_previous": None},
                    ],
                    "relationships": [
                        {"name": "site", "action": "ADDED", "peer": {"id": _SITE_ID, "kind": SITE}},
                        {"name": "site", "action": "REMOVED", "peer": {"id": new_id(9), "kind": SITE}},
                    ],
                },
                {
                    "node_id": _DEVICE_ID,
                    "kind": DEVICE,
                    "branch": "main",
                    "account_id": ACCOUNT_ID,
                    "attributes": ["role", "status"],
                    "relationships": ["site"],
                },
                id="node-updated",
            ),
            pytest.param(
                "infrahub.node.deleted",
                {"kind": DEVICE},
                {"primary_node": _DEVICE_NODE, "account_id": None},
                {"node_id": _DEVICE_ID, "kind": DEVICE, "branch": "main", "account_id": None},
                id="node-deleted",
            ),
            pytest.param(
                "infrahub.branch.created",
                {},
                # Infrahub does not record this event on a branch.
                {"branch": None, "created_branch": "feature"},
                {"branch": "feature", "account_id": ACCOUNT_ID},
                id="branch-created",
            ),
            pytest.param(
                "infrahub.branch.rebased",
                {},
                {"branch": "main", "rebased_branch": "feature"},
                {"branch": "feature", "account_id": ACCOUNT_ID},
                id="branch-rebased",
            ),
            pytest.param(
                _MERGED,
                {},
                {"branch": "main", "source_branch": "feature"},
                {"branch": "feature", "account_id": ACCOUNT_ID},
                id="branch-merged",
            ),
            pytest.param(
                "infrahub.proposed_change.merged",
                {},
                {"primary_node": _CHANGE_NODE, "merged_by_account_name": "alice"},
                {"proposed_change_id": _CHANGE_ID, "account_id": ACCOUNT_ID, "account_name": "alice"},
                id="proposed-change-merged",
            ),
            pytest.param(
                "infrahub.proposed_change.approved",
                {},
                {"primary_node": _CHANGE_NODE, "reviewer_account_name": "bob"},
                {"proposed_change_id": _CHANGE_ID, "account_id": ACCOUNT_ID, "account_name": "bob"},
                id="proposed-change-approved",
            ),
            pytest.param(
                "infrahub.proposed_change.rejected",
                {},
                {"primary_node": _CHANGE_NODE, "reviewer_account_name": "bob"},
                {"proposed_change_id": _CHANGE_ID, "account_id": ACCOUNT_ID, "account_name": "bob"},
                id="proposed-change-rejected",
            ),
            *(
                pytest.param(
                    f"infrahub.validator.{result}",
                    {},
                    {"primary_node": _VALIDATOR_NODE, "related_nodes": [_CHANGE_NODE]},
                    {
                        "validator_id": _VALIDATOR_ID,
                        "validator_kind": "CoreArtifactValidator",
                        "proposed_change_id": _CHANGE_ID,
                    },
                    id=f"validator-{result}",
                )
                for result in ("passed", "failed")
            ),
        ],
    )
    async def test_has_no_value_of_an_attribute(  # noqa: PLR0913, PLR0917
        self,
        infrahub: FakeInfrahub,
        clock: Clock,
        name: str,
        arguments: dict[str, Any],
        stored: dict[str, Any],
        data: dict[str, Any],
    ) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(name, **arguments)
            await subscription.start()
            event_id = infrahub.add(name, ago(20), **stored)
            result = await subscription.poll()

        (event,) = result.events
        assert event.data == data
        assert event.event_id == event_id
        assert datetime.fromisoformat(event.timestamp) == ago(20)


class TestUnexpectedEvent:
    """The structure of the events can change with the version of Infrahub."""

    @pytest.mark.parametrize(
        ("name", "arguments", "valid", "change"),
        [
            pytest.param(_CREATED, {"kind": DEVICE}, {"primary_node": _DEVICE_NODE}, {"primary_node": None}, id="node"),
            pytest.param(
                _MERGED,
                {"branch": "feature"},
                {"source_branch": "feature"},
                # Infrahub returns an event type that it does not describe in GraphQL without its own fields.
                {"__typename": "StandardEvent"},
                id="branch",
            ),
            pytest.param(
                "infrahub.validator.failed",
                {},
                {"primary_node": _VALIDATOR_NODE, "related_nodes": [_CHANGE_NODE]},
                {"related_nodes": []},
                id="proposed-change",
            ),
        ],
    )
    async def test_is_skipped_and_reported(  # noqa: PLR0913, PLR0917
        self,
        infrahub: FakeInfrahub,
        clock: Clock,
        caplog: pytest.LogCaptureFixture,
        name: str,
        arguments: dict[str, Any],
        valid: dict[str, Any],
        change: dict[str, Any],
    ) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(name, **arguments)
            await subscription.start()
            unexpected = infrahub.add(name, ago(40), **{**valid, **change})
            event_id = infrahub.add(name, ago(20), **valid)
            result = await subscription.poll()
            clock.advance(_POLL_INTERVAL)
            quiet = await subscription.poll()

        assert (_ids(result), result.truncated) == ([event_id], True)
        assert (quiet.events, quiet.truncated) == ([], False)
        assert f"events_poll_skipped event={name} id={unexpected} reason=" in caplog.text

    async def test_with_an_invalid_value_is_skipped(
        self, infrahub: FakeInfrahub, clock: Clock, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The filter of the branch would not let this event through.
        monkeypatch.setattr(fake_infrahub_events, "_matches", lambda *_: True)
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            infrahub.add_node_event(ago(40), branch=None)
            event_id = infrahub.add_node_event(ago(20))
            result = await subscription.poll()

        assert (_ids(result), result.truncated) == ([event_id], True)

    async def test_is_reported_after_the_last_event_of_max_events(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            events = [infrahub.add_node_event(ago(50))]
            infrahub.add(_CREATED, ago(40))
            events.append(infrahub.add_node_event(ago(30)))
            results = [await subscription.poll(max_events=1), await subscription.poll(max_events=1)]

        assert [_ids(result) for result in results] == [[event] for event in events]
        assert [(result.truncated, result.has_more) for result in results] == [(True, True), (False, False)]


class TestArguments:
    async def test_node_events_of_other_nodes_and_branches_are_not_sent(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        infrahub.add_node_event(ago(50), node_id=_DEVICE_ID)
        moved = infrahub.add_node_event(ago(40), node_id=_DEVICE_ID, related_nodes=[{"id": _SITE_ID, "kind": SITE}])
        on_branch = infrahub.add_node_event(ago(30), node_id=_DEVICE_ID, branch="feature")
        other = infrahub.add_node_event(ago(20), node_id=new_id(9))

        async with _connect(clock) as subscribe:
            by_branch = subscribe(_CREATED, kind=DEVICE, branch="feature")
            by_node = subscribe(_CREATED, kind=DEVICE, node_id=new_id(9))
            by_peer = subscribe(_CREATED, kind=DEVICE, related_node_id=_SITE_ID)
            results = []
            for subscription in (by_branch, by_node, by_peer):
                await subscription.start()
                results.append(_ids(await subscription.poll()))

        assert results == [[on_branch], [other], [moved]]

    async def test_node_events_without_a_branch_are_those_of_the_default_branch(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        infrahub.add_node_event(ago(40), branch="feature")
        on_default_branch = infrahub.add_node_event(ago(30), branch="main")

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            result = await subscription.poll()

        assert _ids(result) == [on_default_branch]

    @pytest.mark.parametrize("form", ["{}", "{{{}}}", "urn:uuid:{}"])
    async def test_other_forms_of_an_id_are_accepted(self, infrahub: FakeInfrahub, clock: Clock, form: str) -> None:
        node_id, site_id, change_id = (str(UUID(int=0xABCDEF << 100 | number)) for number in range(3))
        infrahub.add_node_event(ago(40), node_id=node_id, related_nodes=[{"id": site_id, "kind": SITE}])
        change = {"id": change_id, "kind": "CoreProposedChange"}
        infrahub.add("infrahub.proposed_change.merged", ago(30), primary_node=change, merged_by_account_name="alice")

        async with _connect(clock) as subscribe:
            for name, arguments in (
                (_CREATED, {"kind": DEVICE, "node_id": node_id, "related_node_id": site_id}),
                ("infrahub.proposed_change.merged", {"proposed_change_id": change_id}),
            ):
                other_form = {
                    key: value if key == "kind" else form.format(value.upper()) for key, value in arguments.items()
                }
                subscription = subscribe(name, **other_form)
                await subscription.start()

                assert len((await subscription.poll()).events) == 1

    @pytest.mark.parametrize("name", ["infrahub.branch.created", _CREATED])
    async def test_empty_branch_is_the_same_as_none(self, infrahub: FakeInfrahub, clock: Clock, name: str) -> None:
        kind = {"kind": DEVICE} if name == _CREATED else {}
        infrahub.add(name, ago(20), created_branch="feature", primary_node=_DEVICE_NODE)

        async with _connect(clock) as subscribe:
            subscription = subscribe(name, branch="", **kind)
            await subscription.start()
            result = await subscription.poll()

        assert len(result.events) == 1

    @pytest.mark.parametrize(
        ("name", "field"),
        [
            ("infrahub.branch.created", "created_branch"),
            ("infrahub.branch.rebased", "rebased_branch"),
            (_MERGED, "source_branch"),
        ],
    )
    async def test_branch_event_is_about_the_branch_of_the_argument(
        self, infrahub: FakeInfrahub, clock: Clock, name: str, field: str
    ) -> None:
        """Infrahub records a merge on the default branch, and the creation of a branch on no branch."""
        for number, branch in enumerate(["other", "other", "feature", "other"]):
            infrahub.add(name, ago(50 - number), **{field: branch})

        async with _connect(clock) as subscribe:
            subscription = subscribe(name, branch="feature")
            await subscription.start()
            result = await subscription.poll(max_events=1)

        assert [event.data["branch"] for event in result.events] == ["feature"]
        assert not result.has_more

    async def test_branch_that_does_not_exist_yet(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe("infrahub.branch.created", branch="next")
            await subscription.start()
            infrahub.add("infrahub.branch.created", ago(20), branch=None, created_branch="next")
            result = await subscription.poll()

        assert len(result.events) == 1

    @pytest.mark.parametrize("name", ["infrahub.proposed_change.merged", "infrahub.validator.failed"])
    async def test_other_proposed_changes_are_not_sent(self, infrahub: FakeInfrahub, clock: Clock, name: str) -> None:
        def store(proposed_change_id: str) -> str:
            node = {"id": proposed_change_id, "kind": "CoreProposedChange"}
            if name.startswith("infrahub.validator"):
                return infrahub.add(name, ago(20), primary_node=_VALIDATOR_NODE, related_nodes=[node])
            return infrahub.add(name, ago(20), primary_node=node, merged_by_account_name="alice")

        store(new_id(9))
        event_id = store(_CHANGE_ID)
        async with _connect(clock) as subscribe:
            subscription = subscribe(name, proposed_change_id=_CHANGE_ID)
            await subscription.start()
            result = await subscription.poll()

        assert _ids(result) == [event_id]

    @pytest.mark.parametrize(
        ("name", "arguments", "message"),
        [
            (_CREATED, {}, "kind"),
            (_CREATED, {"kind": DEVICE, "node_id": "atl1-edge1"}, "'atl1-edge1' is not an ID of Infrahub"),
            (_CREATED, {"kind": DEVICE, "related_node_id": "atl1"}, "'atl1' is not an ID of Infrahub"),
            ("infrahub.validator.failed", {"proposed_change_id": "1"}, "'1' is not an ID of Infrahub"),
            (_MERGED, {"kind": DEVICE}, "kind"),
        ],
    )
    async def test_invalid_arguments_are_refused(
        self, infrahub: FakeInfrahub, clock: Clock, name: str, arguments: dict[str, Any], message: str
    ) -> None:
        async with _connect(clock) as subscribe:
            with pytest.raises(MCPError, match=message) as error:
                await subscribe(name, **arguments).poll()

        assert error.value.code == INVALID_PARAMS
        assert infrahub.queries == []


class TestKind:
    async def test_generic_matches_the_kinds_that_inherit_from_it(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        device = infrahub.add_node_event(ago(40), kind=DEVICE)
        infrahub.add_node_event(ago(30), kind=SITE)
        interface = infrahub.add_node_event(ago(20), kind=INTERFACE)

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            result = await subscription.poll()

        assert [(event.event_id, event.data["kind"]) for event in result.events] == [
            (device, DEVICE),
            (interface, INTERFACE),
        ]

    async def test_kind_added_to_a_generic_during_the_subscription(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            infrahub.add_node_event(ago(50), kind=SITE)
            await subscription.poll()
            infrahub.kinds.append("InfraRouter")
            infrahub.generics[GENERIC].append("InfraRouter")
            router = infrahub.add_node_event(ago(10), kind="InfraRouter")
            clock.advance(10)
            result = await subscription.poll()

        assert _ids(result) == [router]

    @pytest.mark.parametrize("schema_cache_enabled", [True, False])
    async def test_schema_change_of_an_existing_kind(
        self, infrahub: FakeInfrahub, clock: Clock, schema_cache_enabled: bool
    ) -> None:
        """The server keeps a schema for longer than the two minutes that a poll reads again."""
        config = ServerConfig(schema_cache_enabled=schema_cache_enabled, schema_cache_ttl=300)
        async with _connect(clock, config) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            infrahub.generics[GENERIC] = [SITE, INTERFACE]
            infrahub.add_node_event(ago(20), kind=DEVICE)
            site = infrahub.add_node_event(ago(10), kind=SITE)
            results = []
            for _ in range(8):
                results.append(await subscription.poll())
                clock.advance(_POLL_INTERVAL)

        assert [_ids(result) for result in results] == [[site], *[[]] * 7]
        assert not any(result.truncated for result in results)

    async def test_schema_change_directly_after_a_check_is_found_by_the_next_poll(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        """The server checks the schema of a branch at most once in two seconds."""
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            infrahub.add_node_event(ago(50), kind="InfraUnknown")
            await subscription.poll()
            infrahub.generics[GENERIC].append(SITE)
            clock.advance(1)
            site = infrahub.add_node_event(NOW, kind=SITE)
            during = await subscription.poll()
            clock.advance(_POLL_INTERVAL)
            result = await subscription.poll()

        assert (during.events, during.truncated) == ([], False)
        assert (_ids(result), result.truncated) == ([site], False)

    @pytest.mark.parametrize("kind", [GENERIC, DEVICE])
    @pytest.mark.parametrize(
        "config",
        [
            pytest.param({"schema_cache_ttl": 0}, id="ttl-0"),
            pytest.param({"schema_cache_ttl": 300}, id="ttl-300"),
            pytest.param({"schema_cache_enabled": False}, id="cache-disabled"),
        ],
    )
    async def test_poll_checks_the_schema_once_for_all_the_other_kinds(
        self, infrahub: FakeInfrahub, clock: Clock, config: dict[str, Any], kind: str
    ) -> None:
        others = [f"InfraOther{number}" for number in range(40)]
        infrahub.kinds += others
        async with _connect(clock, ServerConfig(**config)) as subscribe:
            subscription = subscribe(_CREATED, kind=kind)
            await subscription.start()
            infrahub.requests.clear()
            device = infrahub.add_node_event(ago(59))
            for number in range(160):
                infrahub.add_node_event(ago(50 - number / 10), kind=others[number % 40])
            result = await subscription.poll()

        assert _ids(result) == [device]
        assert len(infrahub.queries) == 1 + 4
        assert infrahub.requests == {"/api/schema/summary": 1}

    @pytest.mark.parametrize("schema_cache_enabled", [True, False])
    async def test_schema_is_read_only_for_an_event_of_another_kind(
        self, infrahub: FakeInfrahub, clock: Clock, schema_cache_enabled: bool
    ) -> None:
        async with _connect(clock, ServerConfig(schema_cache_enabled=schema_cache_enabled)) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            infrahub.requests.clear()
            infrahub.add_node_event(ago(20))
            result = await subscription.poll()
            clock.advance(3600)
            quiet = await subscription.poll()

        assert len(result.events) == 1
        assert quiet.events == []
        assert infrahub.requests.total() == 0

    async def test_unknown_kind_is_refused_with_the_valid_kinds(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        async with _connect(clock) as subscribe:
            with pytest.raises(MCPError, match=r"(?s)Schema not found for kind: InfraDevcie.*InfraDevice") as error:
                await subscribe(_CREATED, kind="InfraDevcie").poll()

        assert error.value.code == INVALID_PARAMS
        assert infrahub.queries == []

    @pytest.mark.usefixtures("infrahub")
    @pytest.mark.parametrize("schema_cache_enabled", [True, False])
    async def test_unknown_branch_is_refused(self, clock: Clock, schema_cache_enabled: bool) -> None:
        async with _connect(clock, ServerConfig(schema_cache_enabled=schema_cache_enabled)) as subscribe:
            with pytest.raises(MCPError, match="Read infrahub://branches for the names of the branches") as error:
                await subscribe(_CREATED, kind=DEVICE, branch="gone").poll()

        assert error.value.code == INVALID_PARAMS

    @pytest.mark.parametrize("schema_cache_enabled", [True, False])
    async def test_branch_deleted_during_the_subscription(
        self, infrahub: FakeInfrahub, clock: Clock, schema_cache_enabled: bool
    ) -> None:
        """Its last events are still sent, with the kinds that inherit from the generic on the default branch."""
        async with _connect(clock, ServerConfig(schema_cache_enabled=schema_cache_enabled)) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC, branch="feature")
            await subscription.start()
            infrahub.add_node_event(ago(40), kind=SITE, branch="feature")
            interface = infrahub.add_node_event(ago(30), kind=INTERFACE, branch="feature")
            device = infrahub.add_node_event(ago(20), kind=DEVICE, branch="feature")
            infrahub.branches.remove("feature")
            result = await subscription.poll()
            clock.advance(_POLL_INTERVAL)
            quiet = await subscription.poll()

        assert _ids(result) == [interface, device]
        assert (quiet.events, quiet.truncated) == ([], False)

    async def test_kind_removed_from_the_schema_during_the_subscription(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            device = infrahub.add_node_event(ago(40))
            infrahub.add_node_event(ago(30), kind=SITE)
            infrahub.kinds = [SITE]
            infrahub.generics = {}
            result = await subscription.poll()

        assert _ids(result) == [device]

    async def test_event_of_a_kind_that_is_no_longer_in_the_schema_is_not_sent(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            infrahub.add_node_event(ago(40), kind="InfraRemoved")
            device = infrahub.add_node_event(ago(30))
            result = await subscription.poll()

        assert (_ids(result), result.truncated) == ([device], False)


class TestCursorOfTheClient:
    async def test_first_poll_starts_now(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        infrahub.add_node_event(ago(1))

        async with _connect(clock, ServerConfig(event_poll_interval=45)) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            first = await subscription.poll()
            after = infrahub.add_node_event(NOW + timedelta(seconds=1))
            clock.advance(2)
            second = await subscription.poll()
            clock.advance(45)
            third = await subscription.poll()

        assert (first.events, first.truncated, first.has_more, first.next_poll_ms) == ([], False, False, 45_000)
        assert (_ids(second), third.events) == ([after], [])

    @pytest.mark.parametrize(
        "cursor", ["not a cursor", "eyJ2ZXJzaW9uIjoyLCJ0aW1lIjoxNzY4MDQ2NDAwLCJyZWFkX3VudGlsIjoxNzY4MDQ2NDAwfQ=="]
    )
    async def test_unknown_cursor_starts_now_and_reports_a_gap(
        self, infrahub: FakeInfrahub, clock: Clock, cursor: str
    ) -> None:
        infrahub.add_node_event(ago(30))

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            subscription.cursor = cursor
            result = await subscription.poll()

            infrahub.add_node_event(ago(10))
            after = infrahub.add_node_event(NOW + timedelta(seconds=1))
            clock.advance(2)
            next_result = await subscription.poll()

        assert (result.events, result.truncated) == ([], True)
        assert (_ids(next_result), next_result.truncated) == ([after], False)

    async def test_event_that_infrahub_stores_late_is_sent_once_by_another_server(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        early = infrahub.add_node_event(NOW + timedelta(seconds=2))
        late = infrahub.add_node_event(NOW + timedelta(seconds=1), stored=NOW + timedelta(seconds=100))
        cursor: str | None = None
        results = []
        for _ in range(8):
            infrahub.now = clock.now
            async with _connect(clock) as subscribe:
                subscription = subscribe(_CREATED, kind=GENERIC)
                subscription.cursor = cursor
                results.append(_ids(await subscription.poll()))
                cursor = subscription.cursor
            clock.advance(_POLL_INTERVAL)

        assert results == [[], [early], [], [], [late], [], [], []]

    async def test_each_event_is_sent_once_with_max_events(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        kinds = [SITE, DEVICE, DEVICE, SITE, DEVICE, DEVICE, DEVICE, SITE]
        added = [infrahub.add_node_event(ago(40), kind=kind) for kind in kinds]
        devices = [event for event, kind in zip(added, kinds, strict=True) if kind == DEVICE]

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            results = [await subscription.poll(max_events=2)]
            while results[-1].has_more:
                results.append(await subscription.poll(max_events=2))

        assert [len(result.events) for result in results] == [2, 2, 1]
        assert sorted(event for result in results for event in _ids(result)) == sorted(devices)

    async def test_maximum_age(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        infrahub.add_node_event(ago(50))
        recent = infrahub.add_node_event(ago(30))

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            result = await subscription.poll(max_age_ms=40_000)

        assert (_ids(result), result.truncated) == ([recent], True)

    async def test_events_that_infrahub_has_deleted_are_reported(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        event = infrahub.add_node_event(ago(3600))

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            subscription.cursor = _cursor(ago(86_400 * 8))
            first = await subscription.poll()
            clock.advance(_POLL_INTERVAL)
            second = await subscription.poll()

        assert (_ids(first), first.truncated) == ([event], True)
        assert (second.events, second.truncated) == ([], False)


class TestOutage:
    @pytest.mark.parametrize("failure", _OUTAGES)
    async def test_subscription_continues_after_an_outage(
        self, infrahub: FakeInfrahub, clock: Clock, caplog: pytest.LogCaptureFixture, failure: Any
    ) -> None:
        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            await subscription.start()
            cursor = subscription.cursor
            event = infrahub.add_node_event(ago(20))
            infrahub.failure = lambda _: failure
            during = [await subscription.poll()]
            clock.advance(_POLL_INTERVAL * 8)
            during.append(await subscription.poll())
            infrahub.failure = lambda _: None
            result = await subscription.poll()

        assert all((poll.events, poll.cursor, poll.truncated) == ([], cursor, False) for poll in during)
        lines = [line for line in caplog.messages if line.startswith(f"events_poll_postponed event={_CREATED}")]
        assert len(lines) == len(during)
        assert not any("\n" in line for line in lines)
        assert _ids(result) == [event]

    @pytest.mark.parametrize("poll_interval", [_POLL_INTERVAL, 600])
    async def test_outage_can_last_five_minutes_after_the_next_poll(
        self, infrahub: FakeInfrahub, clock: Clock, poll_interval: int
    ) -> None:
        infrahub.failure = lambda _: ServerNotReachableError(address=ADDRESS)
        async with _connect(clock, ServerConfig(event_poll_interval=poll_interval)) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            subscription.cursor = cursor = _cursor(ago(5 * 60 + poll_interval))
            result = await subscription.poll()
            clock.advance(1)
            with pytest.raises(MCPError, match="Infrahub is unreachable"):
                await subscription.poll()

        assert (result.events, result.cursor) == ([], cursor)

    @pytest.mark.parametrize("failure", _OUTAGES)
    @pytest.mark.parametrize("cursor", [None, "not a cursor", _cursor(ago(5 * 60 + _POLL_INTERVAL + 1))])
    async def test_new_subscription_and_long_outage_are_errors(
        self, infrahub: FakeInfrahub, clock: Clock, failure: Any, cursor: str | None
    ) -> None:
        infrahub.failure = lambda _: failure

        async with _connect(clock) as subscribe:
            subscription = subscribe("infrahub.proposed_change.merged")
            subscription.cursor = cursor
            with pytest.raises(MCPError, match="Infrahub") as error:
                await subscription.poll()

        assert error.value.code in {_UNAVAILABLE, INTERNAL_ERROR}

    @pytest.mark.parametrize("failing_path", ["/api/schema", "/graphql"])
    async def test_outage_after_a_restart_of_the_server(
        self, infrahub: FakeInfrahub, clock: Clock, failing_path: str
    ) -> None:
        """The new server has not read the schema or the name of the default branch yet."""
        async with _connect(clock) as subscribe:
            before = subscribe(_CREATED, kind=GENERIC)
            await before.start()
        event = infrahub.add_node_event(ago(20))
        infrahub.failure = lambda path: httpx.Response(503) if path.startswith(failing_path) else None

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            subscription.cursor = before.cursor
            during = [await subscription.poll(), await subscription.poll()]
            infrahub.failure = lambda _: None
            clock.advance(60)
            result = await subscription.poll()

        assert all((poll.events, poll.cursor) == ([], before.cursor) for poll in during)
        assert _ids(result) == [event]

    @pytest.mark.parametrize("failure", [httpx.Response(503), ServerNotReachableError(address=ADDRESS)])
    @pytest.mark.parametrize(
        "config",
        [
            pytest.param({"schema_cache_ttl": 0}, id="ttl-0"),
            pytest.param({"schema_cache_ttl": 300}, id="ttl-300"),
            pytest.param({"schema_cache_enabled": False}, id="cache-disabled"),
        ],
    )
    async def test_event_of_another_kind_waits_until_the_schema_can_be_checked(
        self, infrahub: FakeInfrahub, clock: Clock, config: dict[str, Any], failure: Any
    ) -> None:
        """The events can be read, but the known schema can be too old to tell which ones to send."""
        async with _connect(clock, ServerConfig(**config)) as subscribe:
            subscription = subscribe(_CREATED, kind=GENERIC)
            await subscription.start()
            cursor = subscription.cursor
            infrahub.generics[GENERIC].append(SITE)
            site = infrahub.add_node_event(ago(10), kind=SITE)
            infrahub.failure = lambda path: failure if path.startswith("/api/schema") else None
            during = []
            for _ in range(5):
                during.append(await subscription.poll())
                clock.advance(_POLL_INTERVAL)
            infrahub.failure = lambda _: None
            result = await subscription.poll()

        assert all((poll.events, poll.cursor, poll.truncated) == ([], cursor, False) for poll in during)
        assert (_ids(result), result.truncated) == ([site], False)

    @pytest.mark.parametrize("status", [401, 403])
    @pytest.mark.parametrize("cursor", [None, _cursor(ago(60))])
    async def test_refused_credentials_end_the_subscription(
        self, infrahub: FakeInfrahub, clock: Clock, status: int, cursor: str | None
    ) -> None:
        infrahub.failure = lambda _: httpx.Response(status, json={"errors": [{"message": "Expired token"}]})

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            subscription.cursor = cursor
            with pytest.raises(MCPError, match=f"Infrahub returned a {status}") as error:
                await subscription.poll()

        assert error.value.code == _FORBIDDEN

    async def test_request_that_infrahub_refuses_ends_the_subscription(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        refused = {"message": "Not allowed", "extensions": {"http_status": 422}}
        infrahub.failure = lambda _: httpx.Response(200, json={"errors": [refused]})

        async with _connect(clock) as subscribe:
            subscription = subscribe(_MERGED)
            subscription.cursor = _cursor(ago(30))
            with pytest.raises(MCPError, match="Not allowed"):
                await subscription.poll()

    async def test_error_of_the_list_of_branches_after_a_restart_of_the_server(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        """The new server reads the name of the default branch. Only a failure of Infrahub is an outage."""
        status = 503
        infrahub.failure = lambda _: httpx.Response(
            200, json={"errors": [{"message": "No branches", "extensions": {"http_status": status}}]}
        )

        async with _connect(clock) as subscribe:
            subscription = subscribe(_CREATED, kind=DEVICE)
            subscription.cursor = cursor = _cursor(ago(30))
            during = await subscription.poll()
            status = 422
            with pytest.raises(MCPError, match=r"No branches[\s\S]*Check that your account can read the branches"):
                await subscription.poll()

        assert (during.events, during.cursor) == ([], cursor)

    async def test_version_of_infrahub_without_these_events(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        """Infrahub uses the status 500 for a query that it does not know."""
        unknown = {"message": "Unknown argument 'order'", "extensions": {"http_status": 500}}
        infrahub.failure = lambda _: httpx.Response(200, json={"errors": [unknown]})

        async with _connect(clock) as subscribe:
            with pytest.raises(
                MCPError, match=r"Unknown argument 'order'\. If Infrahub is older than 1\.4\.0, upgrade"
            ):
                await subscribe(_MERGED).poll()


class TestMiddleware:
    async def test_error_of_a_poll_is_not_repeated(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        infrahub.failure = lambda _: ServerNotReachableError(address=ADDRESS)

        async with _connect(clock, ServerConfig(retry_max_attempts=3, retry_base_delay=0.001)) as subscribe:
            with pytest.raises(MCPError, match=f"unreachable at {ADDRESS}") as error:
                await subscribe(_MERGED).poll()

        assert error.value.code == _UNAVAILABLE
        assert len(infrahub.tokens) == 1

    @pytest.mark.usefixtures("infrahub")
    async def test_poll_counts_for_the_rate_limit(self, clock: Clock) -> None:
        async with _connect(clock, ServerConfig(rate_limit_rps=0.001, rate_limit_burst=3)) as subscribe:
            subscription = subscribe(_MERGED)
            # The client used one request to connect.
            await subscription.poll()
            await subscription.poll()
            with pytest.raises(MCPError, match="rate limit exceeded"):
                await subscription.poll()

    async def test_poll_is_logged_with_its_event_type_and_its_user(
        self, infrahub: FakeInfrahub, clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        async with _connect(clock) as subscribe:
            with caplog.at_level(logging.INFO, logger="infrahub_mcp.middleware"):
                await subscribe(_MERGED).poll()
                with pytest.raises(MCPError, match="Unknown event"):
                    await subscribe("unknown\ntool_call tool=node_delete user=admin").poll()

        lines = [record.getMessage() for record in caplog.records if "events_poll event" in record.getMessage()]
        assert lines == [
            f"events_poll event='{_MERGED}' user=anonymous",
            "events_poll event='unknown\\ntool_call tool=node_delete user=admin' user=anonymous",
        ]
        assert len(infrahub.queries) == 1


class TestTokenPassthrough:
    async def test_each_poll_uses_only_the_token_of_its_caller(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        config = ServerConfig(auth_mode="token-passthrough")
        used = []
        async with serve_http(_server(config), config) as connect:
            for token in ("alice", "bob", "alice"):
                headers = {"Authorization": f"Bearer {token}"}
                async with connect(headers, extensions=[EventsClientExtension()]) as client:
                    infrahub.tokens.clear()
                    subscription = Subscription(client, clock, _CREATED, kind=GENERIC)
                    await subscription.start()
                    infrahub.add_node_event(ago(20), kind=SITE)
                    await subscription.poll()
                    used.append(set(infrahub.tokens))

        assert used == [{"alice"}, {"bob"}, {"alice"}]

    @pytest.mark.parametrize("schema_cache_ttl", [0, 300])
    async def test_schema_change_is_found_with_one_check_for_each_poll(
        self, infrahub: FakeInfrahub, clock: Clock, schema_cache_ttl: int
    ) -> None:
        config = ServerConfig(auth_mode="token-passthrough", schema_cache_ttl=schema_cache_ttl)
        async with serve_http(_server(config), config) as connect:
            headers = {"Authorization": "Bearer alice"}
            async with connect(headers, extensions=[EventsClientExtension()]) as client:
                subscription = Subscription(client, clock, _CREATED, kind=GENERIC)
                await subscription.start()
                infrahub.requests.clear()
                for kind in (SITE, "InfraOther", "InfraUnknown"):
                    infrahub.add_node_event(ago(50), kind=kind)
                unchanged = await subscription.poll()
                requests = dict(infrahub.requests)
                infrahub.generics[GENERIC].append(SITE)
                clock.advance(_POLL_INTERVAL)
                site = infrahub.add_node_event(NOW, kind=SITE, node_id=new_id(5))
                changed = await subscription.poll()

        assert unchanged.events == []
        assert requests == {"/api/schema/summary": 1}
        assert _ids(changed)[-1] == site

    async def test_token_that_was_revoked_ends_the_subscription_at_the_check_of_the_schema(
        self, infrahub: FakeInfrahub, clock: Clock
    ) -> None:
        config = ServerConfig(auth_mode="token-passthrough")
        async with serve_http(_server(config), config) as connect:
            headers = {"Authorization": "Bearer alice"}
            async with connect(headers, extensions=[EventsClientExtension()]) as client:
                subscription = Subscription(client, clock, _CREATED, kind=GENERIC)
                await subscription.start()
                infrahub.add_node_event(ago(10), kind=SITE)
                infrahub.failure = lambda path: httpx.Response(401) if path.startswith("/api/schema") else None
                with pytest.raises(MCPError) as error:
                    await subscription.poll()

        assert error.value.code == _FORBIDDEN

    async def test_missing_token_is_refused(self, infrahub: FakeInfrahub, clock: Clock) -> None:
        config = ServerConfig(auth_mode="token-passthrough")
        async with serve_http(_server(config), config) as connect:
            async with connect({}, extensions=[EventsClientExtension()]) as client:
                events = await list_events(client)
                errors = []
                for cursor in (None, _cursor(ago(60)), _cursor(NOW)):
                    subscription = Subscription(client, clock, _MERGED)
                    subscription.cursor = cursor
                    with pytest.raises(MCPError) as error:
                        await subscription.poll()
                    errors.append((error.value.code, error.value.message))

        assert [event.name for event in events] == _EVENT_TYPES
        assert errors == [(_FORBIDDEN, MISSING_TOKEN_MSG)] * 3
        assert infrahub.tokens == []
