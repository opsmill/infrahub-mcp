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
query `InfrahubEvent`. Six facts about these events limit the design:

- Infrahub does not check whether the account can view the node of an event. Its
  documentation says that
  [the permission framework is set aside for the activity log](https://docs.infrahub.app/deploy-manage/run-observe/activity-log),
  which contains the same events. The query can return the values of attributes.
- Infrahub stores an event up to about 5 seconds after it happened, so a later
  event can be readable before an earlier one.
- The query sorts events by time only, and returns at most 50 of them.
- The query has no filter for the kind of a node.
- Infrahub stores its events in Prefect, which
  [keeps them for 7 days by default](https://docs.prefect.io/v3/advanced/database-maintenance).
  An administrator can change this.
- The argument that sorts events from the oldest to the newest exists from
  Infrahub 1.6.0.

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
- **The cursor contains the whole position of a subscription**: a time, and the
  IDs of the events of that time that the client already has. The client keeps
  it. A cursor that the server cannot read starts the subscription again from
  now, and the answer reports `truncated`.
- **A poll leaves the events of the last 15 seconds for the next poll.** Without
  this delay, the cursor could pass an event that Infrahub has not stored yet.
- **The server says when an event may be missing.** It sets `truncated` in these
  cases:
  - Infrahub has already deleted the events of the time of the cursor. The server
    checks this only when the cursor is more than one hour old.
  - The client asked for recent events only, with `maxAgeMs`.
  - 50 events or more have the same time. No query can return the ones after the
    first 50. This is not expected, because Infrahub records the time in
    microseconds.
  - An event does not have the fields that the server expects. The server skips
    this event and logs a warning, because an error would stop every later poll at
    the same event.
- **An outage of Infrahub does not end a subscription.** For the poll interval
  plus 5 minutes, a poll returns no event and the same cursor, and the server
  logs a warning. After that time, and for a new subscription, the poll returns
  the error. When Infrahub refuses the credentials, the poll returns the error at
  once.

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
- An event arrives at least 15 seconds after the change, and at most the poll
  interval plus 15 seconds when the client follows the interval.
- Almost every poll sends a query to Infrahub, also when nothing was changed. The
  load increases with the number of subscriptions.
- Because Infrahub cannot filter by kind, a poll for one kind reads the node
  events of every kind on the branch. After about 500 events, the poll returns
  what it found, and tells the client that it can poll again at once.
- A subscriber learns the ID, the kind and the branch of a node that was changed,
  and the names of the changed attributes and relationships, also when their
  account cannot view this node.
- The agent needs a second request to read the values, and the node can have
  changed again in the meantime.
- An event that Infrahub stores more than 15 seconds late can be missed, and the
  server cannot report it. The same happens when the clock of the MCP server is
  more than about 10 seconds ahead of the clock of Infrahub.
- After a merge, Infrahub reports each change of the branch again on the default
  branch, so an agent that subscribes to both branches receives both events.
  After a rebase, it reports on the rebased branch each change that comes from the
  default branch.
- In `none` and `oidc`, the shared account of the server reads the events, so
  every user can subscribe to the same ones.
- An event can contain text that other people wrote: the name of a branch or of
  an account. The client must not treat it as an instruction.
- `fastmcp-events` is experimental: its documentation says that the API may
  change in any release without a deprecation period. `pyproject.toml` therefore
  accepts only the 4.2 releases of FastMCP, from 4.2.12.
- The code depends on the names and the fields of Infrahub's events, and on the
  time that Infrahub needs to store them. An Infrahub release that changes one of
  them needs a change in `infrahub_events.py` or `mcp_events.py`.

## Alternatives Considered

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
