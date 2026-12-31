# MCP Server Architecture

Overview of the infrahub-mcp server architecture. For coding standards,
see `../guidelines/python.md`.

## Server Initialization

Entry point: `src/infrahub_mcp/server.py`

The server is built on **FastMCP** and follows its composition pattern:

1. `load_config()` reads `INFRAHUB_MCP_*` env vars into a frozen
   `ServerConfig` (pydantic-settings).
2. `create_auth_provider()` builds an OIDC proxy if `auth_mode=oidc`.
3. `FastMCP(...)` is constructed with name, version, auth provider,
   and lifespan.
4. `configure_middleware(mcp, config)` attaches the middleware stack.
5. `InfrahubTasksExtension` is added, so that a tool can run as an MCP task.
6. Sub-applications are mounted (resources, prompts, read tools, then
   write tools unless read-only mode is on).
7. ASGI middleware wraps the app for HTTP-level concerns.

### Lifespan

`app_lifespan()` loads the `.env` file, checks the Infrahub connection
variables with `connection.validate_startup()`, and creates the shared
`InfrahubClient` with `connection.create_shared_client()` (no client in
passthrough auth modes). It yields an `AppContext` that holds the client, the
configuration and the `SessionBranches` state. Tools and resources read it with
`context.get_app_context(ctx)`. It also holds the process-wide branch schema
cache and its per-branch locks, which `schema_cache.py` manages, and
`telemetry`, the `TelemetryReporter` in which `UsageTelemetryMiddleware` counts
the tool calls and the sessions. `telemetry` is `None` when the server builds no
usage reports. `telemetry.usage_reporting()` provides it and runs for the whole
lifespan (see [Usage Reporting](#usage-reporting)).

A tool that runs as an MCP task has no request, so the lifespan also publishes
the `AppContext` in a `ContextVar`, which `get_app_context(ctx)` reads in that
case. `AppContext.stopping` is set when the server stops, and ends the tool
calls that wait for Infrahub.

### Session-branch state (per caller, bounded)

`AppContext` is shared by all callers for the process lifetime, so the active
session branch must **not** be a single value on it. Instead
`SessionBranches` in `session_branch.py` holds two `OrderedDict` maps (branch
name, and a per-key `asyncio.Lock`) keyed by the string from `_session_key()`. From MCP protocol version 2026-07-28 each request
gets a new session object, so the key joins an HMAC-SHA-256 digest of the
authenticated caller (`get_caller_identity()` in `auth.py`) and the session id
that the transport issued (`Connection.session_id`, set only for stateful
streamable-HTTP sessions; the raw `mcp-session-id` header is not trusted),
caller first so one caller's session id never reaches another caller's branch.
The transport checks the session owner only in `oidc` mode, so the caller part
is what isolates passthrough callers.
With neither, the key is `process` (correct for stdio, where one process serves
one client). Storing or reading a branch marks its key as most recently used.
The branch map keeps at most 1024 keys and drops the least recently used key
first; the lock map drops only locks that no task holds or waits for. A reset/recovery for one key never touches
another. See [ADR 0009](../adr/0009-session-branch-key-without-mcp-sessions.md).

`session_branch.resolve_session_branch()` validates the cached branch before reuse via a
single `client.branch.get()`: a `BranchNotFoundError` (deleted) or a
`BranchStatus` of `MERGED`/`DELETING` (present but read-only) clears the entry
and provisions a fresh branch, warning the caller with the old and new names.
A read-only/merged error surfacing during the write is recovered too, but only
after re-confirming via `branch.get()` that the branch is actually merged/deleted
(so an unrelated read-only *attribute* error never clears a valid branch); on a
confirmed-stale branch the session entry is cleared and a retryable error returned.
`reset_session_branch`
is the explicit operator override (reset to fresh, or switch to a named branch —
created when the name matches `branch_pattern`). See
[ADR 0007](../adr/0007-per-session-branch-recovery-and-reset.md).

## Core modules

Each of these modules in `src/infrahub_mcp/` owns one concern that tools,
resources and middleware share:

- `context.py`: the `AppContext` dataclass, `get_app_context()`, which
  returns it from a FastMCP `Context`, and `runs_as_task()`, which tells whether
  the tool runs as an MCP task. `validated_session_id()` returns the MCP
  session id that the transport issued for a request, if any, and
  `is_session_initialized()` tells whether that session is already initialized.
- `session_branch.py`: the session-branch lifecycle. It keys each caller's
  branch, creates it on the first write, checks it before reuse, recovers it
  after a merge or deletion, and resets or switches it. The state lives in
  `SessionBranches`.
- `connection.py`: the only module that reads `INFRAHUB_ADDRESS`,
  `INFRAHUB_API_TOKEN`, `INFRAHUB_USERNAME` and `INFRAHUB_PASSWORD` from the
  environment (`env_get()`, `infrahub_address()`). It also checks them at
  startup and returns the Infrahub client for a request (`get_client()`) or
  only its SDK settings (`get_client_config()`).
  `resolve_client()` lets a schema read reuse that request's client, and
  `get_default_branch()` caches the name of the default branch on `AppContext`.
- `infrahub_errors.py`: what each error of `infrahub-sdk` and `httpx` means.
  `infrahub_error_message()` returns the text of every error that has the same
  cause and the same next step in all tools: Infrahub does not answer, refuses
  the credentials or limits the number of requests, or the branch does not
  exist. `InfrahubConnectionMiddleware` replaces these errors with this text for
  a request, and `infrahub_client()` in `mcp_tasks.py` does it for an MCP task.
  A tool catches one of them only when its text must say more: `run_generator`
  says that the generator may have started, `node_upsert` says which fields are
  saved, and `get_branch_diff` says how to read the diff later. The module also
  says after which errors a wait continues (`is_outage()`), it is not known
  whether a mutation ran (`ANSWER_LOST_ERRORS`, `may_have_run()`), and Infrahub
  did not confirm the credentials (`is_auth_error()`).
- `errors.py`: the errors that need a next step from the tool.
  `explain_errors()` wraps the requests of a tool, and turns the GraphQL error
  that Infrahub returns into a tool error with a remediation hint. For a write
  on the session branch, `explain_write_errors()` in `session_branch.py` also
  clears a session branch that was merged, so that the next write creates a new
  one. `raise_tool_error()` raises the errors that the tool finds itself, and
  `check_graphql_document()` applies the GraphQL document policy of
  `query_graphql` and `mutate_graphql`. Both it and `refused_value()`, which
  checks the values that `node_upsert` saves, refuse the merge of a proposed
  change, because Infrahub merges when an update sets `state` to `merged`,
  whichever tool sends it. They also refuse an attribute whose value is the text
  of a mutation, which Infrahub could run later. `refuse_unquoted_text()`
  refuses an identifier, a filter or a search text that starts with `$`,
  because infrahub-sdk treats it as a GraphQL variable, and the key of an
  object that is not a GraphQL name.
- `schema.py`: `build_filter_list()` and `get_filter_list()` compute the filter
  names that `get_nodes` accepts for a kind, in one place. `kind_not_found()` and
  `resolve_kind_schema()` handle an unknown schema kind. Schema reads go
  through `schema_cache.py` so tools and resources share the same branch
  snapshot while passthrough callers are validated with their own client.
- `node_data.py`: which entries of the `data` of `node_upsert` are attributes and
  which are relationships, and the ID of each peer. See
  [ADR 0013](../adr/0013-node-upsert-adds-peers.md).
- `mcp_tasks.py`: everything about MCP tasks. `InfrahubTasksExtension` sets how
  long a result is kept and who can read a task, `infrahub_client()` yields the
  caller's client in a request and in a task, and `Wait` limits how long one
  tool call waits and reports its progress.
- `infrahub_tasks.py`: the state, last message and error lines of a task of
  Infrahub's task manager. These tasks are not MCP tasks.
- `proposed_change_checks.py`: when the checks of a proposed change have ended,
  and their result.
- `branch_diff.py`: updating the diff of a branch, and one page of it in a
  shorter form than the GraphQL response.
- `telemetry.py`: the anonymous usage reports, described in
  [Usage Reporting](#usage-reporting).

`utils.py` holds only `get_node_label()` and `convert_node_to_dict()`.

## MCP tasks

`wait_for_task`, `wait_for_proposed_change_checks` and `get_branch_diff` wait for
work that Infrahub does in the background. They are registered with
`task=RUNS_AS_TASK`, so the way the tool runs depends on the client:

- **The client declares `io.modelcontextprotocol/tasks`.** FastMCP answers with a
  task and runs the tool in a worker in the same process. The tool waits for up
  to `task_timeout` seconds.
- **The client does not declare it.** The tool runs inside the request and waits
  for up to `REQUEST_WAIT_SECONDS`.

A tool that can run as a task follows these rules:

- It gets its client from `infrahub_client(ctx)` and not from `get_client(ctx)`,
  because the `ContextVar` values that the ASGI middleware sets do not exist in
  the worker.
- It never waits for Infrahub directly, so that it ends when the server stops:
  - `Wait.pause()` to sleep, up to the time limit.
  - `Wait.query()` for a GraphQL request that is safe to send again. It returns
    `None` during a short Infrahub outage.
  - `Wait.query_until_answer()` for a query whose answer the tool needs. It sends
    the query again until the time limit.
  - `Wait.until_stopping()` for any other request to Infrahub.
- It limits the size of its own result. No middleware runs around the tool in
  the worker.
- It starts nothing that must not run twice. A tool that starts an operation,
  such as `run_generator`, returns the Infrahub ID and does not wait.

See [ADR 0012](../adr/0012-mcp-tasks-for-long-operations.md).

## Middleware Stack

Defined in `src/infrahub_mcp/middleware.py`. Composed once at startup
via `configure_middleware()`.

**Built-in FastMCP middleware:**

- `StructuredLoggingMiddleware` — structured log output
- `DetailedTimingMiddleware` — request duration tracking
- `ResponseCachingMiddleware` — TTL-based caching for schema/list ops
- `PingMiddleware` — HTTP session keep-alive
- `DereferenceRefsMiddleware` — JSON Schema `$ref` resolution
- `AuthMiddleware` — OAuth scope enforcement

The full order (18 layers, outermost first) and which layers are
conditional are recorded in
[ADR 0002](../adr/0002-middleware-stack-ordering.md).

**Custom middleware:**

- `RequestIdMiddleware` — generates a request ID and logs it in the
  `request_start` and `request_end` records of each request (outermost
  layer)
- `OTelTracingMiddleware` — OpenTelemetry spans, when
  `INFRAHUB_MCP_OTEL_ENABLED` is on
- `TaskAwareRateLimitingMiddleware` — subclass of `RateLimitingMiddleware`
  that does not count the requests that read or cancel an MCP task
- `TokenPassthroughMiddleware` — rejects requests without forwarded
  credentials in the passthrough auth modes (fail-closed)
- `ToolResultErrorHandlingMiddleware` — subclass of `ErrorHandlingMiddleware`
  that keeps `tools/call` errors as tool results: a `ToolError`, invalid
  arguments and an OIDC scope denial return a tool result with
  `isError: true`, and an unknown tool returns JSON-RPC `-32602` (in OIDC
  mode `AuthMiddleware` rejects it first as an `isError` result; in
  read-only mode `ReadOnlyMiddleware` returns `-32601`). These errors are
  logged at `WARNING`, because the call caused them, not a server fault
- `SafeRetryMiddleware` — subclass of `RetryMiddleware` that retries only
  tools annotated as idempotent or read-only, except the tools that can run
  as an MCP task, because a retry would start their wait again
- `StrictResponseLimitingMiddleware` — subclass of
  `ResponseLimitingMiddleware` that rejects an oversized tool response with
  a `ToolError` instead of truncating it; for a successful write result,
  the error says the change was applied and the tool must not be called
  again
- `ReadOnlyMiddleware` — blocks tools tagged `"write"` in read-only mode
- `AuditMiddleware` — logs every tool call (tool name and user) and
  resource read (URI and user); its records do not carry the request ID
- `InfrahubConnectionMiddleware` — translates Infrahub SDK connection and
  authentication exceptions, including ones wrapped in a `ToolError`, to
  messages with a remediation hint: an `isError` result on `tools/call`,
  a JSON-RPC error on resource reads
- `MetricsMiddleware` — request, error and latency counters for the
  `/metrics` endpoint
- `UsageTelemetryMiddleware` — counts finished and failed calls per tool, and
  opened sessions, for the anonymous usage reports. It counts a call that runs
  as an MCP task when the task starts. It is registered directly after
  `MetricsMiddleware`, only when reporting is active
  (see [Usage Reporting](#usage-reporting))

`RequestIdMiddleware` stores the request ID in a `ContextVar`
(`current_request_id`). No other middleware, tool or log filter reads it
yet, so the request ID appears only in the `request_start` and
`request_end` records.

## Usage Reporting

`telemetry.py` sends anonymous usage reports to OpsMill at startup, every 24
hours and at shutdown. `is_telemetry_active()` returns whether the server builds
reports: always, unless `telemetry_optout` is on and the log level is not
`debug`. With the opt-out on and the log level `debug`, the reports are logged and
not sent.

- `UsageReport` is the complete, public list of reported fields. It rejects any
  other field.
- `UsageCounter` holds the counts since the previous report.
  `UsageTelemetryMiddleware` fills it.
- `load_deployment_id()` reads or creates the random identifier of the
  installation in the data directory of the user.
- `InfrahubInformation` reads the deployment ID and version of Infrahub: with the
  settings of the shared client at startup, or with the credentials of a request
  after a successful tool call in the passthrough modes. `UsageReport` replaces a
  deployment ID that is not a UUID, and a version that is not a version number,
  with `null`.
- `ReportSender` logs each report at debug level and sends it once.
- `TelemetryReporter` joins these parts. `start()` runs the schedule in the
  background, and `stop()` sends the last report within the shutdown budget.

`usage_reporting()` is the context manager that `app_lifespan()` enters. When
reporting is not active, it yields `None` and does nothing else. Otherwise it:

1. Adds a stderr handler to the `infrahub_mcp.telemetry` logger, unless a handler
   already receives the lines of this logger. The other `infrahub_mcp` loggers
   have no handler, so Python drops their lines below `warning`.
2. Logs at `info` that reporting is on, with the name of the opt-out and the
   address of the documentation page, unless the opt-out is on. This line is
   written at every `INFRAHUB_MCP_LOG_LEVEL`: the logger gets the configured level
   after it.
3. Installs `_SignalHandlers`, so that `SIGTERM`, and on stdio also `SIGINT`,
   start the last report before the signal takes its usual effect. A signal is
   taken over only when it stops the server. A program that runs the server and
   handles the signal itself keeps its handler. When the lifespan
   exits, the earlier handlers are put back, except where the program has installed
   another handler since then.
4. Calls `start()`, yields the reporter, and calls `stop()` when the lifespan
   exits.

The HTTP requests, the read from Infrahub and the file access run in daemon
threads, so that they never delay a tool call or the exit of the process beyond
the shutdown budget of 1.5 seconds. The reasons are in
[ADR 0015](../adr/0015-anonymous-usage-reporting.md), and the operator
documentation is `docs/docs/references/telemetry.mdx`.

## Tool Organization

Tools live in `src/infrahub_mcp/tools/`, each as a sub-application:

| Module | Purpose |
| -------- | --------- |
| `generators.py` | Generators (`get_generators`, `run_generator`) |
| `gql.py` | Read-only GraphQL queries (`query_graphql`) |
| `long_running.py` | Waiting for Infrahub (`wait_for_task`, `wait_for_proposed_change_checks`, `get_branch_diff`) |
| `nodes.py` | Node reads (`get_nodes`, `search_nodes`) |
| `schema.py` | Schema introspection (`get_schema`) |
| `session.py` | Session state (`get_session_info`) |
| `traversal.py` | Graph traversal (`find_paths`, `find_reachable`) |
| `write.py` | Writes (`node_upsert`, `node_delete`, `mutate_graphql`, `propose_changes`, `reset_session_branch`) |

Write tools are tagged `"write"` so `ReadOnlyMiddleware` and
`AuthMiddleware` can enforce access control.

## Resource Organization

Resources in `src/infrahub_mcp/resources/`:

| Module | Purpose |
| -------- | --------- |
| `branches.py` | Branch listing and metadata |
| `schema.py` | Schema definitions as MCP resources |

## Prompt Organization

Prompts in `src/infrahub_mcp/prompts/`:

| Module | Purpose |
| -------- | --------- |
| `prompts.py` | Workflow prompts (`answer_infra_question`, `make_infra_change`, `explore_schema`) |

The `infrahub_agent` system prompt is defined in `server.py`.

## Authentication Modes

Configured via `INFRAHUB_MCP_AUTH_MODE`:

| Mode | How it works |
| ------ | ------------- |
| `none` | No MCP-level auth. Infrahub credentials from env vars. |
| `oidc` | Full OAuth 2.0/OIDC flow via `OIDCProxy`. MCP-level access control. |
| `token-passthrough` | Per-request Bearer token via HTTP header → `ContextVar`. |
| `basic-passthrough` | Per-request Basic auth via HTTP header → `ContextVar`. |

In passthrough modes, no `InfrahubClient` is created at startup —
each request creates its own client with the forwarded credentials. An MCP
task reads them again from the headers of the request that started it.

## ASGI Middleware

HTTP-level middleware in `server.py` (wraps the FastMCP ASGI app):

- **`_CredentialsPassthroughASGI`** (passthrough modes only) — extracts
  Bearer/Basic credentials from the configured HTTP header and sets them
  in `ContextVar` for downstream use.
- **`_OAuthDiscoveryInterceptASGI`** (every mode except `oidc`) —
  answers OAuth/OIDC discovery probes with a JSON 404. The intercepted
  paths are `/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource` and
  `/.well-known/openid-configuration`, including path-suffixed variants
  such as `/.well-known/oauth-protected-resource/mcp`, and `/register`
  (`_OAUTH_DISCOVERY_SEGMENTS` in `server.py`). The 404 body says "OAuth
  is not enabled on this server", so MCP clients get parseable JSON
  instead of a plain-text 404.

## Configuration

`src/infrahub_mcp/config.py` — `ServerConfig(BaseSettings)`:

- Env prefix: `INFRAHUB_MCP_`
- Frozen (immutable after construction)
- Key groups: read-only mode, branch patterns, logging, rate limiting,
  retry, caching, MCP tasks, observability (OTEL, Prometheus), usage reporting,
  auth (OIDC fields, passthrough header).
- OIDC fields are validated as a complete set at `load_config()` time.
