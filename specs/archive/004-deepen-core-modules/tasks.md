# Tasks: Deepen the core modules of the Infrahub MCP server

**Input**: Design documents from `specs/archive/004-deepen-core-modules/`

- **Main documents**: [plan.md](plan.md), [spec.md](spec.md), [research.md](research.md), [data-model.md](data-model.md), [contracts/module-interfaces.md](contracts/module-interfaces.md) and [quickstart.md](quickstart.md).
- **Tests**: requested. SC-007 asks for interface-level tests of each module, and SC-008 asks for a test that fails before the fix and passes after it.
- **Delivery order**: the spec fixes the order US1 → US2 → US3 → US4 (FR-017). The stories touch the same files, so they run one after another, not in parallel.
- **Gate before each commit**: `uv run invoke format lint` and `uv run pytest tests/unit tests/transport -q` must pass. Commit at the end of each phase with `speckit-checkpoint-commit`.

## Phase 1: Setup

- [X] T001 Record a baseline:
  - Run `uv sync`, `uv run invoke lint` and `uv run pytest tests/unit tests/transport -q`.
  - Write the pass and fail counts into `specs/archive/004-deepen-core-modules/baseline.md`.
  - Later phases are compared against this run.
- [X] T002 Before any session-branch test is rewritten, list every test name in `tests/unit/test_session_branch_validation.py` and `tests/unit/test_reset_session_branch.py`, and save the list to `specs/archive/004-deepen-core-modules/test-map.md`. This list is the starting point for the mapping in T009 (critique E7).

## Phase 2: Foundational

- [X] T003 Create `src/infrahub_mcp/context.py`:
  - Move the `AppContext` dataclass out of `src/infrahub_mcp/utils.py`, with three fields: `client: InfrahubClient | None`, `config: ServerConfig` and `session_branches: SessionBranches`. The `SessionBranches` type is imported under `TYPE_CHECKING`. `session_branches` is a required field with no default (research R1).
  - Add `get_app_context(ctx: Context) -> AppContext`. It raises `RuntimeError("request_context must not be None")` when `ctx.request_context is None`.
- [X] T004 Add `make_app_context(client=None, config=None) -> AppContext` to `tests/unit/conftest.py`. It builds `AppContext(client=client, config=config or ServerConfig(), session_branches=SessionBranches())`.

## Phase 3: User Story 1 - Change session branch behaviour in one place (Priority: P1) 🎯 MVP

**Goal**: one module owns the whole session-branch lifecycle (FR-002, FR-003, FR-004).

**Independent test**: `uv run pytest tests/unit/test_session_branch.py` passes. The tests use a fake `client.branch` in `AppContext`, and no test patches `infrahub_mcp.utils.get_client` or reads private state.

### Implementation for User Story 1

- [X] T005 [US1] Create `src/infrahub_mcp/session_branch.py`:
  - **What moves in**: from `src/infrahub_mcp/utils.py`, lines 36 and 119–540 (session key, LRU, lock, pattern helpers, stale check, provisioning, reset or switch, default branch).
  - **`SessionBranches` class**: `__init__(self, max_entries: int = 1024)`, private `_branches`, `_locks`, `_lock_users`, `_default_branch` and `_default_branch_lock`, and the read-only properties `cached_count` and `lock_count`. Every state access goes through `self`, so no `noqa: SLF001` remains.
  - **Lock code**: copy the `_session_lock` body unchanged, including its comment about having no `await` before `async with lock` (critique E4).
  - **Functions**: implement the module functions listed in `contracts/module-interfaces.md`:
    - `get_session_branch`
    - `resolve_session_branch`, which replaces `get_or_create_session_branch`
    - `reset_or_switch_session_branch`
    - `get_default_branch`
    - `branch_name_conforms`
    - `expand_branch_pattern`
    - `has_placeholders`, which replaces `_has_placeholders`
  - **Context helper**: use `get_app_context` from `infrahub_mcp.context`.
  - **Client and errors**: `get_client` and `_log_and_raise_error` are still imported from `infrahub_mcp.utils` in this phase.
