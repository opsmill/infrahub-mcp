# 12. MCP Tasks for Operations That Wait for Infrahub

**Status:** Accepted
**Date:** 2026-12-25
**Author:** @bkohler

## Context

An agent that prepares a change needs the result of work that Infrahub does in
the background: a generator run, the checks of a proposed change, and the diff
of a branch. This work takes from a few seconds to many minutes. Many MCP
clients stop waiting for the answer to a request after 60 seconds, which is
[the default of the MCP TypeScript SDK](https://github.com/modelcontextprotocol/typescript-sdk/blob/v1.x/src/shared/protocol.ts).
A tool that waits for the end inside one request then fails for a long run.

The MCP extension `io.modelcontextprotocol/tasks` solves this for a client that
declares it: the server answers a tool call with a task, and the client reads
the result later. Only clients on MCP protocol 2026-07-28 can declare the
extension, and some sessions of those clients do not.

Three facts limit the design:

- FastMCP stores a task together with the HTTP headers of the request that
  started it. In the passthrough modes, these headers contain the caller's
  Infrahub credentials.
- A task can be lost, for example when the server restarts. With a shared
  store, FastMCP runs an interrupted task again from the beginning.
- Infrahub has no single state for "all checks of this proposed change", and
  the mutations that start the checks return no task ID.

## Decision

- **Tasks come from the FastMCP extension, with the state in memory.**
  `InfrahubTasksExtension` in `mcp_tasks.py` always uses `memory://`. The
  caller's headers never leave the server process.
- **One tool starts an operation, and another tool waits for it.**
  `run_generator` starts the generator and returns the ID of the Infrahub task
  at once. It never runs as an MCP task. `wait_for_task`,
  `wait_for_proposed_change_checks` and `get_branch_diff` run as MCP tasks, and
  none of them starts work that must not run twice. A lost MCP task therefore
  never starts a generator a second time, and the agent always has the Infrahub
  ID that it needs to wait again.
- **Tasks are optional.** The three waiting tools use `mode="optional"`. For a
  client that does not declare the extension, the tool waits inside the request
  for up to 50 seconds, then returns `finished: false`, and the agent calls it
  again. Every client gets the same tools and the same results.
- **In the passthrough modes, only the caller that started a task can read,
  update or cancel it.** FastMCP limits a task to its caller only for the
  tokens of an MCP auth provider, which is the `oidc` mode. In the passthrough
  modes, `InfrahubTasksExtension` compares the identity of the caller with that
  of the caller who started the task. Any other caller gets the answer for a
  task that does not exist.
- **The end of the checks is derived from Infrahub's tasks, and their result
  from the validators.** `proposed_change_checks.py` compares the tasks of the
  pipeline with the tasks that the pipeline starts, and requires two equal
  reads before it reports the end. It then reads the validators for the result.

## Consequences

### Positive

- An agent can run a generator, propose the change and report the checks,
  whatever the duration, and with any MCP client.
- Calling a waiting tool again is always safe, so the agent needs no special
  procedure after a cancellation or a lost connection. After a restart,
  `get_branch_diff` needs the name of the branch, because the session branch is
  also kept in memory.
- There is no other service to run, and no caller credential in an external
  store.

### Negative

- A restart of the server ends the tasks that are running and removes the
  finished results. The agent must call the tool again.

- Tasks work with one replica only, unless the load balancer always sends a
  client to the same replica. Session branches have the same limit
  ([ADR 0009](0009-session-branch-key-without-mcp-sessions.md)).

- In `none`, anyone who can reach the server and has the ID of a task can read
  its result or cancel it, because there is no identity to compare. The ID is a
  random string of 43 characters.

- A passthrough caller who changes their token while a task runs can no longer
  read that task.

- The server keeps the caller's headers in memory with the task until the task
  expires, also after the task has ended: by default, 2 hours and 15 minutes
  after the client last read it.

- One server runs at most 200 tasks at the same time, for all callers together.
  Another task waits until one of them ends.

- The middleware runs when the client starts a task, but not around the tool
  while it runs as a task. The waiting tools therefore limit the size of their
  results and translate connection errors themselves, and the audit log and
  `/metrics` record the call but not its result.

- The server requires FastMCP 4.2.11 or later. [Version 4.2.0](https://gofastmcp.com/changelog#v4-2-0)
  added the setting that keeps a finished result for more than 15 minutes.
  [Version 4.2.11](https://gofastmcp.com/changelog#v4-2-11) contains security
  fixes for tasks, and restarts a task worker that stops unexpectedly. Before
  it, the server kept accepting tasks that never ended.

- The code depends on details of Infrahub that are not a stable API. An Infrahub
  release that changes one of them needs a change here:
  - `proposed_change_checks.py`: the names and parameters of the workflows in
    the pipeline, the log line that announces an artifact check, the format of
    the log of a user-defined check, and the rule that Infrahub keeps the
    message of the first run of a generator check or an artifact check.
  - `infrahub_tasks.py`: the last log line of a task.

  The names of the workflows are the same in Infrahub 1.8.0 to 1.12.7, except
  `git-repository-check-import-status`, which exists from 1.12.0.

- Infrahub does not say to which run the internal checks of a repository belong.
  When two runs start within a few seconds of each other and one of these checks
  crashes, the tool can attribute it to the wrong run.

## Alternatives Considered

### Keep the task state in Redis

Redis would let several replicas share the tasks and keep them after a restart.
Rejected because the state of a task contains the caller's credentials, and
because every deployment of the server would need one more service. FastMCP can
encrypt the headers, but not the arguments and results of the tools. The gain is
small: a waiting tool can be called again without any risk.

### Start the operation and wait for it in one task

One `run_generator` tool that waits for the end would be one call instead of
two. Rejected because the client loses the Infrahub ID when it loses the task.
The agent could then only run the generator again, and a second run can delete
nodes.

### Require MCP tasks

With `mode="required"`, a call from a client that does not declare the extension
returns an error. Rejected because those clients would lose the tools
completely.

### Read only the validators to decide whether the checks have ended

Rejected because the tool would report a result too early. Infrahub creates the
validators one after the other, so all the existing ones can be complete while
others do not exist yet. When the checks run again, each validator keeps its
previous result until its own checks start.

## References

- [Limits of MCP tasks](../../docs/docs/use-cases/generators-and-checks.mdx#limits-of-mcp-tasks) for users of the server
- [MCP tasks extension](https://modelcontextprotocol.io/extensions/tasks/overview)
- [ADR 0003](0003-dual-layer-authentication.md) for the authentication modes
- [ADR 0011](0011-core-module-ownership.md) for the ownership of the core modules
