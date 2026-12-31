"""MCP events: tell an agent about a change in Infrahub, so that it does not have to ask for it.

A client that supports the ``io.modelcontextprotocol/events`` extension subscribes to an event
type, such as ``infrahub.node.updated``, and polls this server for its events. Each poll is a
normal request with the credentials of the caller: it reads the events that Infrahub stored since
the previous poll. The server keeps nothing between two polls, because the cursor of the client
contains all it needs, so a subscription continues after a restart, and on another replica.

This module owns:

- The event types: what each one tells, and the arguments of its subscription.
- ``InfrahubEventsExtension``: the answer to a poll, and what a failure of Infrahub means for it.

``infrahub_events`` reads the events.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Self, override
from uuid import UUID

from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_context
from fastmcp_events import Event, EventBatch, EventsExtension
from httpx import HTTPError
from infrahub_sdk.exceptions import BranchNotFoundError, Error, GraphQLError, SchemaNotFoundError
from mcp import MCPError
from mcp_types import INTERNAL_ERROR, INVALID_PARAMS
from pydantic import AfterValidator, BaseModel, Field

from infrahub_mcp.connection import get_client, get_default_branch
from infrahub_mcp.errors import format_error
from infrahub_mcp.infrahub_errors import find_infrahub_error, is_auth_error, is_outage
from infrahub_mcp.infrahub_events import Cursor, UnreadableEventError, read_events, start_cursor
from infrahub_mcp.schema import kind_not_found
from infrahub_mcp.schema_cache import get_cached_branch_schema, get_cached_kind

if TYPE_CHECKING:
    from fastmcp import Context
    from fastmcp_events import EventPoll
    from infrahub_sdk.client import InfrahubClient

    from infrahub_mcp.config import ServerConfig
    from infrahub_mcp.infrahub_events import EventFilters, StoredEvent

logger = logging.getLogger(__name__)

# The MCP Events extension defines this code (SEP-3415). FastMCP keeps it in a private module.
_FORBIDDEN = -32024
# An Infrahub upgrade or restart must not end a subscription.
_MAX_OUTAGE = timedelta(minutes=5)
_PROPOSED_CHANGE_KIND = "CoreProposedChange"
_READ_ERRORS = (ToolError, Error, HTTPError, OSError, KeyError)


def _now() -> datetime:
    return datetime.now(UTC)


def _check_id(value: str) -> str:
    # Infrahub would accept a name, or another form of the UUID, and never return an event for it.
    try:
        return str(UUID(value))
    except ValueError:
        msg = f"{value!r} is not an ID of Infrahub, which is a UUID"
        raise ValueError(msg) from None


_Id = Annotated[str, AfterValidator(_check_id)]
_ProposedChangeId = Annotated[
    _Id | None,
    Field(
        description="ID of the proposed change, for example the `id` that propose_changes returned. "
        "Defaults to all proposed changes."
    ),
]


class _InfrahubEvent(BaseModel):
    """Payload of an event type. The docstring of each one is what an agent reads to choose it."""

    # Argument of the subscription -> argument of ``InfrahubEvent`` that applies it.
    FILTERS: ClassVar[dict[str, str]] = {}

    @classmethod
    def from_infrahub(cls, fields: dict[str, Any]) -> Self:
        """Build the payload from the fields that Infrahub returned."""
        raise NotImplementedError


class _NodeEvent(_InfrahubEvent):
    FILTERS: ClassVar[dict[str, str]] = {
        "branch": "branches",
        "node_id": "primary_node__ids",
        "related_node_id": "related_node__ids",
    }

    node_id: str = Field(description="ID of the node.")
    kind: str = Field(description="Kind of the node. This is never a generic.")
    branch: str = Field(description="Name of the branch on which the node was changed.")
    account_id: str | None = Field(description="ID of the account that made the change.")

    @classmethod
    @override
    def from_infrahub(cls, fields: dict[str, Any]) -> Self:
        node = fields["primary_node"]
        return cls(
            node_id=node["id"],
            kind=node["kind"],
            branch=fields["branch"],
            account_id=fields["account_id"],
            **cls.changes(fields),
        )

    @classmethod
    def changes(cls, fields: dict[str, Any]) -> dict[str, Any]:  # noqa: ARG003
        """Return the fields of the payload that only one event type has."""
        return {}

    def for_subscription(
        self,
        kind: Annotated[  # noqa: ARG002
            str,
            Field(
                description="Kind of the nodes, for example `InfraDevice`. A generic matches every kind that "
                "inherits from it. Read infrahub://schema for the kinds."
            ),
        ],
        branch: Annotated[  # noqa: ARG002
            str | None,
            Field(
                description="Name of the branch on which the nodes are changed. Defaults to the default branch, "
                "and not to the session branch. After a merge, each node that differs has one more event, on the "
                "default branch. After a rebase, each node that the branch changed has one more event, on that "
                "branch, and the changes from the default branch have none. After the branch is deleted, no more "
                "events arrive, without an error."
            ),
        ] = None,
        node_id: Annotated[  # noqa: ARG002
            _Id | None,
            Field(
                description="ID of a node, to get the events of this node only. To find it, read the `id` of the node "
                "with query_graphql: search_nodes returns labels."
            ),
        ] = None,
        related_node_id: Annotated[  # noqa: ARG002
            _Id | None,
            Field(
                description="ID of a peer, to get only the events of the nodes whose relationship with this peer was "
                "set or changed. For example, with the ID of a site: a new device whose `site` is this site, or a "
                "device that moves to or from it. An update of only an attribute may not match. To find the ID, read "
                "the `id` of the peer with query_graphql: search_nodes returns labels."
            ),
        ] = None,
    ) -> Self:
        """Return every event: the payload names no generic and no peer, so ``_poll`` applies the arguments."""
        return self


class _NodeCreated(_NodeEvent):
    """A node of one kind was created in Infrahub.

    The payload gives the ID, the kind and the branch of the node, and the account that created
    it. It contains no value of an attribute. To read the node, call query_graphql on the same branch
    with the filter `ids: ["<node_id>"]` on the kind.
    """


class _NodeUpdated(_NodeEvent):
    """An attribute or a relationship of a node of one kind was changed in Infrahub.

    The payload gives the ID, the kind and the branch of the node, the account that changed it, and
    the names of the attributes and relationships that were changed. It contains no value. To
    read the new values, call query_graphql on the same branch with the filter `ids: ["<node_id>"]` on
    the kind.
    """

    attributes: list[str] = Field(description="Names of the attributes that were changed.")
    relationships: list[str] = Field(description="Names of the relationships that were changed.")

    @classmethod
    @override
    def changes(cls, fields: dict[str, Any]) -> dict[str, Any]:
        # Infrahub returns a relationship once for each peer that was added or removed.
        return {name: sorted({field["name"] for field in fields[name]}) for name in ("attributes", "relationships")}


class _NodeDeleted(_NodeEvent):
    """A node of one kind was deleted in Infrahub.

    The payload gives the ID, the kind and the branch of the node, and the account that deleted it.
    The node cannot be read any more on this branch.
    """


class _BranchEvent(_InfrahubEvent):
    branch: str = Field(description="Name of the branch.")
    account_id: str | None = Field(description="ID of the account that created, rebased or merged the branch.")

    @classmethod
    @override
    def from_infrahub(cls, fields: dict[str, Any]) -> Self:
        # ``fields["branch"]`` is where Infrahub records the event, for example the default branch for a merge.
        return cls(branch=fields["branch_name"], account_id=fields["account_id"])

    def for_subscription(
        self,
        branch: Annotated[
            str | None,
            Field(description="Name of the branch, to get the events of this branch only. Defaults to all branches."),
        ] = None,
    ) -> Self | None:
        """Return the event when it is about ``branch``."""
        return self if not branch or branch == self.branch else None


class _BranchCreated(_BranchEvent):
    """A branch was created in Infrahub.

    The payload gives the name of the branch and the account that created it. To view what has changed
    on the branch later, call get_branch_diff.
    """


class _BranchRebased(_BranchEvent):
    """A branch was rebased in Infrahub: it now contains the current data of the default branch.

    The payload gives the name of the branch and the account that rebased it. Nodes that you read
    on this branch before can have other values now. To view the changes of the branch, call
    get_branch_diff.
    """


class _BranchMerged(_BranchEvent):
    """A branch was merged into the default branch in Infrahub.

    The payload gives the name of the branch and the account that merged it. The changes of the
    branch are now on the default branch. When a proposed change was merged,
    `infrahub.proposed_change.merged` reports it too.
    """


class _ProposedChangeEvent(_InfrahubEvent):
    FILTERS: ClassVar[dict[str, str]] = {"proposed_change_id": "primary_node__ids"}

    proposed_change_id: str = Field(description="ID of the proposed change.")
    account_id: str | None = Field(description="ID of the account that approved, rejected or merged it.")
    account_name: str | None = Field(description="Name of this account.")

    @classmethod
    @override
    def from_infrahub(cls, fields: dict[str, Any]) -> Self:
        return cls(
            proposed_change_id=fields["primary_node"]["id"],
            account_id=fields["account_id"],
            account_name=fields["account_name"],
        )

    def for_subscription(
        self,
        proposed_change_id: _ProposedChangeId = None,
    ) -> Self | None:
        """Return the event when it is about ``proposed_change_id``."""
        return self if proposed_change_id in {None, self.proposed_change_id} else None


class _ProposedChangeMerged(_ProposedChangeEvent):
    """A proposed change was merged in Infrahub: its changes are now on the destination branch.

    The payload gives the ID of the proposed change and the account that merged it. To read
    the proposed change, call query_graphql with the filter `ids: ["<proposed_change_id>"]` on
    `CoreProposedChange`.
    """


class _ProposedChangeApproved(_ProposedChangeEvent):
    """A reviewer approved a proposed change in Infrahub.

    The payload gives the ID of the proposed change and the reviewer. The proposed change is not merged
    yet: a person merges it in Infrahub, and `infrahub.proposed_change.merged` reports it.
    """


class _ProposedChangeRejected(_ProposedChangeEvent):
    """A reviewer rejected a proposed change in Infrahub.

    The payload gives the ID of the proposed change and the reviewer. To read the comments on the proposed
    change, call query_graphql with the filter `ids: ["<proposed_change_id>"]` on `CoreProposedChange`.
    """


class _ValidatorEvent(_InfrahubEvent):
    FILTERS: ClassVar[dict[str, str]] = {"proposed_change_id": "related_node__ids"}

    validator_id: str = Field(description="ID of the validator.")
    validator_kind: str = Field(description="Kind of the validator, for example `CoreArtifactValidator`.")
    proposed_change_id: str = Field(description="ID of the proposed change that the validator checks.")

    @classmethod
    @override
    def from_infrahub(cls, fields: dict[str, Any]) -> Self:
        proposed_changes = [node["id"] for node in fields["related_nodes"] if node["kind"] == _PROPOSED_CHANGE_KIND]
        return cls(
            validator_id=fields["primary_node"]["id"],
            validator_kind=fields["primary_node"]["kind"],
            proposed_change_id=proposed_changes[0],
        )

    def for_subscription(
        self,
        proposed_change_id: _ProposedChangeId = None,
    ) -> Self | None:
        """Return the event when it is about ``proposed_change_id``."""
        return self if proposed_change_id in {None, self.proposed_change_id} else None


class _ValidatorPassed(_ValidatorEvent):
    """One validator of a proposed change ended without a failed check.

    A validator is a group of checks, for example those of one artifact definition. A proposed change
    has several validators, so this event does not mean that all its checks passed: call
    wait_for_proposed_change_checks with the `proposed_change_id` for the result of all of them.
    Infrahub sends this event for artifacts, Generators, repositories and user-defined checks,
    and not for data integrity and schema integrity.
    """


class _ValidatorFailed(_ValidatorEvent):
    """A check of one validator of a proposed change failed.

    A validator is a group of checks, for example those of one artifact definition. Its other checks,
    and the other validators of the proposed change, can still be running: call
    wait_for_proposed_change_checks with the `proposed_change_id` for the result of all of them and
    the reasons of the failures. Infrahub sends this event for artifacts, Generators, repositories
    and user-defined checks, and not for data integrity and schema integrity.
    """


_EVENT_TYPES: dict[str, type[_InfrahubEvent]] = {
    "infrahub.node.created": _NodeCreated,
    "infrahub.node.updated": _NodeUpdated,
    "infrahub.node.deleted": _NodeDeleted,
    "infrahub.branch.created": _BranchCreated,
    "infrahub.branch.rebased": _BranchRebased,
    "infrahub.branch.merged": _BranchMerged,
    "infrahub.proposed_change.approved": _ProposedChangeApproved,
    "infrahub.proposed_change.rejected": _ProposedChangeRejected,
    "infrahub.proposed_change.merged": _ProposedChangeMerged,
    "infrahub.validator.passed": _ValidatorPassed,
    "infrahub.validator.failed": _ValidatorFailed,
}


class _KindFilter:
    """Tells which kinds a subscription to ``kind`` includes: that kind, and those that inherit from it.

    It serves one poll, and reads the schema at the first event of another kind, so a poll checks at
    most once with Infrahub that the cached schema is current. A kind can start to inherit from
    ``kind`` after this check. The poll then leaves out its events, but the next polls read the last
    two minutes again, with a newer schema.
    """

    def __init__(self, ctx: Context, client: InfrahubClient, kind: str, branch: str) -> None:
        self._ctx = ctx
        self._client = client
        self._kind = kind
        self._branch = branch
        self._inheriting: list[str] | None = None

    async def check(self) -> None:
        """Refuse a kind or a branch that does not exist."""
        try:
            await get_cached_kind(self._ctx, self._kind, self._branch, client=self._client)
        except SchemaNotFoundError:
            error, next_step = await kind_not_found(self._ctx, self._client, self._kind, self._branch)
            raise MCPError(code=INVALID_PARAMS, message=format_error(error, next_step)) from None

    async def includes(self, kind: str) -> bool:
        """Return whether an event of a node of ``kind`` is for this subscription."""
        if kind == self._kind:
            return True
        if self._inheriting is None:
            try:
                self._inheriting = await self._read_inheriting(self._branch)
            except BranchNotFoundError:
                # The branch was deleted after this event. The default branch has the nearest schema.
                self._inheriting = await self._read_inheriting(await get_default_branch(self._ctx))
        return kind in self._inheriting

    async def _read_inheriting(self, branch: str) -> list[str]:
        """Return the kinds that inherit from the kind of the subscription on ``branch``: none when it is no generic."""
        # A cached schema can be older than the two minutes that a poll reads again, and an event would be lost.
        schema = await get_cached_branch_schema(self._ctx, branch, client=self._client, revalidate=True)
        return getattr(schema.nodes.get(self._kind), "used_by", [])


def _to_mcp_error(exc: Exception) -> MCPError | None:
    """Return the error that the client receives for ``exc``, or ``None`` when Infrahub did not cause it."""
    if (found := find_infrahub_error(exc)) is not None:
        original, code, message = found
        if isinstance(original, BranchNotFoundError):
            code = INVALID_PARAMS
        elif is_auth_error(original):
            code = _FORBIDDEN
        return MCPError(code=code, message=message)
    if isinstance(exc, GraphQLError):
        reasons = "; ".join(str(error.get("message")) for error in exc.errors)
        message = (
            f"Infrahub did not return its events: {reasons or exc}. "
            "If Infrahub is older than 1.4.0, upgrade it: MCP events need Infrahub 1.4.0 or later."
        )
        return MCPError(code=INTERNAL_ERROR, message=message)
    return MCPError(code=INTERNAL_ERROR, message=str(exc)) if isinstance(exc, ToolError) else None


def _is_temporary(exc: Exception) -> bool:
    """Return whether a later poll can work. The queries of a subscription worked on its first poll."""
    if isinstance(exc, ToolError):
        # ``explain_errors`` does not set the error that Infrahub returned as the cause of its own error.
        cause = exc.__context__ if isinstance(exc.__context__, GraphQLError) else exc.__cause__
        # Without either, the schema cache waits before it tries again after a failure.
        return cause is None or is_outage(cause)
    if isinstance(exc, GraphQLError) and not any("http_status" in (e.get("extensions") or {}) for e in exc.errors):
        # Infrahub before 1.10.0 does not tell whether the error is a failure on its side.
        return True
    return is_outage(exc)


class InfrahubEventsExtension(EventsExtension):
    """The event types of Infrahub, for clients that poll.

    ``events/stream`` is not offered: this server would poll Infrahub in the place of the client, and
    the open request would continue after the token of the user expires.
    """

    def __init__(self, config: ServerConfig) -> None:
        super().__init__(poll_interval_ms=config.event_poll_interval * 1000, push=False)
        self._max_outage = timedelta(seconds=config.event_poll_interval) + _MAX_OUTAGE
        for name, payload in _EVENT_TYPES.items():
            self.event(name)(payload)
            self.reader(payload)(partial(self._read, name, payload))

    async def _read(self, name: str, payload: type[_InfrahubEvent], poll: EventPoll) -> EventBatch:
        """Answer one poll.

        During an outage of Infrahub, a client that polled recently gets no event and the same cursor,
        so that its subscription continues and misses nothing. A new subscription gets the error.
        """
        now = _now()
        cursor = None if poll.cursor is None else Cursor.decode(poll.cursor)
        ctx = get_context()
        try:
            client = get_client(ctx)
        except ToolError as exc:
            raise MCPError(code=_FORBIDDEN, message=str(exc)) from None
        try:
            return await _poll(ctx, client, name, payload, poll, cursor, now)
        except _READ_ERRORS as exc:
            if (error := _to_mcp_error(exc)) is None:
                raise
            if cursor is not None and now - cursor.read_until <= self._max_outage and _is_temporary(exc):
                logger.warning("events_poll_postponed event=%s reason=%r", name, str(error))
                return EventBatch(cursor=poll.cursor)
            # Without its cause, or the retry middleware would repeat the poll.
            raise error from None


async def _poll(  # noqa: PLR0913, PLR0917  # pylint: disable=too-many-arguments,too-many-positional-arguments
    ctx: Context,
    client: InfrahubClient,
    name: str,
    payload: type[_InfrahubEvent],
    poll: EventPoll,
    cursor: Cursor | None,
    now: datetime,
) -> EventBatch:
    arguments = poll.arguments
    kinds: _KindFilter | None = None
    if issubclass(payload, _NodeEvent):
        branch = arguments["branch"] or await get_default_branch(ctx)
        arguments = {**arguments, "branch": branch}
        kinds = _KindFilter(ctx, client, arguments["kind"], branch)
    filters: EventFilters = {"event_type": [name]}
    filters |= {field: [arguments[argument]] for argument, field in payload.FILTERS.items() if arguments[argument]}

    if cursor is None:
        if kinds is not None:
            await kinds.check()
        start = await start_cursor(client, filters, now=now)
        return EventBatch(cursor=start.encode(), truncated=poll.cursor is not None)

    async def select(event: StoredEvent) -> Event | None:
        try:
            data = payload.from_infrahub(event.fields)
        except (LookupError, TypeError, ValueError) as exc:
            # Another version of Infrahub can give an event other fields. Raising here would end every later poll too.
            logger.warning("events_poll_skipped event=%s id=%s reason=%r", name, event.id, str(exc))
            raise UnreadableEventError from exc
        if kinds is not None and not await kinds.includes(event.fields["primary_node"]["kind"]):
            return None
        # Infrahub can filter the merges and rebases by this branch, but not the branches that were created.
        if isinstance(data, _BranchEvent) and data.for_subscription(**arguments) is None:
            return None
        return Event(data=data.model_dump(), event_id=event.id, timestamp=event.time)

    read = await read_events(
        client, filters, cursor, now=now, select=select, max_age_ms=poll.max_age_ms, max_events=poll.max_events
    )
    return EventBatch(events=read.events, cursor=read.cursor.encode(), truncated=read.truncated, has_more=read.has_more)
