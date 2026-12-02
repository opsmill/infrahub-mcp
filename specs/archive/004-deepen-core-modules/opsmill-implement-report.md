# Implementation report: Deepen the core modules of the Infrahub MCP server

- **Status**: DONE
- **Spec directory**: `specs/archive/004-deepen-core-modules`
- **Branch**: `feat/deepen-core-modules`
- **Base commit**: `1a7f7d9` (end of prep). The branch was created from `stable` at `986867a`.
- **Head commit**: the commit that adds this report. Code head: `8bcbb31`.
- **Wall-clock time**: about 45 minutes for implementation and review.

## 1. Results by chunk

| # | Chunk (phase in tasks.md) | Tasks | ✅ / ⚠️ / ❌ | Commits | Flagged by the subagent |
| --- | --- | --- | --- | --- | --- |
| 1 | Phase 1: Setup | T001–T002 | 2 / 0 / 0 | `737b093` | Baseline before any change: 484 tests passed, 19 skipped, lint clean. The 19 skips are `tests/unit/test_tools.py`, which needs a live Infrahub. |
| 2 | Phase 2 and Phase 3: Foundational and US1 (session branch) | T003–T011 | 8 / 1 / 0 | `0511bf9` | T009 ⚠️: every old test has a replacement, except one assertion (the lock-user count returns to empty), which has no equivalent through the interface. `SessionBranches` has public methods that the contract does not list (`get`, `set`, `discard`, `lock`, `default_branch`). |
| 3 | Phase 4: US2 (connection) | T012–T020 | 9 / 0 / 0 | `b15e749` | The FR-007 test is in `test_connection.py`, because `test_tools.py` is skipped without a live Infrahub. Patches of `InfrahubClient` in tests now target `infrahub_mcp.connection.InfrahubClient`. `health_check` has an `assert` that mypy needs. |
| 4 | Phase 5: US3 (filters) | T021–T024 | 4 / 0 / 0 | `2874244` | None |
| 5 | Phase 6: US4 (errors) | T025–T031 | 7 / 0 / 0 | `7f84059` | `tests/transport/test_server.py::test_resource_error_preserves_session` now expects the new resource text (FR-012). |
| 6 | Phase 7: Polish | T032–T035 | 4 / 0 / 0 | `f5ce8c0` | Integration tests ran because Docker was available: 12 passed. |
| — | Orchestrator fixup | — | — | `94b556c` | Aligned the markdown tables in the spec files so `rumdl` passes. |
| — | Fixes from the review | — | — | `8bcbb31` | See §5. |

## 2. Tasks not completed

None. All 35 tasks are `[X]`.

## 3. Local-pass evidence

All tests ran on macOS with Python 3.13.5 in the uv virtual environment. The unit and transport tests need no external service, and the integration tests used Docker through infrahub-testcontainers.

| Test id | Type | Run command | Passed at (ISO 8601) | Environment | Verbatim pass line |
| --- | --- | --- | --- | --- | --- |
| `tests/unit/test_session_branch.py::*` (all 57 old tests mapped in `test-map.md`, plus `TestGetDefaultBranch::test_looks_up_once_and_caches`, `::test_falls_back_to_main`) | unit | `uv run pytest tests/unit/test_session_branch.py tests/unit/test_write_graphql.py tests/unit/test_branch_pattern.py tests/unit/test_auth.py tests/unit/test_token_passthrough.py tests/unit/test_traversal.py -q` | 2026-12-02T09:50:01Z | n/a | `186 passed in 2.02s` |
| Modified: `test_write_graphql.py`, `test_branch_pattern.py`, `test_auth.py`, `test_token_passthrough.py`, `test_traversal.py` | unit | same command as the row above | 2026-12-02T09:50:01Z | n/a | `186 passed in 2.02s` |
| `tests/unit/test_connection.py::TestGetSessionInfoAddress::test_get_session_info_lowercase_address` (FR-007, SC-008) | unit | `uv run pytest tests/unit/test_connection.py -k lowercase_address -q` | 2026-12-02T09:57:29Z (it failed at 09:52:05Z, before the fix) | n/a | `1 passed, 58 deselected in 0.02s` |
| `tests/unit/test_connection.py::*` (59 tests: `TestEnvGet`, `TestConnectionSettings`, `test_is_passthrough`, `TestValidateStartup`, `TestCreateSharedClient`, `TestGetClient` including `test_passthrough_never_returns_shared_client`, `TestMissingCredentialMessageParity`, `TestPrimeEnvFromDotenv`) and modified `test_config.py`, `test_server_env.py`, `test_health.py`, `test_token_passthrough.py` | unit | `uv run pytest tests/unit/test_connection.py tests/unit/test_config.py tests/unit/test_server_env.py tests/unit/test_health.py tests/unit/test_token_passthrough.py -q` | 2026-12-02T09:57:31Z | n/a | `169 passed in 0.34s` |
| `tests/unit/test_schema_expand.py::test_build_filter_list_without_peers`, `::test_build_filter_list_skips_missing_peer`, `::test_fetch_peer_schemas_fetches_each_unique_peer_once`, `::test_schema_detail_filters_match_validate_filters` | unit | `uv run pytest tests/unit tests/transport -q` | 2026-12-02T09:59:11Z | n/a | `522 passed, 19 skipped in 32.07s` |
| `tests/unit/test_errors.py::*` (29 tests, including the 11 moved `TestPrivilegedMutationGuard` tests and `test_schema_resource_unknown_kind_lists_valid_kinds`) | unit | `uv run pytest tests/unit/test_errors.py -q` | 2026-12-02T10:25:35Z | n/a | `29 passed in 0.03s` |
| `tests/transport/test_server.py::test_resource_error_preserves_session` (modified) | transport | `uv run pytest tests/unit tests/transport -q` | 2026-12-02T10:25:27Z | n/a | `540 passed, 19 skipped in 34.27s` |
| Integration tests (unchanged; regression check, re-run on code head `8bcbb31`) | integration | `uv run pytest -m integration -q -p no:pytest-infrahub-performance-test` | 2026-12-02T10:30:10Z | Docker, infrahub-testcontainers | `12 passed, 568 deselected, 5 warnings in 129.33s (0:02:09)` |

