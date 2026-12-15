# Research: Deepen the core modules

All findings come from reading `stable` at 986867a. Line numbers refer to that commit.

## R1. Where the application context and the session-branch state live

- **Decision**: move `AppContext` to a new `src/infrahub_mcp/context.py`, together with one helper `get_app_context(ctx)`. The session-branch state becomes a `SessionBranches` object defined in the new `session_branch.py`. `AppContext` holds it in a public field `session_branches`, which the server lifespan sets.
- **Rationale**:
  - `session_branch.py` needs `AppContext`, and `AppContext` needs the state type. If both stay in `utils.py`, or if `AppContext` builds the state with `default_factory`, the two modules import each other.
  - With the state passed in by the lifespan, `context.py` imports `SessionBranches` for type checking only, so the modules do not import each other.
  - `get_app_context` replaces the 7 copies of the `ctx.request_context is None` check in `utils.py` (lines 73, 112, 144, 231, 362, 415, 447, 475).
- **Alternatives considered**:
  - Keep `AppContext` in `utils.py`. Rejected because `utils.py` and `session_branch.py` would import each other.
  - Define the state class in `context.py`. Rejected because the state would then live outside the module that owns it.

## R2. Interface of the session branch module

- **Decision**: the module-level functions are the interface:
  - `get_session_branch(ctx)`
  - `resolve_session_branch(ctx)`, which replaces `get_or_create_session_branch`
  - `recover_after_write_error(ctx, exc)`
  - `reset_or_switch_session_branch(ctx, branch)`
  - `get_default_branch(ctx)`

  The functions delegate to methods of `SessionBranches`. The cache, locks, lock-user counts and default branch are attributes of `SessionBranches` that start with an underscore, so ruff `SLF001` flags any access from outside the class.
- **Rationale**:
  - Tools keep calling functions that take `ctx`, as they do today.
  - The `noqa: SLF001` comments disappear, because the state is now accessed through `self`.
  - `recover_after_write_error` combines `_is_read_only_error` and `_maybe_recover_read_only` (`write.py` 33–62), so the write tools make one call.
- **Pure helpers stay public in the same module**: `branch_name_conforms`, `expand_branch_pattern` and `has_placeholders`. `test_branch_pattern.py` tests them directly, and they have no state.
- **`assert_writable_branch` moves from `auth.py` to `session_branch.py`**, because it is a branch rule and its only caller is the reset path. `sanitize_user_for_branch` stays in `auth.py`, because `get_user_from_token` uses it to build a caller identity.

## R3. Test seam for the session branch

- **Decision**: tests build `AppContext(client=fake_client, config=ServerConfig(), session_branches=SessionBranches())` and a fake `Context` whose `request_context.lifespan_context` is that `AppContext`.
- **Rationale**:
  - In auth mode `none`, `get_client` returns `app_ctx.client`, so the fake client's `branch` attribute is the only adapter the tests need.
  - Tests no longer patch `infrahub_mcp.utils.get_client` (17 patches today) or touch `_session_branches` (35 references across `test_session_branch_validation.py` and `test_reset_session_branch.py`).
  - Tests read the session state through `get_session_branch(ctx)`.
- **Gap that remains**: the LRU limit and lock-dropping tests need to read how many entries the cache and lock map hold. `SessionBranches` exposes two read-only properties for this, `cached_count` and `lock_count`. They are part of the interface and documented as diagnostics.

## R4. `propose_changes` default-branch lookup

- **Decision**: `propose_changes` calls `get_default_branch(ctx)` instead of `client.branch.all()` (`write.py` 388–391).
- **Rationale**: both lookups pick `is_default`, with `"main"` as the fallback.
- **Behaviour change**: the result is now cached for the server's lifetime, like every other default-branch lookup. The default branch of an Infrahub instance does not change during normal operation. The `reset_session_branch` guard already relies on this cache.
- **Status**: the spec requires this change (FR-004). The plan records it as the only intended change to runtime behaviour apart from FR-007.

## R5. Connection module

- **Decision**: a new `src/infrahub_mcp/connection.py` owns:
  - `env_get(name, environ=os.environ)`, moved from `config.py`.
  - `prime_env_from_dotenv(environ=os.environ)`, moved from `config._prime_env_from_dotenv`, together with `_DOTENV_ALLOWED_KEYS` and `_DOTENV_IGNORED_PREFIX`.
  - `ConnectionSettings.from_env(environ)`, a frozen dataclass with `address`, `api_token`, `username` and `password`.
  - `validate_startup(auth_mode, environ)`, which does the work of `server._validate_env` with the same messages.
  - `is_passthrough(auth_mode)`, which uses `PASSTHROUGH_AUTH_MODES` (renamed from `_PASSTHROUGH_AUTH_MODES`).
  - `create_shared_client(auth_mode)`, which returns `None` in the passthrough modes.
  - `get_client(ctx)`, moved from `utils.py`.
  - `infrahub_address(environ)`.
  - The message constants `MISSING_ADDRESS_MSG`, `MISSING_TOKEN_MSG` and `MISSING_BASIC_MSG`.
