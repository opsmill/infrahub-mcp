# 11. One Owner for Each Core MCP Concern

**Status:** Accepted
**Date:** 2026-12-02
**Author:** @bkohler
**Updated:** 2026-12-30 — `connection.py` owns the default-branch lookup and `schema.py` owns the kind-not-found hints, so that no module imports another one in a cycle

## Context

Session-branch state, Infrahub connection settings, node filter names and
client error messages were each spread across several modules. Changes to a
rule had to be repeated at its call sites; the connection address was still
read case-sensitively by `get_session_info` after the other readers had been
fixed. The schema cache introduced in [ADR 0010](0010-hash-validated-schema-cache.md)
also needs every schema reader to use the same request client and branch
snapshot.

## Decision

Give each concern one owner and keep tools and resources as thin adapters:

- `context.py` defines `AppContext`. The lifespan supplies a required
  `SessionBranches` instance, while `AppContext` also holds the process-wide
  schema cache and its per-branch locks. The state types are imported for type
  checking only to avoid a module import cycle.
- `session_branch.py` owns branch naming, creation, reuse, recovery and reset.
  Other modules use its public functions and never reach into its state.
- `connection.py` owns environment lookup, `.env` priming, startup validation,
  credential messages, client creation and default-branch lookup.
  `propose_changes` uses that shared lookup. An observed default branch is
  cached for the process lifetime; the `main` fallback is returned without
  caching so a later lookup can discover the real default. `resolve_client()`
  carries an already-created request client through schema reads. In passthrough
  modes a client is still created per request, so one caller's validated
  credential cannot validate another caller's cache read.
- `schema.py` builds filter names in `build_filter_list()`. Both schema detail
  and `get_nodes` validation use it. Peer schemas come from the same cached
  branch snapshot where possible; a missing peer can trigger cache
  revalidation, as described in ADR 0010. The module also owns the
  kind-not-found hints. Kind resolution uses the schema cache, and the same
  valid kind list is available to tools and the schema resource.
- `errors.py` owns tool error formatting and the GraphQL document policy.

The MCP tool, resource and prompt contracts stay the same. The intentional
client-visible changes are the lowercase `infrahub_address` fix in
`get_session_info`, the valid-kind hint in the schema resource, and the shared
default-branch lookup in `propose_changes`.

## Consequences

- A maintainer can change each rule in one module, and tests can exercise its
  public interface. The old catch-all `utils.py` retains only node rendering.
- Schema reads must thread the request client through the cache and error
  paths. A helper that silently constructs another passthrough client would
  repeat credential validation and could change which caller is authorized.
- The process-wide default branch may become stale if an operator changes it
  while the server is running. This was already true of session-branch reset;
  restarting the server refreshes it. A missing default is retried rather
  than permanently caching `main`.

## Alternatives Considered

### Keep the shared rules in `utils.py`

Rejected because unrelated state and policies would continue to share one
large module, and a change could still be made in only one of several callers.

### Compute filters and kind errors in each tool

Rejected because the schema detail could advertise a filter that `get_nodes`
rejects, and callers could receive different guidance for the same missing
kind. One builder and one error mapping keep the contracts aligned.

### Populate the schema cache inside `get_client()`

Rejected for the reason in ADR 0010: client creation is credential plumbing,
and not every operation needs schema data. Explicit cache calls keep the
upstream work visible and reuse the exact client the caller supplied.

## References

- [Feature spec](../../specs/archive/004-deepen-core-modules/spec.md)
- [Implementation report](../../specs/archive/004-deepen-core-modules/opsmill-implement-report.md)
- [ADR 0009](0009-session-branch-key-without-mcp-sessions.md) for branch keys and isolation
- [ADR 0010](0010-hash-validated-schema-cache.md) for cache freshness and caller validation
