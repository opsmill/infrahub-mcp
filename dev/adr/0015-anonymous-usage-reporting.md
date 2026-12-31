# 15. Anonymous Usage Reporting

**Status:** Accepted
**Date:** 2026-12-30
**Author:** OpsMill

## Context

OpsMill does not know which tools of the MCP server are called, how often, and in which
mode operators run the server
([issue 137](https://github.com/opsmill/infrahub-mcp/issues/137)). The Prometheus metrics
and the OpenTelemetry spans stay with the operator, so they do not answer these questions.

Usage reports must meet these constraints:

- They are anonymous, and the list of reported fields is public. It was announced in
  [the scope comment on issue 137](https://github.com/opsmill/infrahub-mcp/issues/137#issuecomment-7309266041).
- The operator can turn them off with one setting, and can read a report before allowing it.
- They never delay the start of the server or a tool call, and never make a tool call fail.
- On stdio, a process often runs for less than 24 hours. The report sent at shutdown is then
  the only one with usage counts, and MCP SDK clients kill a stdio server 2 seconds after
  they close its standard input.

## Decision

`telemetry.py` builds and sends the reports. `UsageTelemetryMiddleware` in `middleware.py`
counts the tool calls and the sessions.

- **Reporting is on by default.** `INFRAHUB_MCP_TELEMETRY_OPTOUT=true` turns it off, as
  `INFRAHUB_TELEMETRY_OPTOUT` does for Infrahub. The MCP server reads only its own setting,
  because it can run on another machine and have another operator than Infrahub. With the
  opt-out on, the server does nothing, except at log level `debug`: it then builds the
  same reports and logs them, but sends nothing and creates no identifier file.
- **The startup line is written at every log level.** It says that reporting is on and names
  the opt-out. The announcement promises this line without a condition, so
  `INFRAHUB_MCP_LOG_LEVEL` does not suppress it.
- **The `UsageReport` model is the complete list of fields.** It rejects any other field. A new
  field needs a public announcement first. No field may be a float, because the endpoint
  computes the checksum from the parsed JSON.
- **The model checks the two values that come from Infrahub.** Any system can answer at
  `INFRAHUB_ADDRESS`, so these values could contain a name or an address. The model
  sends a deployment ID only when it is a UUID, and of the version only the public part of a
  PEP 440 version, without the local part after `+`. The version can have at most three numeric
  parts, because an IPv4 address has four and must not pass as a version. The model replaces any
  other value with `null`. An answer without a valid deployment ID is a failed read, as an answer
  without a deployment ID is: the server reports nothing from it and reads the values again after a
  later successful tool call.
- **The envelope is the one of Infrahub** (`kind`, `payload_format`, `data`, `checksum`), so the
  same endpoint service receives both products.
- **The middleware is registered directly after `MetricsMiddleware`**, outside
  `OTelTracingMiddleware` and the error handling. It therefore records a refused call
  (missing credentials in the passthrough modes, missing scope, rate limit) as a failed call, and a
  retried call as one call. In the `oidc` mode, a request without valid credentials is refused with
  HTTP status 401 before it reaches the middleware, so it is not recorded.
  A call is recorded when it completes, so `calls` and `failed_calls` of one call are always in
  the same report. Only the names of tools that are registered on the server are recorded,
  because a client can send any text as a tool name. In read-only mode the write tools are not
  registered, so a call of a write tool is not recorded.
- **A call that runs as an MCP task is recorded once, when the task starts, as a call that did not
  fail.** The middleware runs when the client starts the task, but not when the task ends
  ([ADR 0012](0012-mcp-tasks-for-long-operations.md)). At the start, it receives a
  `CreateTaskResult` and not the result of the tool, so a failure in the task is not recorded.
  The audit log and `/metrics` record these calls in the same way. The start of a task does not
  start the read of the deployment ID of Infrahub, because it is not known yet whether the call
  succeeds. The `tasks/*` requests that read or cancel a task are not tool calls and are not
  recorded.
- **Sessions are counted only when the count is right.** On stdio, one process is one session.
  On streamable HTTP, the count is the number of `initialize` requests that opened a session. A
  client can send `initialize` again in the same session, and this request is not counted.
  When a tool call in the period had no session identifier issued by the transport (stateless
  HTTP, or protocol version 2026-07-28, see
  [ADR 0009](0009-session-branch-key-without-mcp-sessions.md)), the report contains `null`.
- **The installation has its own random identifier**, stored in the data directory of the
  user. Several stdio processes can start at the same moment, so the file is published
  atomically and all of them use the same identifier. When the file cannot be stored, the
  identifier is valid for the process only and `mcp_deployment_id_stored` is `false`.
- **All blocking work runs in daemon threads with synchronous clients**: the HTTP request to
  the endpoint, the read of the Infrahub deployment ID with the synchronous SDK client, and
  the access to the identifier file. The interpreter does not wait for a daemon thread at
  exit. Each report is sent once, and a failed send is dropped. The SDK client is also created in
  the thread, because it then loads the TLS certificates from disk, which can take long. A request
  only provides the SDK settings: `get_client_config()` in `connection.py`. The SDK client for this read
  ignores the SDK settings that print or record requests, because on stdio the standard output must
  contain only MCP messages.
- **The report at shutdown has a budget of 1.5 seconds**, protected from cancellation, so that
  it is sent before an MCP client kills the process.
- **`SIGTERM`, and on stdio also `SIGINT`, start the last report.** Without a handler, the last report
  is lost or late in these cases:
  - `SIGTERM` on stdio ends the process at once.
  - `SIGTERM` on streamable HTTP ends the process after uvicorn has closed its connections, because
    uvicorn then puts the earlier handler back and raises the signal again.
  - `SIGINT` on stdio stops the server, but the lifespan exits only when the MCP client closes the
    standard input or sends another message, because a thread reads the standard input. The server does
    not answer this message. The client can end the process before that. On streamable HTTP, uvicorn
    stops the server after `SIGINT` and the lifespan exits, so no handler is needed.
- **A signal is taken over only when it stops the server.** Nothing is reported after the last
  report, so the calls of a server that continues to run would be missing. In every other case the
  handler of the signal is not touched, and the last report is sent when the lifespan exits:
  - A program that runs this server and handles `SIGTERM` itself keeps its own handlers for both signals.
  - `SIGINT` is taken over only from the handler of `asyncio.run`, and only when this handler cancels the
    task that runs the server. This is the case for `infrahub-mcp` and `fastmcp run`, with and without
    uvloop. A program that has its own handler, or that runs the server in another task (for example with
    `Client(mcp)`), can continue after `SIGINT`.
  - Python's own handler of `SIGINT` is not taken over either. It stops the event loop with a
    `KeyboardInterrupt`, so no report could be sent at that moment, and a program can catch the
    exception and run the event loop again.
  - `SIGTERM` is not taken over in process 1 of a container, where it has no effect by default. On
    streamable HTTP, uvicorn handles the signal and the lifespan exits. On stdio, the server continues to
    run. When `docker stop` then ends the container with `SIGKILL`, the last report is lost.
- **The signals keep their effect.** After the report, or after 1.5 seconds, the server ends
  itself with `SIGTERM`, and `SIGINT` runs the handler that was there before, so the exit status
  does not change. The handlers are installed only when reporting is active and in the main thread.
  A handler that a program installs later stays in place when the server stops. No other signal
  starts the last report, for example `SIGHUP` when a terminal is closed. On Windows, another
  process ends the server without a signal, so there is no last report in that case.
- **In the passthrough modes, the deployment ID of Infrahub is read with the credentials of a
  request**, after a successful tool call. The startup report contains `null`. The
  credentials are not kept after the read.
- **Containers keep the identifier in a named volume.** The published `docker-compose.yml`
  defines it, and `development/Dockerfile` creates the directory with the `app` user as owner,
  because Docker gives a new named volume the owner of the directory it is mounted on.
- **`development/docker-compose.yml`, `invoke ui` and the generation of `CAPABILITIES.md` set the
  opt-out**, because they do not run an installation.

## Consequences

### Positive

- OpsMill can count installations and tool calls, and match them with the reports of the
  connected Infrahub instance through its deployment ID.
- An operator can compare the log at debug level with the public list of fields.
- A server without Internet access works as before: the failed send is visible only at debug
  level.

### Negative

- A dropped report loses its counts, because the counters restart when a report is built.
- `failed_calls` does not contain the failures of the tools that run as MCP tasks. For the tools that
  wait for Infrahub, its value therefore depends on whether the MCP client supports MCP tasks.
- When Infrahub is accessed with a user name and password, each read of the deployment ID logs
  in once more, because it uses a new synchronous client.
- Stopping the server can take up to 1.5 seconds longer.
- With version 0.2.0 of the `infrahub-mcp` Helm chart, the identifier cannot be stored: the
  root file system is read-only and the chart has no value that adds a volume. Each start of
  the container then has a new identifier.
- A program that connects to the server in the same process, with `Client(mcp)`, is reported with the
  transport `streamable-http`, and `sessions_opened` is `null` in each report with a tool call. In
  this case FastMCP gives the server neither the name of a transport nor a session identifier.

### Neutral

- An operator who opted out of the reports of Infrahub must also set the opt-out of the MCP
  server.

## Alternatives Considered

### Extend `MetricsMiddleware`

Count the tool calls in the counters that already back `/metrics`. Rejected: these counters
are grouped by MCP method and not by tool, they are never reset, and they are always on. A
report needs counts per tool since the previous report, and an operator who opts out must not
have code that collects them. A change of the operator's metrics would also change the
reports.

### Send with the asynchronous HTTP client

Use `httpx.AsyncClient` and the asynchronous SDK client in the event loop. Rejected: the event
loop resolves host names in worker threads that the interpreter waits for at exit. In a
measurement, a host name lookup that did not answer kept the process alive for 12 seconds,
longer than an MCP client waits.

### Forward the usage through the report of Infrahub

Store the counts in Infrahub, which adds them to its own usage report. Rejected: this needs a
change in Infrahub and works only with Infrahub versions that contain it. The usage of an MCP
server would also depend on the opt-out of Infrahub, and the MCP server would write to
Infrahub, which the credentials of a read-only account do not allow.

### Count sessions in other ways

When the transport issues no session identifier, count the distinct callers, or start a new
session after a period without calls. Rejected: one caller can have several conversations at
the same time, and all clients of a server in the `none` mode are the same caller. Both
numbers would be estimates that a reader of the reports cannot tell apart from a count.
`null` says that the number is not known.

## References

- [Reported fields and operator instructions](../../docs/docs/references/telemetry.mdx)
- [ADR 0002](0002-middleware-stack-ordering.md) for the order of the middleware
- [ADR 0009](0009-session-branch-key-without-mcp-sessions.md) for requests without an MCP session
- [ADR 0012](0012-mcp-tasks-for-long-operations.md) for the tools that run as MCP tasks