**Final gate** (after the fixes from the review): `uv run pytest tests/unit tests/transport -q` → `540 passed, 19 skipped in 34.27s`. The baseline was 484 passed and 19 skipped. `invoke format lint`, `ruff check .`, `ty check .` and `pre-commit run --from-ref 986867a --to-ref HEAD` all pass.

**Mutation check for the dropped T009 assertion** (2026-12-02T10:29Z): with the lock-user decrement removed from `SessionBranches.lock`, `uv run pytest tests/unit/test_session_branch.py -q` gives `2 failed, 49 passed`. The failing tests are `TestSessionStateLifecycle::test_lock_trim_skips_locks_in_use` and `::test_lock_with_waiters_is_not_dropped_after_release`. So the remaining tests still detect a broken lock-user count, and the code was restored after the check.

**SC-001 and SC-007**: SC-001 holds. Every existing test passes, and the only test changes move tests onto the new interfaces, except the one dropped assertion described in §5 and the transport test that expects the FR-012 text. SC-007 holds with one note: the new test files patch only `fastmcp.server.dependencies.get_access_token` and `infrahub_mcp.connection.InfrahubClient`. These are the FastMCP and SDK adapters at the seam. No test patches a function inside the new modules.

**Checks of the success criteria** (T034): SC-002, SC-003 and SC-004 have no matches. For SC-005, "Schema not found for kind" and `gql_parse(` each appear once, both in `errors.py`. For SC-006, the filter names are built only in `schema.build_filter_list`.

## 4. Review findings

Review mode: command (/code-review). The review ran at effort `xhigh` over `1a7f7d9..HEAD`.

The review reported no important findings. Its function-by-function comparison found the same behaviour before and after, except for the three changes the spec plans.

