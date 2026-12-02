# Data model: Deepen the core modules

This feature adds no persistent data. The entities below are in-memory state and value objects that the new modules own.

## AppContext (`context.py`)

The context of the server process. The FastMCP lifespan creates it.

| Field | Type | Notes |
| --- | --- | --- |
| `client` | `InfrahubClient \| None` | Shared client; `None` in the passthrough modes |
| `config` | `ServerConfig` | Validated at startup |
| `session_branches` | `SessionBranches` | Owned by `session_branch.py`; other modules never read its attributes |

The `default_branch`, `_default_branch_lock`, `_session_branches`, `_session_locks` and `_session_lock_users` fields move into `SessionBranches`.

## SessionBranches (`session_branch.py`)

The state of each caller's session branch, plus the cached default branch for the whole instance.

| Attribute | Type | Rule |
| --- | --- | --- |
| `_branches` | `OrderedDict[str, str]` | Maps a key to a branch name. LRU; holds at most 1024 entries |
| `_locks` | `OrderedDict[str, asyncio.Lock]` | One lock per key. A lock is dropped only when no task holds it or waits for it |
| `_lock_users` | `dict[str, int]` | Counts the tasks that hold or wait for each lock |
| `_default_branch` | `str \| None` | Looked up on first use and then cached; `"main"` when Infrahub does not report a default branch |
| `_default_branch_lock` | `asyncio.Lock` | Lets only one task look up the default branch at a time |

The properties `cached_count` and `lock_count` are read-only and exist for tests and diagnostics.

**Session key**: `caller:<digest>|session:<id>`. When neither part exists, the key is `process` (ADR 0009, unchanged).

**State transitions for one key**:

```text
(none) --resolve--> cached(branch)
cached(branch) --resolve, branch is stale--> cached(new branch)   [warning sent to the client]
cached(branch) --recover_after_write_error, branch is stale--> (none)   [retryable ToolError]
cached(branch) --reset(None)--> (none)
any --reset(name)--> cached(name)   [rejects the default branch and read-only branches; creates the branch when the name matches the pattern]
```

## ConnectionSettings (`connection.py`)

A frozen value object built from an environment mapping. Lookups ignore letter case.

| Field | Source variable |
| --- | --- |
| `address` | `INFRAHUB_ADDRESS` |
| `api_token` | `INFRAHUB_API_TOKEN` |
| `username` | `INFRAHUB_USERNAME` |
| `password` | `INFRAHUB_PASSWORD` |

**Validation at startup** applies only to the shared-credential modes `none` and `oidc`. It raises `RuntimeError` in each of these cases, with the same messages as today:

- The address is missing.
- No credentials are set.
- A token and a password are both set.
- Only one of username and password is set.

## Filter entry (`schema.py`)

`{"filter": str, "type": str}`. The filter is built in one of two ways:

- `<attribute>__value` for each attribute of the kind.
- `<relationship>__<peer attribute>__value` for each attribute of every peer kind that exists.

`type` comes from `schema_attribute_type_mapping`, and defaults to `"String"`.

## Tool error (`errors.py`)

A `fastmcp.exceptions.ToolError` with the message `"<error>"`, or `"<error>\n\nRemediation: <hint>"` when there is a hint. The client receives it as an `isError` result through `ToolResultErrorHandlingMiddleware`, unchanged.