- [X] T006 [US1] Move `assert_writable_branch` from `src/infrahub_mcp/auth.py` to `src/infrahub_mcp/session_branch.py`, unchanged. Move its tests in `tests/unit/test_auth.py` to the new file. `sanitize_user_for_branch` stays in `auth.py`.
- [X] T007 [US1] Add `recover_after_write_error(ctx, exc: GraphQLError) -> None` to `src/infrahub_mcp/session_branch.py`:
  - Move `_READ_ONLY_MARKERS`, `_is_read_only_error` and the body of `_maybe_recover_read_only` from `src/infrahub_mcp/tools/write.py`, lines 33–62.
  - Keep the error text and remediation text exactly as they are.
- [X] T008 [US1] Update the callers:
  - **`src/infrahub_mcp/tools/write.py`**:
    - `node_upsert`, `node_delete` and `mutate_graphql` call `resolve_session_branch` and `recover_after_write_error`.
    - `propose_changes` calls `get_default_branch(ctx)` instead of `client.branch.all()` (FR-004).
    - Delete the moved helpers.
  - **`src/infrahub_mcp/tools/session.py`**: import `get_session_branch` from `session_branch`.
  - **`src/infrahub_mcp/server.py`**: `app_lifespan` builds `AppContext(client=..., config=_config, session_branches=SessionBranches())`, and `AppContext` is imported from `context`.
  - **`src/infrahub_mcp/utils.py`**: remove the moved code. `get_client` and `get_config` use `get_app_context`.
- [X] T009 [US1] Write `tests/unit/test_session_branch.py`:
  - Port every test listed in `test-map.md` (T002), and record in `test-map.md` which new test replaces each old one.
  - Build contexts with `make_app_context(client=FakeClient(...))`.
  - Read state only through `get_session_branch`, `cached_count` and `lock_count`.
  - Then delete `tests/unit/test_session_branch_validation.py` and `tests/unit/test_reset_session_branch.py`.
- [X] T010 [P] [US1] Update the other tests that build or import `AppContext`, or import the moved session functions:
  - `tests/unit/test_token_passthrough.py` (6 constructions)
  - `tests/unit/test_traversal.py` (1 construction)
  - `tests/unit/test_branch_pattern.py`: import from `infrahub_mcp.session_branch`
  - `tests/unit/test_write_graphql.py`: move the `_maybe_recover_read_only` tests to `recover_after_write_error` in `test_session_branch.py`
  - Any `patch("infrahub_mcp.tools.write.get_or_create_session_branch")`, which becomes `resolve_session_branch`
- [X] T011 [US1] Check SC-002:
  - Run the SC-002 greps from `quickstart.md`. Expect no output.
  - Run the phase gate, then commit with the message "refactor: session branch module owns the session-branch lifecycle".

**Checkpoint**: US1 is complete, and the session branch lives in one module.

---

## Phase 4: User Story 2 - Resolve Infrahub connection settings in one place (Priority: P1)

**Goal**: one connection module owns address and credential resolution, client creation and the missing-credential messages. It also fixes `get_session_info` (FR-005 to FR-009).

**Independent test**: `uv run pytest tests/unit/test_connection.py` passes. The tests pass plain dicts as `environ`, and include the lowercase `infrahub_address` case.

### Tests for User Story 2 (write first)

- [X] T012 [US2] Add `test_get_session_info_lowercase_address` to `tests/unit/test_connection.py`. It calls the `get_session_info` tool function with a fake Context built from `make_app_context`. It does not go in `tests/unit/test_tools.py`, because that file is skipped when no Infrahub instance is running:
  - With `monkeypatch.delenv("INFRAHUB_ADDRESS", raising=False)` and `monkeypatch.setenv("infrahub_address", "http://x:8000")`, `get_session_info` returns `infrahub_address == "http://x:8000"`.
  - Run it now and confirm that it fails on the current code (SC-008).

### Implementation for User Story 2