| Severity | File | Summary | Outcome |
| --- | --- | --- | --- |
| nit | `src/infrahub_mcp/connection.py:147` | `ConnectionSettings` printed `api_token` and `password` in its `repr` | Fixed in `8bcbb31` (`field(repr=False)`) |
| nit | `src/infrahub_mcp/constants.py:17` | `PASSTHROUGH_AUTH_MODES` was a public, mutable set | Fixed in `8bcbb31` (`frozenset`) |
| nit | `src/infrahub_mcp/schema.py:54,80,115` | New public functions typed `schema: Any`, which AGENTS.md forbids without a reason | Fixed in `8bcbb31` (`MainSchemaTypesAPI`) |
| nit | `src/infrahub_mcp/errors.py:64` | Quoted forward references instead of `from __future__ import annotations` | Fixed in `8bcbb31` |
| nit | `changelog/+deepen-core-modules.housekeeping.md` | Changes that clients see were listed as housekeeping | Fixed in `8bcbb31`: a new `changed` fragment covers the resource hint and the cached default branch in `propose_changes` |
| nit | `src/infrahub_mcp/tools/write.py:272` | `propose_changes` caches the default branch, including the `"main"` fallback, until the server restarts | Deferred. Planned by FR-004 and stated in the spec's Assumptions. Not caching the fallback would also change `reset_session_branch`. |
| nit | `src/infrahub_mcp/resources/schema.py:62` | The not-found path of the schema resource makes a second SDK call, which can fail and hide the not-found message | Deferred |
| pre_existing | `src/infrahub_mcp/session_branch.py:321` | With a fixed `branch_pattern`, the first write after each server restart fails, even when the branch is open and writable | Deferred. Present on `stable`. Worth a separate issue. |
| pre_existing | `src/infrahub_mcp/errors.py:32` | The `mutate_graphql` blocklist may not cover mutations that merge or approve a proposed change. The mutation names are not confirmed. | Deferred. Present on `stable`. Worth a security review. |
| pre_existing | `src/infrahub_mcp/session_branch.py:432` | A branch deleted during a write does not match the read-only markers, so the caller gets the generic remediation | Deferred. Present on `stable` |
| pre_existing | `src/infrahub_mcp/session_branch.py:363` | A `GraphQLError` from `branch.get` in the stale-branch check is not mapped to a `ToolError` | Deferred. Present on `stable` |
| pre_existing | `src/infrahub_mcp/session_branch.py:273` | Branch-create errors that mention "unique" or "duplicate" are treated as name conflicts | Deferred. Present on `stable` |

The orchestrator also fixed one finding that `ty check .` reported in CI: in `tests/unit/test_errors.py`, `SchemaNotFoundError` received a dictionary instead of a string. Fixed in `8bcbb31`.

## 5. Autonomous decisions

- **Phase 2 and Phase 3 ran as one chunk.** Phase 2 makes `AppContext.session_branches` a required field of type `SessionBranches`, which Phase 3 creates. Run alone, Phase 2 would leave the tree unable to import.
- **The FR-007 test moved** from `tests/unit/test_tools.py` to `tests/unit/test_connection.py`. `test_tools.py` is skipped whenever no live Infrahub is available, so the test would never have run.
- **One session-branch assertion was dropped**: the check that the lock-user count returns to empty. It has no equivalent through the new interface, which is recorded in `test-map.md`. The lock-trim tests still fail when the lock-trim logic is broken on purpose.
- **`SessionBranches` interface**: it has public methods `get`, `set`, `discard`, `lock` and `default_branch`, which the contract does not list. Without them, the module functions would need `noqa: SLF001`. Its private attributes are still not accessed outside the class.
- **Review triage**: the five nits introduced by this branch were small and in one place each, so they were fixed. The pre-existing findings were left for separate work.
- **Hivemind**: the subagents did not read Hivemind. The orchestrator read it at the end. No recorded decision conflicts with the new layout. One note says the planned telemetry work (INFP-782) uses `utils._validated_session_id`, which now lives in `session_branch.py`. Two notes were added: the module layout and decisions, and the pre-existing bugs.
- **Plan text**: the plan originally said "FastMCP 3.x"; it was corrected to the repository's pinned FastMCP 4.1.3 during archival.
- **`ruff format` and the contract file**: `ruff format` rewrites the Python blocks in `contracts/module-interfaces.md`. Each chunk reverted that file.

## 6. Suggested next steps

1. Review the branch and open a pull request with the label `changes/patch` or `changes/minor`. The branch carries a `fixed`, a `changed` and a `housekeeping` fragment.
2. Open issues for the pre-existing findings. The most important are the fixed branch pattern that fails after a restart, and the `mutate_graphql` blocklist and proposed-change mutations.
3. Before merging, review [ADR 0011](../../../dev/adr/0011-core-module-ownership.md), which records the module boundaries and their integration with the schema cache.

## 7. Integration with the current stable branch

The branch was merged with `stable` at `adf470e`, which includes the schema
cache from ADR 0010. Cache storage and locks now live on `context.AppContext`,
and the cache reuses the request client through `connection.resolve_client()`.
The kind-error helper reads through the cache, while `schema.build_filter_list()`
remains the single source for the filters that schema detail advertises and
`get_nodes` accepts. The older `fetch_peer_schemas()` described in the plan
was replaced by the cache-aware `get_peer_schemas()`.

The combined tree passed `uv run invoke format ci` (742 passed, 23 skipped,
12 integration tests deselected) and the separate integration run
`uv run pytest -m integration -q -p no:pytest-infrahub-performance-test`
(12 passed). The final spec was archived and its durable decisions recorded
in ADR 0011.
