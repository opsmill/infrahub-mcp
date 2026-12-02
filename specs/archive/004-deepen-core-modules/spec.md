# Feature Specification: Deepen the core modules of the Infrahub MCP server

**Feature Branch**: `feat/deepen-core-modules`
**Created**: 2026-12-02
**Status**: Completed
**Input**: User description: "for 1, 2, 3 and 4 in this order" — candidates 1 to 4 of the architecture review of `stable` at 986867a: session branch module, Infrahub connection module, one source for `get_nodes` filters, error mapping module. Behaviour-preserving, except for one bug fix in `get_session_info`.

## Context

Four concepts of the server are each implemented in several places. Recent history shows the cost: five consecutive commits each fixed one copy of the credential-lookup rule, and one copy is still wrong. This feature gives each concept one owner, so a future change to it lands in one place and is tested through one interface.

The people affected are:

- **Maintainers and coding agents** who change the server. They read and test each concept in one place.
- **AI assistants and operators** who use the MCP tools. They see no change in tool names, parameters, results or error categories, except for the bug fix and more consistent error hints.

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Change session branch behaviour in one place (Priority: P1)

A maintainer needs to change how the per-session branch is named, cached, validated, recovered after a read-only write error, or reset. Today the lifecycle is split across the utilities module, the write tools and the auth helpers, and tests change private fields of the application context directly. After this change, one session branch module owns the whole lifecycle, and tools and tests use only its public operations.

**Why this priority**: the session branch is the core safety mechanism for writes (ADRs 0005, 0007, 0009). It is also the largest scattered concept.

**Independent Test**: run the session branch tests against the session branch module with a fake branch client, without touching private fields of the application context. All existing write, reset and recovery tests still pass.

**Acceptance Scenarios**:

1. **Given** a caller with no session branch, **When** a write tool runs, **Then** a session branch is created lazily with the same name pattern, collision retry and sanitization as today.
2. **Given** a cached session branch that was deleted or merged in Infrahub, **When** a write tool runs, **Then** the cached branch is dropped and a new one is created, as today.
3. **Given** a write that fails because the branch is read-only, **When** the write tool handles the error, **Then** it uses the session branch module's recovery operation and the result is the same as today.
4. **Given** `propose_changes` is called without a target branch, **When** it resolves the default branch, **Then** it uses the same default-branch lookup as the rest of the session branch module.
5. **Given** any module outside the session branch module, **When** its source is searched, **Then** it does not read or write the private session-branch fields of the application context.

---

### User Story 2 - Resolve Infrahub connection settings in one place (Priority: P1)

An operator sets the Infrahub address and credentials through environment variables or a `.env` file, in any letter case, in any of the supported auth modes. A maintainer who changes how these are read changes one connection module. As a bug fix, `get_session_info` reports the address even when the variable name is lowercase.

**Why this priority**: this rule broke five times in recent history and is broken today in `get_session_info`.

**Independent Test**: give the connection module an environment as a plain mapping (no process-environment patching) and check the resolved address, credentials, conflict errors and missing-credential messages for each auth mode.

**Acceptance Scenarios**:

1. **Given** the environment contains `infrahub_address` in lowercase, **When** `get_session_info` is called, **Then** it reports that address instead of "unknown".
2. **Given** each auth mode (`none`, `oidc`, `token-passthrough`, `basic-passthrough`), **When** the server starts with the same environment as today, **Then** it accepts or rejects the configuration exactly as today, with the same messages.
3. **Given** a passthrough auth mode, **When** a request arrives without credentials, **Then** the error message is the same text as today and comes from one place.
4. **Given** a shared-client auth mode, **When** a tool runs, **Then** it uses the client created at startup, as today.
5. **Given** the server code, **When** it decides whether an auth mode is a passthrough mode, **Then** it uses the one shared definition of passthrough modes.

---

### User Story 3 - One list of valid `get_nodes` filters (Priority: P2)

An AI assistant reads a kind's schema detail, which lists the filters `get_nodes` accepts, then calls `get_nodes` with one of them. The filters that validation accepts are the same filters the schema detail lists, because both come from one function.

**Why this priority**: today the two lists are computed separately and can drift, which would make the assistant's correct input fail.

**Independent Test**: for a kind with attributes and relationships, compare the filter list in the schema detail with the set `get_nodes` accepts; they are equal by construction and covered by one test of the shared function.

**Acceptance Scenarios**:

1. **Given** a kind with relationships to peers, **When** the schema detail is built and **When** `get_nodes` validates filters, **Then** both use the same filter set.
2. **Given** an invalid filter, **When** `get_nodes` is called, **Then** the error and its hint are the same as today.
3. **Given** a kind with several relationships, **When** the filter set is built, **Then** peer schemas are fetched concurrently, not one at a time.

---

### User Story 4 - One error mapping for tools and resources (Priority: P2)

An AI assistant calls a tool or reads a resource with an unknown kind, or sends a GraphQL document the server does not allow. It receives an error with the same remediation hint wherever the error happens. A maintainer changes a hint in one error mapping module.

**Why this priority**: the kind-not-found hint is copied six times, the GraphQL document checks twice, and the schema resource gives a different error for the same cause.

**Independent Test**: test the error mapping module directly with a table of SDK exceptions and contexts, and check the resulting error text and category.