- [X] T013 [US2] Rename `_PASSTHROUGH_AUTH_MODES` to `PASSTHROUGH_AUTH_MODES` in `src/infrahub_mcp/constants.py`, and update its import in `src/infrahub_mcp/middleware.py`.
- [X] T014 [US2] Create `src/infrahub_mcp/connection.py` with the interface in `contracts/module-interfaces.md`:
  - **`env_get(name, environ=None)`**: moved from `config.py`. When `environ` is `None`, it reads `os.environ` at call time.
  - **`prime_env_from_dotenv(environ=None)`**: moved from `config._prime_env_from_dotenv`, together with `_DOTENV_ALLOWED_KEYS` and `_DOTENV_IGNORED_PREFIX`. The log messages stay the same. `python-dotenv` is still imported lazily.
  - **`ConnectionSettings.from_env`**.
  - **`validate_startup(auth_mode, environ=None)`**: the body of `server._validate_env`, with identical `RuntimeError` messages. It returns early for passthrough modes.
  - **`is_passthrough`**.
  - **`create_shared_client(auth_mode)`**: returns `None` for passthrough modes, otherwise `InfrahubClient()`.
  - **`infrahub_address(environ=None)`**.
  - **Message constants**: `MISSING_ADDRESS_MSG`, `MISSING_TOKEN_MSG` and `MISSING_BASIC_MSG`. The texts are exactly the current texts in `utils.get_client`, lines 82–98.
  - **`get_client(ctx)` and `get_config(ctx)`**: moved from `src/infrahub_mcp/utils.py`.
- [X] T015 [US2] Update `src/infrahub_mcp/server.py`:
  - `app_lifespan` calls `prime_env_from_dotenv()`, `validate_startup(_config.auth_mode)` and `create_shared_client(_config.auth_mode)`.
  - `health_check` uses `infrahub_address()`, `is_passthrough()` and `create_shared_client()`. It still creates a new client for each probe.
  - `get_asgi_middleware` uses `is_passthrough()`.
  - Delete `_validate_env` and the inline sets of passthrough modes.
- [X] T016 [US2] Update `src/infrahub_mcp/middleware.py`: `TokenPassthroughMiddleware._error_message` returns `MISSING_BASIC_MSG` or `MISSING_TOKEN_MSG` from `connection`.
- [X] T017 [US2] Update `src/infrahub_mcp/tools/session.py` to report `infrahub_address() or "unknown"`, and remove `import os` (FR-007).
- [X] T018 [US2] Change every source import of `get_client` and `get_config` from `infrahub_mcp.utils` to `infrahub_mcp.connection`:
  - The tools: `write`, `nodes`, `gql`, `schema`, `traversal`.
  - The resources: `schema`, `branches`.
  - `session_branch.py`.
  - Remove `env_get` and `_prime_env_from_dotenv` from `src/infrahub_mcp/config.py`, and drop `logger` and the `os` and `Path` imports if they are no longer used (critique E2).
  - Leave test patch targets such as `infrahub_mcp.tools.nodes.get_client` as they are (critique E3).
- [X] T019 [US2] Write `tests/unit/test_connection.py`:
  - Move the `env_get` and dotenv tests from `tests/unit/test_config.py`, and the `_validate_env` tests from `tests/unit/test_server_env.py`, and pass `environ` as a dict where possible.
  - Add a test that checks `get_client` never returns `app_ctx.client` in a passthrough mode, and raises `ToolError(MISSING_TOKEN_MSG)` when no token is present (critique E5).
  - Add a test that the middleware and `get_client` produce the same missing-credential text.
- [X] T020 [US2] Check SC-003 and SC-004:
  - Run the greps from `quickstart.md`. Expect no output.
  - Confirm that T012 now passes.
  - Run the phase gate, then commit with the message "refactor: connection module owns Infrahub address and credential resolution; fix get_session_info lowercase address".

**Checkpoint**: US2 is complete, and the bug fix is in.

---

## Phase 5: User Story 3 - One list of valid get_nodes filters (Priority: P2)

**Goal**: one function computes the filters that the schema detail lists and that `get_nodes` accepts (FR-010).

**Independent test**: the `build_filter_list` and `get_filter_list` tests pass, and `get_nodes` accepts exactly the filters that `get_schema_detail` lists.

