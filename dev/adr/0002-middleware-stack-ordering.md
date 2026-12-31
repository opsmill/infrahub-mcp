# 2. Middleware Stack Ordering

**Status:** Accepted
**Date:** 2026-04-21
**Author:** @bkohler
**Updated:** 2026-12-25 — layer order, class names and activation brought in line with `configure_middleware()` in `src/infrahub_mcp/middleware.py`
**Updated:** 2026-12-28 — `TaskAwareRateLimitingMiddleware` moved outside `SafeRetryMiddleware`
**Updated:** 2026-12-30 — `UsageTelemetryMiddleware` added after `MetricsMiddleware` ([ADR 0015](0015-anonymous-usage-reporting.md))

## Context

The Infrahub MCP server requires multiple cross-cutting concerns — observability, error handling, retry, rate limiting, caching, authentication, read-only enforcement, and audit logging. These must intercept every tool call and resource read in a predictable, debuggable order.

FastMCP provides a middleware composition pattern where middleware classes are added to the server and executed as an ordered chain. The question was: how to organize the middleware layers (18 today), and whether to compose them once at startup or rebuild per request.

## Decision

Compose an 18-layer middleware stack once at startup via a single `configure_middleware()` function in `middleware.py`. The stack is ordered outermost (first to run) to innermost (closest to tool execution):

1. `RequestIdMiddleware` — correlation ID
2. `MetricsMiddleware` — Prometheus counters
3. `UsageTelemetryMiddleware` — tool call and session counts for the anonymous usage reports
4. `OTelTracingMiddleware` — OpenTelemetry spans
5. `ToolResultErrorHandlingMiddleware` — exception translation
6. `InfrahubConnectionMiddleware` — SDK error handling
7. `TaskAwareRateLimitingMiddleware` — token-bucket throttling, except for the requests that read or cancel an MCP task
8. `SafeRetryMiddleware` — transient failure retry, skipping non-idempotent tool calls and the tools that wait for Infrahub
9. `StructuredLoggingMiddleware` — JSON logs
10. `DetailedTimingMiddleware` — timing breakdown
11. `AuthMiddleware` — OIDC scope enforcement
12. `TokenPassthroughMiddleware` — credential presence
13. `ReadOnlyMiddleware` — write tool filtering
14. `AuditMiddleware` — tool and resource access log
15. `ResponseCachingMiddleware` — TTL-based cache
16. `DereferenceRefsMiddleware` — JSON Schema `$ref` resolution
17. `PingMiddleware` — HTTP keep-alive
18. `StrictResponseLimitingMiddleware` — size control (innermost)

Eight layers are always registered: request ID, metrics, error handling, Infrahub connection, structured logging, detailed timing, audit and response limiting. The other ten are registered only when `ServerConfig` enables them. `UsageTelemetryMiddleware` is the only one of them that is on by default: it is registered unless `telemetry_optout` is on and the log level is not `debug`. The stack is configuration-dependent, not request-dependent.

## Consequences

### Positive

- Observability wraps everything — request ID, metrics, and tracing capture the full lifecycle including errors and retries
- Error handling sits before retry, catching non-retryable failures early
- The usage counts sit outside error handling and retry, so a refused call counts as one failed call and a retried call counts once
- Rate limiting sits before retry, so a client request takes one token whatever the number of attempts. In the opposite order, the retries of one request use the tokens of the other clients, and the client receives a rate limit error instead of the error of Infrahub
- Single composition point makes the ordering explicit and debuggable
- Adding a new middleware means one insertion in `configure_middleware()`, nothing else

### Negative

- The stack is composed in one file (`middleware.py`, ~1,100 lines): 12 of the 18 classes are defined there and 6 are imported from FastMCP — large but intentionally centralized
- Ordering bugs are subtle — moving a layer can silently change behavior (for example, caching before auth would bypass auth)

### Neutral

- Auth, passthrough, read-only and audit sit outside caching, so a cached response never skips the permission checks or the audit log
- ReadOnly sits after auth so permission checks happen before tool filtering

## Alternatives Considered

### Scatter middleware across modules

Each concern in its own file (for example, `auth_middleware.py`, `logging_middleware.py`). Rejected: impossible to see the full ordering in one place, hard to debug interaction between layers.

### Per-request middleware construction

Rebuild the stack on every request based on request properties. Rejected: the stack depends on server configuration (fixed at startup), not request properties. Per-request construction adds unnecessary overhead and complexity.
