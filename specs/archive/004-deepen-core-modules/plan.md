# Implementation Plan: Deepen the core modules of the Infrahub MCP server

**Branch**: `feat/deepen-core-modules` | **Date**: 2026-12-02 | **Spec**: [spec.md](spec.md)
**Input**: Feature specification from `specs/archive/004-deepen-core-modules/spec.md`

## Summary

The work moves four scattered concepts into four modules, in this order:

1. **Session branch module**: `session_branch.py` with the new `context.py`.
2. **Connection module**: `connection.py`, which also fixes the bug in `get_session_info`.
3. **One filter function**: in `schema.py`.
4. **Error mapping module**: `errors.py`.

Tools keep their names, parameters and results. Tests move onto the new interfaces: a fake client sits behind `AppContext.client`, and tests pass plain dicts as the environment.

Decisions and evidence are in [research.md](research.md). The module interfaces are in [contracts/module-interfaces.md](contracts/module-interfaces.md).

## Technical Context

- **Language/Version**: Python 3.13.
- **Primary dependencies**: FastMCP 4.1.3, infrahub-sdk, pydantic-settings and python-dotenv, all already installed. No new dependencies.
- **Storage**: none. State is in memory, in `AppContext`.
- **Testing**:
  - pytest and pytest-asyncio, through `uv run pytest tests/unit tests/transport`.
  - Integration tests through infrahub-testcontainers, when Docker is available.