- [X] T021 [US3] Add the filter functions to `src/infrahub_mcp/schema.py`:
  - `fetch_peer_schemas(client, schema, branch)`: fetches each unique peer kind concurrently with `asyncio.gather`, and leaves out peers that raise `SchemaNotFoundError`.
  - `build_filter_list(schema, peer_schemas)`: a pure function. It returns `{"filter": "<attr>__value", "type": ...}` for each attribute, then `{"filter": "<rel>__<peer_attr>__value", ...}` for each relationship whose peer was found. The type comes from `schema_attribute_type_mapping`, with `"String"` as the default.
  - `get_filter_list(client, schema, branch)`: calls the two functions above.
  - Refactor `get_schema_detail` to call `fetch_peer_schemas` once and `build_filter_list`. Its output stays the same.
- [X] T022 [US3] Refactor `_validate_filters` in `src/infrahub_mcp/tools/nodes.py`: build `valid_filters = {f["filter"] for f in await get_filter_list(client, schema, branch)}`. The reserved-key check and the error texts stay the same.
- [X] T023 [P] [US3] Add tests to `tests/unit/test_schema_expand.py`:
  - `build_filter_list` with no peers and with a missing peer.
  - `fetch_peer_schemas` fetches each unique peer once.
  - The keys from `get_schema_detail` match the filters that `_validate_filters` accepts, for the same fake schema.
- [X] T024 [US3] Check SC-006:
  - Run the grep from `quickstart.md`. Expect hits only in `build_filter_list`.
  - Run the phase gate, then commit with the message "refactor: one function computes the get_nodes filter set".

**Checkpoint**: US3 is complete.

---

## Phase 6: User Story 4 - One error mapping for tools and resources (Priority: P2)

**Goal**: one module turns SDK errors into tool errors with remediation hints, resolves kinds, and holds the GraphQL document policy (FR-011 to FR-013).

**Independent test**: `uv run pytest tests/unit/test_errors.py` passes. The tests cover the error texts in a table, the kind-not-found pair, and the document policy for both `allow` values.

- [X] T025 [US4] Create `src/infrahub_mcp/errors.py`:
  - **`format_error(error, remediation=None)`**.
  - **`raise_tool_error(ctx, error, remediation=None)`**: the same behaviour as `utils._log_and_raise_error`. It calls `await ctx.error(message=<error text>)`, then raises `ToolError(format_error(...))`.
  - **`DEFAULT_KIND_NEXT_STEP = "Call get_schema() for details on any kind."`**.
  - **`kind_not_found(client, kind, branch, *, next_step=DEFAULT_KIND_NEXT_STEP)`**: returns `(f"Schema not found for kind: {kind}.", f"{await get_valid_kinds_summary(client, branch=branch)}\n{next_step}")`.
  - **`resolve_kind_schema(ctx, client, kind, branch)`**: returns the schema from `client.schema.get`, or calls `raise_tool_error(ctx, *await kind_not_found(...))`.
  - **`check_graphql_document(query, *, allow)`**:
    - Move `_BLOCKED_MUTATIONS`, `_collect_field_names` and `_assert_no_privileged_mutations` from `src/infrahub_mcp/tools/write.py` for `allow="mutation"`.
    - Move the parse and mutation check from `src/infrahub_mcp/tools/gql.py`, lines 51–60, for `allow="query"`.
    - Keep each mode's current error texts exactly.
- [X] T026 [US4] Replace the kind-not-found blocks:
  - In `src/infrahub_mcp/tools/write.py` (`node_upsert`, `node_delete`) and `src/infrahub_mcp/tools/nodes.py` (`get_nodes`, `search_nodes`), use `resolve_kind_schema`.
  - In `src/infrahub_mcp/tools/schema.py`, keep the `get_schema_detail` call and, on `SchemaNotFoundError`, call `raise_tool_error(ctx, *await kind_not_found(client, kind, branch, next_step="Call get_schema() for the full catalog, or get_schema(kind='<kind>') for details."))`.
- [X] T027 [US4] Replace every `_log_and_raise_error` call and import with `raise_tool_error` from `infrahub_mcp.errors`, in:
  - `src/infrahub_mcp/tools/write.py`, `nodes.py`, `gql.py`, `traversal.py` and `schema.py`.
  - `src/infrahub_mcp/session_branch.py`.

  Then delete `_log_and_raise_error` from `src/infrahub_mcp/utils.py`.