**Acceptance Scenarios**:

1. **Given** an unknown kind, **When** any of `get_nodes`, `search_nodes`, `get_schema`, `node_upsert` or `node_delete` is called, **Then** the error names the kind and lists valid kinds, with the same wording in every tool.
2. **Given** an unknown kind, **When** the schema resource is read, **Then** the error also lists valid kinds.
3. **Given** a mutation document sent to `query_graphql`, or a privileged mutation sent to `mutate_graphql`, **When** the tool validates it, **Then** the error is the same as today and the check runs in one place.
4. **Given** a tool error, **When** it reaches the client, **Then** it is still returned as an `isError` tool result (decisions in #218 and #237), it is written once to the server log, and the client still receives the same log notification.

---

### Edge Cases

- Two concurrent requests from the same caller create only one session branch, as today (per-key lock).
- The session-branch cache stays bounded (LRU), as today.
- `.env` priming still affects only the four Infrahub connection keys and never overrides variables already set in the process environment.
- Both uppercase and lowercase forms of a variable set to different values: behaviour stays as today.
- In passthrough mode, the health check behaves as today.
- An SDK exception that the error mapping module does not recognize still becomes a generic tool error without internal details.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: The system MUST keep all MCP tool, resource and prompt names, parameters and result shapes unchanged.
- **FR-002**: The system MUST keep session-branch behaviour unchanged: naming pattern, sanitization, lazy creation, collision retry, validation, recovery, reset or switch, bounded cache and per-caller locking.
- **FR-003**: One session branch module MUST own the session-branch lifecycle, including the read-only write-error classification and the default-branch lookup; no other module may read or write its state directly.
- **FR-004**: `propose_changes` MUST use the session branch module's default-branch lookup.
- **FR-005**: One connection module MUST resolve the Infrahub address and credentials from an environment mapping, including `.env` priming and case-insensitive lookup, and MUST build clients for shared and passthrough auth modes.
- **FR-006**: The connection module MUST own the missing-credential messages used by the client factory and the passthrough middleware.
- **FR-007**: `get_session_info` MUST report the Infrahub address when the variable name is in any letter case.
- **FR-008**: The server MUST use one definition of the passthrough auth modes.
- **FR-009**: Startup validation MUST accept and reject the same configurations as today, with the same messages (ADR 0006).
- **FR-010**: One function MUST compute the valid `get_nodes` filters for a kind; the schema detail and filter validation MUST both use it.
- **FR-011**: One error mapping module MUST resolve kinds (raising with the list of valid kinds), turn SDK exceptions into tool errors with remediation hints, and hold the GraphQL document policy.
- **FR-012**: The schema resource MUST give the same kind-not-found hint as the tools.
- **FR-013**: Tool errors MUST still reach the client as `isError` results. Each error MUST be written once to the server log, and the log notification the client receives MUST stay as it is today.
- **FR-014**: The middleware order MUST stay unchanged (ADR 0002).
- **FR-015**: The change MUST NOT add runtime or development dependencies.
- **FR-016**: Authentication behaviour MUST stay unchanged (ADR 0003).
- **FR-017**: The four modules MUST be delivered in this order: session branch, connection, filters, error mapping; each step MUST leave the test suite and linters passing.

### Key Entities

- **Session branch**: the per-caller Infrahub branch that receives writes. Identified by a key derived from the caller identity; has a name, a cache entry and a lock.
- **Infrahub connection settings**: address and credentials resolved from the environment for one auth mode.
- **Valid filter set**: the filters `get_nodes` accepts for a kind, derived from its attributes and its relationships' peers.
- **Tool error**: the error an MCP client receives, with a category and a remediation hint.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: The full existing test suite passes after each of the four steps, with only test changes that move tests onto the new interfaces.
- **SC-002**: Zero references to private session-branch fields of the application context outside the session branch module, in source and tests.
- **SC-003**: Zero direct process-environment reads for Infrahub connection settings outside the connection module.
- **SC-004**: The passthrough auth-mode set is defined once and written out inline zero times.
- **SC-005**: The kind-not-found hint text exists in exactly one place, and the GraphQL document policy in exactly one place.
- **SC-006**: The `get_nodes` filter set is computed in exactly one function.
- **SC-007**: A test of each of the four modules runs through its public interface only, with no patching of module internals.
- **SC-008**: The lowercase `infrahub_address` case of `get_session_info` is covered by a test that fails before the fix and passes after it.

## Assumptions

- "Behaviour-preserving" means identical results and error categories for clients. Error text may change only where this spec says so (FR-012) or where two copies already differ; in that case the most informative existing text is kept.
- The modules may be new files or existing files; the spec does not fix file names.
- The utilities module may shrink but is not removed (candidate 5 is out of scope). The traversal `_impl` functions are out of scope (candidate 6).
- Because of FR-004, `propose_changes` uses the shared default-branch lookup. An observed default branch stays cached until restart; when Infrahub reports none, the `main` fallback is returned without caching so a later lookup can discover the default.
- A changelog fragment is needed for the `get_session_info` fix (`fixed`) and one for the refactor (`housekeeping`).
- `dev/knowledge/architecture.md` is updated to name the four modules, as the constitution requires for architecture changes.
- No user-facing documentation change is needed, because tool behaviour does not change.