- **Target platform**: an MCP server over stdio or streamable HTTP, on Linux or macOS.
- **Project type**: a Python library and a server in one package.
- **Performance goals**: no regression. `get_nodes` filter validation fetches peer schemas concurrently, so its latency goes down.
- **Constraints**:
  - Behaviour stays the same, with three intended changes: FR-007 (the bug fix), FR-012 (the schema resource's unknown-kind guidance), and the cached default branch in `propose_changes` (research R4).
  - The middleware order stays the same (ADR 0002).
- **Scale/scope**:
  - About 1,000 lines of source move between modules.
  - 6 source modules gain imports from the new modules.
  - About 8 test files change.

## Constitution Check

| Principle | Status | Notes |
| --- | --- | --- |
| I. MCP protocol compliance | Pass | No change to tools, resources or prompts. Errors still go through `ToolResultErrorHandlingMiddleware` |
| II. Infrahub SDK integration | Pass | All Infrahub calls still go through the SDK client |
| III. Branch-safe by default | Pass | Session branch rules move without change. `assert_writable_branch` and the read-only recovery are kept |
| IV. Type safety | Pass | New interfaces are fully typed. No new `Any` in public signatures beyond the schema objects the SDK already types as `Any` |
| V. Test discipline | Pass | New tests mirror the new modules: `test_session_branch.py`, `test_connection.py`, `test_errors.py` and the filter tests |
| VI. Security & input boundaries | Pass | Credential resolution is unchanged and stays fail-closed in the passthrough modes. No new logging of secrets |
| VII. Simplicity | Pass | Removes duplicate code. No new dependencies. The middleware is still composed in `configure_middleware()` |
| Docs: architecture changes update `dev/knowledge/` | Planned | Add a "Core modules" section to `dev/knowledge/architecture.md` |

The post-design re-check passes. No violations, so Complexity Tracking is empty.

## Project Structure

### Documentation (this feature)

```text
specs/archive/004-deepen-core-modules/
├── spec.md
├── plan.md
├── research.md
├── data-model.md
├── quickstart.md
├── contracts/module-interfaces.md
├── checklists/requirements.md
└── tasks.md            # produced by the tasks step
```

### Source code

```text
src/infrahub_mcp/
├── context.py          # NEW  AppContext, get_app_context
├── session_branch.py   # NEW  SessionBranches and the session branch lifecycle (step 1)
├── connection.py       # NEW  env resolution, startup validation, client factory (step 2)
├── errors.py           # NEW  raise_tool_error, kind_not_found, GraphQL document policy (step 4)
├── schema.py           # + build_filter_list, get_filter_list (step 3)
├── utils.py            # shrinks to node rendering only (get_node_label, convert_node_to_dict)
├── config.py           # loses env_get and _prime_env_from_dotenv (step 2)
├── auth.py             # loses assert_writable_branch (step 1)
├── server.py           # lifespan builds SessionBranches; uses connection.* (steps 1, 2)
├── middleware.py       # TokenPassthroughMiddleware uses connection messages (step 2)
├── constants.py        # _PASSTHROUGH_AUTH_MODES renamed to PASSTHROUGH_AUTH_MODES (step 2)
├── tools/{write,session,nodes,gql,schema,traversal}.py   # import the new interfaces
└── resources/{schema,branches}.py

tests/unit/
├── test_session_branch.py          # NEW: replaces test_session_branch_validation.py and test_reset_session_branch.py
├── test_connection.py              # NEW: takes over the env tests from test_config.py and test_server_env.py
├── test_errors.py                  # NEW
├── test_schema_expand.py           # + filter-function tests
└── (other tests: update imports and patch targets)
```

**Structure decision**: one package, flat modules, as today. The new modules sit next to `schema.py` and `traversal.py`, which already follow the "shared logic module plus thin tool adapters" pattern.

### Step order and what moves

1. **Session branch module**:
   - Create `context.py` and `session_branch.py`.
   - Move `utils.py` lines 36–60 and 119–540, plus `write.py` lines 33–62 and `auth.assert_writable_branch`.
   - The server lifespan passes `SessionBranches()`.
   - `write.py`:
     - `node_upsert`, `node_delete` and `mutate_graphql` call `resolve_session_branch` and `recover_after_write_error`.
     - `propose_changes` calls `get_default_branch`.
   - Rewrite the session-branch tests to go through the interface, with a fake client in `AppContext`.
   - Add `make_app_context(client=None, config=None)` to `tests/unit/conftest.py`, and use it for all 26 direct `AppContext(...)` constructions (critique E1). `session_branches` stays a required field, because a default would make `context.py` and `session_branch.py` import each other (research R1).
   - Before deleting `test_session_branch_validation.py` and `test_reset_session_branch.py`, list their test names and map each test to its replacement (critique E7).
   - Copy the `_session_lock` code unchanged. It relies on having no `await` before `async with lock` (critique E4).
2. **Connection module**:
   - Create `connection.py`.
   - Move `config.env_get`, `config._prime_env_from_dotenv` and the dotenv constants, `server._validate_env`, `utils.get_client` and `utils.get_config`.
   - `server.py` uses `prime_env_from_dotenv`, `validate_startup`, `create_shared_client`, `is_passthrough` and `infrahub_address`.
   - `middleware.py` uses the message constants.
   - `tools/session.py` uses `infrahub_address()`.
   - Add the FR-007 test, written first so it fails before the fix.
   - Add a test that checks that `get_client` never returns the shared client in a passthrough mode (critique E5).
   - Test patches such as `infrahub_mcp.tools.<tool>.get_client` keep working after the move, because each tool module binds the name itself. Do not rewrite them (critique E3).
3. **Filters**: add the three functions to `schema.py`. `get_schema_detail` and `nodes._validate_filters` use them.
4. **Errors**:
   - Create `errors.py`.
   - Replace every `_log_and_raise_error` import with `raise_tool_error`.
   - Replace the 6 kind-not-found blocks.
   - `gql.py` and `write.py` call `check_graphql_document`.
   - `resources/schema.py` uses `kind_not_found` and `format_error`.
5. **Close-out**:
   - Update `dev/knowledge/architecture.md`.
   - Add the two changelog fragments. The `housekeeping` fragment also names the FR-012 change: the schema resource now lists the valid kinds (critique P2).
   - Leave ADRs 0005 and 0007 unchanged, even though they name old functions (critique E8).
   - Run the full lint and test suites.

Each step is one commit, and `uv run invoke format lint` and `uv run pytest tests/unit tests/transport` must pass before it (critique X1). Each commit can then be reverted on its own, or split into stacked PRs.

## Complexity Tracking

No constitution violations.