- [X] T028 [US4] Use the document policy in both tools:
  - `src/infrahub_mcp/tools/gql.py` calls `check_graphql_document(query, allow="query")`.
  - `src/infrahub_mcp/tools/write.py` (`mutate_graphql`) calls `check_graphql_document(query, allow="mutation")`.
  - Remove the `graphql` imports from both files.
- [X] T029 [US4] In `src/infrahub_mcp/resources/schema.py` (`schema_kind_detail`), on `SchemaNotFoundError`, raise `ResourceError(format_error(*await kind_not_found(client, kind, None, next_step="Read infrahub://schema to list valid kind names.")))` (FR-012).
- [X] T030 [US4] Write `tests/unit/test_errors.py`:
  - `format_error` with and without a remediation.
  - `raise_tool_error` calls `ctx.error` once, with the error text only.
  - `kind_not_found` returns a pair that lists the sorted valid kinds.
  - `check_graphql_document` for syntax errors, a mutation in query mode, a query in mutation mode, a blocked mutation inside an inline fragment, and a valid document in each mode.
  - Move the `_assert_no_privileged_mutations` tests from `tests/unit/test_write_graphql.py` here.
  - Add a resource test: reading `infrahub://schema/Unknown` gives an error that contains "Valid kinds:".
- [X] T031 [US4] Check SC-005:
  - Run the greps from `quickstart.md`: "Schema not found for kind" has 1 hit and `gql_parse(` has 1 hit, both in `errors.py`.
  - Run the phase gate, then commit with the message "refactor: error mapping module for kind resolution, tool errors and GraphQL document policy".

**Checkpoint**: all four stories are complete.

---

## Phase 7: Polish & Cross-Cutting Concerns

- [X] T032 [P] Add a "Core modules" section to `dev/knowledge/architecture.md`:
  - Name `context`, `session_branch`, `connection`, `errors` and the filter functions in `schema`, with one line each on what the module owns.
  - Replace references to `utils.get_client`, `get_or_create_session_branch`, `_log_and_raise_error` and `env_get` in that file.
  - Leave the ADRs unchanged (critique E8).
- [X] T033 [P] Add two changelog fragments:
  - `uv run towncrier create -c "get_session_info now reports the Infrahub address when the environment variable name is lowercase." +session-info-address-case.fixed.md`
  - `uv run towncrier create -c "Moved the session branch, Infrahub connection, get_nodes filter and error mapping code into one module each. The schema resource now lists the valid kinds when a kind is not found." +deepen-core-modules.housekeeping.md`
- [X] T034 Run all the checks in `quickstart.md`:
  - `uv run pre-commit run --all-files`.
  - `uv run pytest`, which includes the integration tests when Docker is available. Record in `baseline.md` whether they ran.
  - Compare the pass counts with T001.
- [X] T035 Re-read `src/infrahub_mcp/utils.py`. It must contain only `get_node_label` and `convert_node_to_dict` and their imports. Confirm that no source module still imports a moved name from `utils`.

---

## Dependencies & Execution Order

- **Setup (T001–T002)** comes first.
- **Foundational (T003–T004)** blocks US1, because the tests and the server need `AppContext` and `make_app_context`.
- **US1 (T005–T011)** comes next.
- **US2 (T012–T020)** depends on US1, because `session_branch.py` imports `get_client`, and T018 moves that import.
- **US3 (T021–T024)** depends on US2 only through the shared files. It touches `schema.py` and `nodes.py`.
- **US4 (T025–T031)** depends on US1, US2 and US3, because it edits every tool module and `session_branch.py`.
- **Polish (T032–T035)** comes after US4.

### Parallel opportunities

- T010 can run in parallel with T009: both are test files, and there is no shared file.
- T023 can run in parallel with T022.
- T032 and T033 can run in parallel.
- Everything else is sequential, because the stories edit the same modules.

## Implementation Strategy

- **Smallest useful scope**: Phase 1, Phase 2 and US1. Each phase ends with a commit that passes the gate, so the work can stop or be split into stacked PRs after any phase (critique P3 and X1).
- **Order**: US1 → US2 → US3 → US4, as the user asked.