- **Rationale**:
  - Every rule that commits 76e1ec8, 55b1a78, 87daae9, 5f0ae83 and 5fda37f fixed now lives in one module.
  - Taking `environ` as an argument lets tests pass a plain dict instead of using `monkeypatch.setenv`.
  - `get_session_info` uses `infrahub_address()`, which fixes FR-007.
- **Kept as is**:
  - `health_check` still builds a new client for each probe in the shared-credential modes, as today, through `create_shared_client`.
  - In the passthrough modes, `get_client` still builds a new client on each call. Reusing one client per request is out of scope, because the spec does not ask for it and it changes how credentials are isolated.
- **Config re-exports**: `config.py` keeps no shim. The two tests that import `_prime_env_from_dotenv` and `_validate_env` move to `tests/unit/test_connection.py`.
- **Middleware**: `TokenPassthroughMiddleware._error_message` returns the connection module's constants. The middleware imports `connection`, and `connection` imports only `auth`, `config`, `constants` and `context`, so the two modules do not import each other.

## R6. One filter function

- **Decision**: `schema.py` gains three functions:
  - `fetch_peer_schemas(client, schema, branch)`: fetches each unique peer kind concurrently and leaves out peers that are not found.
  - `build_filter_list(schema, peer_schemas)`: a pure function that returns the list of `{"filter", "type"}` entries.
  - `get_filter_list(client, schema, branch)`: calls the other two.

  `get_schema_detail` calls `fetch_peer_schemas` once and reuses the result for both the filters and the peer expansion. `_validate_filters` in `nodes.py` builds its set of valid names from `get_filter_list`.
- **Rationale**:
  - The filter set is defined once.
  - `get_nodes` now fetches peers concurrently and makes one request per unique peer kind. Today it makes one request per relationship.
  - The set of accepted filter names does not change. Today both code paths produce `{attr}__value` and `{rel}__{peer_attr}__value`.

## R7. Error mapping module

- **Decision**: a new `src/infrahub_mcp/errors.py` owns:
  - `raise_tool_error(ctx, error, remediation=None)`: `_log_and_raise_error` renamed and made public, with the same behaviour.
  - `resolve_kind_schema(ctx, client, kind, branch)`: returns the schema, or raises with the valid-kinds hint. It replaces the 5 copies in `write.py` (194, 305) and `nodes.py` (237, 363), plus the copy in `tools/schema.py` 72.
  - `kind_not_found(client, kind, branch, *, next_step)`: returns the error and remediation pair, and is used by tools and the resource.
  - `format_error(error, remediation)`: one formatter for the `Remediation:` suffix.
  - `check_graphql_document(query, *, allow)`: the GraphQL document policy. It takes `allow="query"` for `query_graphql` and `allow="mutation"` for `mutate_graphql`, and keeps each tool's current error text and rules.
- **`tools/schema.py`**: it calls `get_schema_detail`, not `client.schema.get`. It catches `SchemaNotFoundError` and calls `raise_tool_error(ctx, *await kind_not_found(..., next_step=...))`, so the wording comes from one place. Today it adds a different last line; the shared builder takes that line as `next_step`, so each caller's last line stays the same.
- **Resource** (`resources/schema.py` `schema_kind_detail`): it raises `ResourceError(format_error(*await kind_not_found(...)))`, so the resource error now lists the valid kinds (FR-012). `ResourceError` is a `FastMCPError`, so FastMCP 3.4.7 passes it through without wrapping it. See the project memory on wrapping of resource errors.

## R8. Double logging

- **Finding**: `_log_and_raise_error` calls `ctx.error(...)`, which sends an MCP log notification to the client. `ToolResultErrorHandlingMiddleware._log_error` writes the server log record at `WARNING` or lower. These are two different channels, not the same log written twice.
- **Decision**: keep both. Removing `ctx.error` would change what clients see, which goes against FR-001. FR-013 is reworded to "logged once in the server log, and the client log notification is unchanged".

## R9. Order and checkpoints

The four steps are committed in the order the spec gives:

1. Session branch.
2. Connection.
3. Filters.
4. Errors.

Each step ends with `uv run invoke format lint` and `uv run pytest tests/unit` passing. The integration tests need Docker (`infrahub-testcontainers`) and run once at the end if Docker is available.

## R10. Documentation and changelog

- `dev/knowledge/architecture.md`: add a short "Core modules" section that names `context`, `session_branch`, `connection`, `errors` and the filter functions in `schema`.
- Changelog fragments:
  - `+session-info-address-case.fixed.md`
  - `+deepen-core-modules.housekeeping.md`
- No changes to `docs/docs/`, `server.json`, `docker-compose.yml` or `CAPABILITIES.md`, because no `ServerConfig` field and no tool changes.
