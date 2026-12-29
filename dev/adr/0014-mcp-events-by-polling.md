# 14. MCP Events by Polling

**Status:** Accepted
**Date:** 2026-12-29
**Author:** @bkohler

## Context

An agent often has to wait for something that it did not start: a colleague
merges its proposed change, or another system creates a device in Infrahub.
Without a subscription, the agent learns about it only when it reads Infrahub
again, for example because the user asks for it.

The MCP extension `io.modelcontextprotocol/events` solves this for a client that
supports it. The client subscribes to an event type, with arguments, and gives
each event to the agent. The extension defines
[three delivery modes](https://modelcontextprotocol.io/extensions/events/overview#delivery-modes),
and a server chooses which ones it offers:

- Poll: the client asks for new events at an interval.
- Push: the client keeps a request open, and the server sends events on it.
- Webhook: the client registers a callback URL, and the server sends events to it.

Infrahub records an event for each change and returns them with the GraphQL
query `InfrahubEvent`. The measurements in this record were made with
Infrahub 1.12.7, the only version that was tested. These facts limit the design:

- Infrahub does not check whether the account can view the node of an event. Its
  documentation says that
  [the permission framework is set aside for the activity log](https://docs.infrahub.app/deploy-manage/run-observe/activity-log),
  which contains the same events. In a test, an account without a group received
  every node event, and a direct query returned the values of the attributes to
  it. The same account received `PERMISSION_DENIED` when it read the node.
- Infrahub stores an event after the change, and not always in the order of the
  changes. A single change took up to about 6 seconds, and a merge of
  3,000 nodes up to 24 seconds. After the task manager was stopped for 55 seconds,
  events were stored up to 81 seconds late.
- The query sorts events by time only, and returns at most 50 of them. Its
  `offset` cannot continue reliably between events that have the same time,
  because their order is not fixed.
- The query has no filter for the kind of a node.
- Infrahub stores its events in Prefect, which
  [keeps them for 7 days by default](https://docs.prefect.io/v3/advanced/database-maintenance).
  An administrator can change this.
- The argument that sorts events from the oldest to the newest exists from
  Infrahub 1.4.0.

## Decision

- **Clients receive events by polling only.** `InfrahubEventsExtension` in
  `mcp_events.py` offers `events/poll`, and neither push nor webhook. Each poll
  is a normal MCP request, so authentication, the rate limit and the audit log
  apply to it as they do to a tool call.
- **Each poll reads `InfrahubEvent` as a tool call of the same caller would**:
  with the credentials of the caller in the passthrough modes, and with the shared
  account of the server in `none` and `oidc`. The server stores no event, no
  subscription and no credential of the caller between two polls.
- **An event type keeps the name that Infrahub gives it**, such as
  `infrahub.node.created`. An administrator finds the same name in the activity
  log, in the webhooks and in the documentation of Infrahub.
- **A payload identifies what was changed, and never contains the value of an
  attribute.** It contains IDs, kinds, the name of the branch, the account, and
  for an update the names of the attributes and relationships. Infrahub does not
  check view permissions for events, so a value in the payload could reach a user
  who cannot view the node. The agent reads the node with a tool, where Infrahub
  checks the permissions. The query does not ask for the values, so they do not
  reach the MCP server either.
- **A poll returns every event that Infrahub has stored until now.** An event
  therefore usually arrives at the first poll after Infrahub stored it.
- **A poll also reads the last 2 minutes again**, and skips the events that the
  client already has. A later poll therefore returns an event that Infrahub stored
  up to 2 minutes late. 2 minutes are about five times the delay of the merge of
  3,000 nodes, and longer than the 81 seconds after the stop of the task manager.
  Such an event arrives after later ones: the specification of the extension says
  that [clients should tolerate events out of order](https://modelcontextprotocol.io/seps/3415-events-extension#ordering-and-delivery-guarantees).
- **The cursor contains the whole position of a subscription**, and the client
  keeps it. It contains the start of the period that is read again, the time until
  which every stored event was read, and the events of this period that the client
  already has. When a poll stopped before the last event, it also contains where the
  next one continues. A cursor that the server cannot read starts the subscription
  again from now, and the answer reports `truncated`.
- **The server says when an event may be missing.** It sets `truncated` in these
  cases:
  - Infrahub has already deleted the events of the time of the cursor. The server
    checks this only when the cursor is more than one hour old.
  - The client asked for recent events only, with `maxAgeMs`, and the server has
    not yet read all the events before that age.
  - More than 1,000 events match the subscription within 2 minutes. The server then
    reads a shorter period again, because the cursor names at most 1,000 events.
  - 50 events or more have the same time. The server continues after this time,
    because `offset` could return an event twice or leave one out. This is not
    expected, because Infrahub records the time in microseconds.
  - An event does not have the fields that the server expects. The server skips
    this event and logs a warning, because an error would stop every later poll at
    the same event.
- **An outage of Infrahub does not end a subscription.** For the poll interval
  plus 5 minutes, counted from the time until which the events were read, a poll
  returns no event and the same cursor, and the server logs a warning. After that
  time, and for a new subscription, the poll returns the error. When Infrahub
  refuses the credentials, the poll returns the error at once.

## Consequences

### Positive

- An agent can continue after a person merged its proposed change, or react to a
  new node, without a message from the user.
- A subscription continues after a restart of the MCP server, and with several
  replicas. The load balancer can send each poll to another replica.
- Events work over stdio and HTTP, in every authentication mode and in read-only
  mode.
- When the credentials of a caller are no longer accepted, their next poll fails.
  No other process continues to read events for them.

### Negative

- Clients that support only push or webhook cannot subscribe. In the
  [client matrix](https://modelcontextprotocol.io/extensions/client-matrix) of
  2026-12-29, these host applications are ChatGPT, OpenClaw and Hermes Agent
  (webhook), and OpenCode and Docker Agent (push).
- An event usually arrives after the time that Infrahub needs to store it plus at
  most the poll interval: with the default interval, less than 40 seconds after the
  change.
- An event that Infrahub stores more than 2 minutes late is missed, and the server
  cannot report it. There are two possible causes:
  - The task manager of Infrahub was stopped for longer than about one minute while
    nodes were changed.
  - A very large merge. Infrahub stored about 100 events per second, and the events
    of a merge of 3,000 nodes up to 24 seconds late. If the delay grows in proportion
    to the number of nodes, it reaches 2 minutes with about 15,000 nodes. This is a
    calculation, and was not tested. The server reports `truncated` to a subscription
    that matches more than 1,000 events of such a merge, so the loss without a notice
    concerns a subscription that matches few of them.
- When the clock of the MCP server is ahead of the clock of Infrahub, a
  subscription can miss the changes made directly after its start, for as long as
  the difference. The 2 minutes that are read again become shorter by the same
  difference: with a clock that is 30 seconds ahead, a subscription can miss an
  event that Infrahub stores more than 90 seconds late.
- For about 2 minutes after a burst of changes, a subscription reads the events of
  these changes again at each interval, with one query for each 50 events:
  - A subscription that matches the events reads at most about 1,000 of them again,
    because the cursor names at most 1,000 events.
  - A subscription to the nodes of another kind on the same branch reads all of them
    again, because Infrahub cannot filter by kind and the cursor does not name these
    events. After a merge of 3,000 nodes, it sent 62 queries in 7 polls at each
    interval, and the subscription that matched the events sent 21 queries in 3 polls.
- The cursor becomes longer with the number of events of the last 2 minutes, up to
  1,000 events. When more events match a subscription within 2 minutes, the period
  that is read again contains only the newest 1,000. An earlier event that Infrahub
  stores later is then missed.
- Every poll sends at least one query to Infrahub, also when nothing was changed.
  The load increases with the number of subscriptions.
- Because Infrahub cannot filter by kind, a poll for one kind reads the node
  events of every kind on the branch. After about 500 events, the poll returns
  what it found, and tells the client that it can poll again at once.
- A subscriber learns the ID, the kind and the branch of a node that was changed,
  and the names of the changed attributes and relationships, also when their
  account cannot view this node.
- The agent needs a second request to read the values, and the node can have
  changed again in the meantime.
- After a merge, Infrahub sends one event on the default branch for each node that
  the merge changed there, so an agent that subscribes to both branches receives
  the changes twice. After a rebase, it sends one event on the rebased branch for
  each node that is different from the default branch, also when it already sent an
  event for these changes. In a test, the second rebase of a branch also sent
  `infrahub.node.deleted` for a node that was created and deleted on this branch.
- In `none` and `oidc`, the shared account of the server reads the events, so
  every user can subscribe to the same ones.
- An event can contain text that other people wrote: the name of a branch or of
  an account. The client must not treat it as an instruction.
- `fastmcp-events` is experimental: its documentation says that the API may
  change in any release without a deprecation period. `pyproject.toml` therefore
  accepts only the 4.2 releases of FastMCP, from 4.2.12.
- The code depends on the names and the fields of Infrahub's events, and on the
  time that Infrahub needs to store them. An Infrahub release that changes one of
  them needs a change in `infrahub_events.py` or `mcp_events.py`. In the source of
  Infrahub 1.4.0, the query of the events has the arguments and the fields that
  the server uses, but the server was not tested with a version other than 1.12.7.

## Alternatives Considered

### Leave the most recent events for the next poll

The first implementation read only the events that were at least 15 seconds old,
and never read a period again. Rejected because of a test with a merge of
3,000 nodes: Infrahub stored 1,288 of the 3,000 events more than 15 seconds late,
when the cursor could already be after them. The client did not receive such an
event, and the server did not report `truncated`. A longer time would make every
event arrive later, also after a single change.

### Push

With `events/stream`, the client would receive an event without a poll of its
own. Rejected because the MCP server would then poll Infrahub in the place of
the client, so an event would not arrive sooner. An open request also continues
after the access token of an `oidc` user expires. Each subscription would need
an open connection to one replica. A delivery mode can be added later without a
change for the clients that poll.

### Webhook

With `events/subscribe`, the server would send each event to a URL of the
client. ChatGPT, OpenClaw and Hermes Agent support only this mode. Rejected
because the server would have to store the subscriptions, and in the passthrough
modes also the credentials of each caller, to read events while no request is
open. The server would also have to send requests to addresses that callers
choose. The specification
[does not allow webhooks without authentication](https://modelcontextprotocol.io/seps/3415-events-extension#subscription-identity),
so the `none` mode could not offer them.

### Receive the webhooks of Infrahub into a shared log

Infrahub can send its events to an HTTP endpoint with a
[webhook](https://docs.infrahub.app/webhooks/overview). The MCP server could
store them in a log, and answer each poll from it. Events would arrive sooner,
and Infrahub would receive fewer queries. Rejected for these reasons:

- The events would not be read with the credentials of the caller, so the server
  would have to decide itself who can receive which event.
- An administrator would have to configure a webhook in Infrahub, and Infrahub
  would have to reach the MCP server. This is not possible with stdio.
- Several replicas would need a shared store, and every deployment one more
  service.
- The server would miss the events that Infrahub sends while it is stopped.

### One event type for all changes of a node

One `node.changed` event type, with the action as an argument, would replace
three event types. Rejected because its name would not exist in Infrahub, and
because the payloads differ: only an update has the names of the changed
attributes and relationships. A client subscribes to each action that it needs.

## References

- [React to changes in Infrahub](../../docs/docs/use-cases/react-to-changes.mdx) for users of the server
- [MCP events extension](https://modelcontextprotocol.io/extensions/events/overview) and its specification, [SEP-3415](https://modelcontextprotocol.io/seps/3415-events-extension)
- [Events of Infrahub](https://docs.infrahub.app/reference/infrahub-events/overview)
- [ADR 0003](0003-dual-layer-authentication.md) for the authentication modes
- [ADR 0012](0012-mcp-tasks-for-long-operations.md) for work that the agent starts itself and waits for
