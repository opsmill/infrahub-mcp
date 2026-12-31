# All middleware classes live here by design (AGENTS.md, ADR 0002), so the module is long.
# pylint: disable=too-many-lines
"""Middleware stack for the Infrahub MCP server.

Composes FastMCP built-in middleware with Infrahub-specific interceptors
for structured logging, request auditing, error handling, response
size control, rate limiting, caching, retries, and observability.

Usage in server.py::

    from infrahub_mcp.middleware import configure_middleware
    configure_middleware(mcp, config)
"""

from __future__ import annotations

import contextvars
import logging
import secrets
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, override

import pydantic_core
from fastmcp.exceptions import DisabledError, FastMCPError, NotFoundError, ToolError, to_mcp_error
from fastmcp.server.auth import restrict_tag
from fastmcp.server.middleware.authorization import AuthMiddleware
from fastmcp.server.middleware.caching import (
    CallToolSettings,
    ListPromptsSettings,
    ListResourcesSettings,
    ListToolsSettings,
    ReadResourceSettings,
    ResponseCachingMiddleware,
)
from fastmcp.server.middleware.dereference import DereferenceRefsMiddleware
from fastmcp.server.middleware.error_handling import (
    ErrorHandlingMiddleware,
    RetryMiddleware,
)
from fastmcp.server.middleware.logging import StructuredLoggingMiddleware
from fastmcp.server.middleware.middleware import (
    CallNext,
    Middleware,
    MiddlewareContext,
)
from fastmcp.server.middleware.ping import PingMiddleware
from fastmcp.server.middleware.rate_limiting import RateLimitingMiddleware
from fastmcp.server.middleware.response_limiting import (
    ResponseLimitingMiddleware,
)
from fastmcp.server.middleware.timing import DetailedTimingMiddleware
from fastmcp.tools.base import InputRequiredToolResult, ToolResult
from infrahub_sdk.exceptions import ServerNotReachableError
from mcp import MCPError

from infrahub_mcp.auth import get_passthrough_basic, get_passthrough_token, get_user_from_token
from infrahub_mcp.connection import MISSING_BASIC_MSG, MISSING_TOKEN_MSG, get_client_config
from infrahub_mcp.constants import (
    AUTH_MODE_BASIC_PASSTHROUGH,
    AUTH_MODE_OIDC,
    AUTH_MODE_TOKEN_PASSTHROUGH,
    PASSTHROUGH_AUTH_MODES,
)
from infrahub_mcp.context import get_app_context, is_session_initialized, validated_session_id
from infrahub_mcp.infrahub_errors import find_infrahub_error
from infrahub_mcp.telemetry import is_telemetry_active

if TYPE_CHECKING:
    from collections.abc import Generator, Sequence

    import mcp.types as mt
    from fastmcp import FastMCP
    from fastmcp.tools.base import Tool
    from fastmcp_tasks.models import CreateTaskResult

    from infrahub_mcp.config import ServerConfig
    from infrahub_mcp.telemetry import TelemetryReporter

logger = logging.getLogger("infrahub_mcp.middleware")

# Tag used on all write tools (node_upsert, node_delete, propose_changes, mutate_graphql).
# The ReadOnlyMiddleware filters by this tag rather than hardcoding tool names,
# so any new write tool automatically gets blocked if tagged "write".
WRITE_TAG = "write"

# Resource URI prefixes whose responses are governed by the hash-validated schema
# cache (``schema_cache.py``) and must NOT be cached at the FastMCP TTL layer when
# the schema cache is enabled. The schema cache provides bounded staleness via the
# upstream ``/api/schema/summary`` hash; a TTL layer above it would short-circuit
# that correctness guarantee with a longer stale window.
_SCHEMA_RESOURCE_URI_PREFIXES: tuple[str, ...] = (
    "infrahub://schema",
    "infrahub://graphql-schema",
)

# ContextVar for propagating the request ID to downstream middleware and log filters.
current_request_id: contextvars.ContextVar[str | None] = contextvars.ContextVar("current_request_id", default=None)


async def _resolve_tool(context: MiddlewareContext[mt.CallToolRequestParams]) -> Tool | None:
    """Return the tool a ``tools/call`` request names, or ``None`` when it cannot be resolved."""
    if context.fastmcp_context is None:
        return None
    return await context.fastmcp_context.fastmcp.get_tool(context.message.name)


def _is_write_tool(tool: Tool) -> bool:
    """Return whether ``tool`` is tagged ``"write"``."""
    return WRITE_TAG in (tool.tags or set())


# ---------------------------------------------------------------------------
# Request correlation
# ---------------------------------------------------------------------------


class RequestIdMiddleware(Middleware):
    """Inject a unique request ID into every request for traceability.

    The ID is stored in the ``current_request_id`` context variable so that
    downstream middleware, tool handlers, and log filters can include it
    for correlation.  It is also logged at the start and end of processing.
    """

    @override
    async def on_message(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        request_id = secrets.token_hex(8)
        token = current_request_id.set(request_id)
        method = context.method or "unknown"
        logger.info(
            "request_start request_id=%s method=%s",
            request_id,
            method,
        )
        try:
            result = await call_next(context)
            logger.info(
                "request_end request_id=%s method=%s status=ok",
                request_id,
                method,
            )
            return result
        except Exception:
            logger.warning(
                "request_end request_id=%s method=%s status=error",
                request_id,
                method,
            )
            raise
        finally:
            current_request_id.reset(token)


# ---------------------------------------------------------------------------
# Read-only enforcement
# ---------------------------------------------------------------------------


class ReadOnlyMiddleware(Middleware):
    """Enforce read-only mode at the middleware layer.

    Uses the ``"write"`` tag on tools to identify write operations.
    Any new tool tagged ``"write"`` is automatically blocked — no hardcoded
    tool name list required.

    Provides two layers of protection:

    1. **Tool hiding** — ``on_list_tools`` filters tools tagged ``"write"``
       from discovery so LLMs never see them.
    2. **Call rejection** — ``on_call_tool`` resolves the tool and blocks it
       if tagged ``"write"``, catching hardcoded tool names that bypass discovery.

    The fallback path (when ``fastmcp_context`` is unavailable) is
    **fail-closed**: only tools in a known read-only allowlist are
    permitted; any unknown tool is blocked.

    This is defense-in-depth on top of the ``mcp.mount()`` gating in
    ``server.py``, which hides write tools at registration time.
    """

    # Known read-only tools used as an allowlist when tag-based resolution
    # is unavailable (fastmcp_context is None).  Fail-closed: any tool NOT
    # in this set is blocked.
    _KNOWN_READ_ONLY_TOOLS: frozenset[str] = frozenset(
        {
            "get_schema",
            "query_graphql",
            "get_nodes",
            "search_nodes",
            "get_session_info",
            "find_paths",
            "find_reachable",
            "wait_for_task",
            "wait_for_proposed_change_checks",
            "get_branch_diff",
            "get_generators",
        }
    )

    @override
    async def on_list_tools(
        self,
        context: MiddlewareContext[mt.ListToolsRequest],
        call_next: CallNext[mt.ListToolsRequest, Sequence[Tool]],
    ) -> Sequence[Tool]:
        tools = await call_next(context)
        filtered = [t for t in tools if not _is_write_tool(t)]
        hidden = len(tools) - len(filtered)
        if hidden:
            logger.debug("read_only_filter hidden_tools=%d", hidden)
        return filtered

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name

        # Resolve the tool to check its tags dynamically.
        # Fail-closed: when the tool cannot be resolved, only allow known read-only tools.
        tool = await _resolve_tool(context)
        is_write = _is_write_tool(tool) if tool is not None else tool_name not in self._KNOWN_READ_ONLY_TOOLS

        if is_write:
            logger.warning("read_only_blocked tool=%s", tool_name)
            raise MCPError(
                code=-32601,
                message=(
                    f"Tool '{tool_name}' is not available in "
                    "read-only mode. Write operations are "
                    "disabled on this server."
                ),
            )
        return await call_next(context)


# ---------------------------------------------------------------------------
# Token passthrough — fail-closed gate
# ---------------------------------------------------------------------------


class TokenPassthroughMiddleware(Middleware):
    """Fail-closed gate for request-level passthrough auth modes.

    Rejects tool calls and resource reads when no passthrough credential is
    present in the current request context. Credentials are extracted by the
    ASGI-level ``_CredentialsPassthroughASGI`` middleware and stored in one of
    two ``ContextVar`` instances (Bearer token or Basic user/password). This
    middleware simply enforces their presence.
    """

    def __init__(self, mode: str = AUTH_MODE_TOKEN_PASSTHROUGH) -> None:
        self._mode = mode

    def _missing_credential(self) -> bool:
        if self._mode == AUTH_MODE_BASIC_PASSTHROUGH:
            return get_passthrough_basic() is None
        return get_passthrough_token() is None

    def _error_message(self) -> str:
        if self._mode == AUTH_MODE_BASIC_PASSTHROUGH:
            return MISSING_BASIC_MSG
        return MISSING_TOKEN_MSG

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        if self._missing_credential():
            raise MCPError(code=-32001, message=self._error_message())
        return await call_next(context)

    @override
    async def on_read_resource(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        if self._missing_credential():
            raise MCPError(code=-32001, message=self._error_message())
        return await call_next(context)


# ---------------------------------------------------------------------------
# Error handling — tool errors stay tool results
# ---------------------------------------------------------------------------


def _is_tool_call_error(error: Exception, context: MiddlewareContext[Any]) -> bool:
    """Return whether ``error`` on this request is one FastMCP reports to the client itself."""
    return context.method == "tools/call" and isinstance(error, (FastMCPError, NotFoundError, DisabledError))


class ToolResultErrorHandlingMiddleware(ErrorHandlingMiddleware):
    """``ErrorHandlingMiddleware`` that keeps tool call errors as ``isError`` results.

    The MCP spec reports tool execution errors in the result with ``isError: true``
    so the model can read the message and correct its call. FastMCP builds that
    result from a ``FastMCPError`` that leaves the middleware chain: a ``ToolError``,
    a ``ValidationError`` for invalid arguments, or an ``AuthorizationError`` for a
    scope denial. MCP SDK 2.x sends any ``MCPError`` as a JSON-RPC error instead,
    and the parent class would turn these errors into ``MCPError(-32603)``, so they
    are re-raised unchanged here.

    An unknown or disabled tool is a protocol error: ``to_mcp_error`` maps it to
    ``-32602``, as SEP-2164 requires, instead of the ``isError`` result that
    FastMCP's ``tools/call`` handler would return. Every other error keeps the
    parent's mapping.

    These tool call errors are logged here at ``WARNING`` at most, because they are
    caused by the call, not by a server fault. FastMCP core logs an error raised
    while the tool runs, but not an unknown tool or an error that a middleware
    raises. They are still counted for ``/metrics``.
    """

    @override
    def _transform_error(self, error: Exception, context: MiddlewareContext[Any]) -> Exception:
        if _is_tool_call_error(error, context):
            if self.transform_errors and isinstance(error, (NotFoundError, DisabledError)):
                return to_mcp_error(error)
            return error
        return super()._transform_error(error, context)

    @override
    def _log_error(self, error: Exception, context: MiddlewareContext[Any]) -> None:
        if not _is_tool_call_error(error, context):
            super()._log_error(error, context)
            return

        error_type = type(error).__name__
        method = context.method or "unknown"
        error_key = f"{error_type}:{method}"
        self.error_counts[error_key] = self.error_counts.get(error_key, 0) + 1
        level = min(getattr(error, "log_level", logging.WARNING), logging.WARNING)
        self.logger.log(
            level,
            "Error in %s: %s: %s",
            method,
            error_type,
            error,
            exc_info=error if self.include_traceback else None,
        )
        if self.error_callback:
            try:
                self.error_callback(error, context)
            except Exception as callback_error:  # noqa: BLE001 — same guard as the parent class
                self.logger.error("Error in error callback: %s", callback_error)


# ---------------------------------------------------------------------------
# Infrahub connection errors — friendly messages
# ---------------------------------------------------------------------------


class InfrahubConnectionMiddleware(Middleware):
    """Replace an error whose cause does not depend on the tool with its message in ``infrahub_errors``.

    The client then reads what to check, instead of the message of the SDK.

    FastMCP wraps an exception raised in a tool in ``ToolError(...) from exc``
    before the middleware chain sees it, so the error's ``__cause__`` is checked
    as well. On ``tools/call`` the message is raised as a ``ToolError``, which
    reaches the client as a result with ``isError: true``. On other methods it
    is raised as an ``MCPError``.
    """

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        return await self._wrap(call_next, context)

    @override
    async def on_read_resource(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        return await self._wrap(call_next, context)

    @staticmethod
    async def _wrap(call_next: CallNext[Any, Any], context: MiddlewareContext[Any]) -> Any:
        try:
            return await call_next(context)
        except MCPError:
            raise
        except Exception as exc:
            if (found := find_infrahub_error(exc)) is None:
                raise
            original, code, message = found
            if context.method == "tools/call":
                raise ToolError(message) from original
            raise MCPError(code=code, message=message) from original


# ---------------------------------------------------------------------------
# Audit trail
# ---------------------------------------------------------------------------


class AuditMiddleware(Middleware):
    """Log every tool call and resource read with structured audit fields.

    Produces log lines parseable by log aggregation tools (ELK, Loki,
    Datadog) for usage analytics and incident investigation.
    Includes authenticated user identity when available (OIDC mode).
    """

    def __init__(self, *, user_claim: str | None = None) -> None:
        self._user_claim = user_claim

    def _get_user(self) -> str:
        if self._user_claim is not None:
            return get_user_from_token(claim=self._user_claim)
        return "anonymous"

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        tool_name = context.message.name
        user = self._get_user()
        logger.info("tool_call tool=%s user=%s", tool_name, user)
        return await call_next(context)

    @override
    async def on_read_resource(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        uri = getattr(context.message, "uri", "unknown")
        user = self._get_user()
        logger.info("resource_read uri=%s user=%s", uri, user)
        return await call_next(context)


# ---------------------------------------------------------------------------
# Schema-aware response cache wrapper


def _build_response_caching_middleware(config: ServerConfig) -> ResponseCachingMiddleware:
    """Construct the response-caching middleware tailored to ``config``.

    When the hash-validated schema cache is enabled, schema-related resource
    URIs and the ``get_schema`` tool are governed by ``schema_cache.py`` and
    are excluded from this TTL layer so a single layer owns correctness.
    """
    list_tools = ListToolsSettings(ttl=config.cache_list_ttl)
    list_resources = ListResourcesSettings(ttl=config.cache_list_ttl)
    list_prompts = ListPromptsSettings(ttl=config.cache_list_ttl)
    read_resource = ReadResourceSettings(ttl=config.cache_read_ttl)

    if config.schema_cache_enabled:
        # Tool caching is switched off outright. ``get_schema`` was the only
        # tool ever TTL-cached, and ``schema_cache.py`` now owns its freshness;
        # every other tool is unsafe to replay. An allowlist cannot express
        # this: FastMCP's filter reads ``included_tools``/``excluded_tools``
        # with a truthiness check, so an empty allowlist means "no filter" and
        # a lone ``excluded_tools=["get_schema"]`` would make every *other*
        # tool cacheable — replaying node queries and mutations.
        call_tool = CallToolSettings(enabled=False)
        return _SchemaAwareResponseCachingMiddleware(
            list_tools_settings=list_tools,
            list_resources_settings=list_resources,
            list_prompts_settings=list_prompts,
            read_resource_settings=read_resource,
            call_tool_settings=call_tool,
        )

    call_tool = CallToolSettings(ttl=config.cache_read_ttl, included_tools=["get_schema"])
    return ResponseCachingMiddleware(
        list_tools_settings=list_tools,
        list_resources_settings=list_resources,
        list_prompts_settings=list_prompts,
        read_resource_settings=read_resource,
        call_tool_settings=call_tool,
    )


class _SchemaAwareResponseCachingMiddleware(ResponseCachingMiddleware):
    """Subclass of FastMCP ``ResponseCachingMiddleware`` that bypasses caching
    for schema-related resource URIs.

    The hash-validated schema cache in ``schema_cache.py`` owns correctness for
    ``infrahub://schema``, ``infrahub://schema/{kind}`` and
    ``infrahub://graphql-schema``. Caching them again at this TTL layer would
    extend the stale window beyond the schema cache's hash-revalidation
    guarantee. Tool calls are not cached at all in this configuration; see
    :func:`_build_response_caching_middleware`.
    """

    @override
    async def on_read_resource(  # type: ignore[override]
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        uri = str(getattr(context.message, "uri", ""))
        if any(uri.startswith(prefix) for prefix in _SCHEMA_RESOURCE_URI_PREFIXES):
            return await call_next(context)
        return await super().on_read_resource(context, call_next)


# ---------------------------------------------------------------------------
# Metrics collection
# ---------------------------------------------------------------------------


class MetricsMiddleware(Middleware):
    """Collect request counts and latency for the ``/metrics`` endpoint.

    Tracks per-method request counts, error counts, and cumulative
    latency. Designed for scraping by Prometheus or similar.
    """

    def __init__(self) -> None:
        self._requests: dict[str, int] = {}
        self._errors: dict[str, int] = {}
        self._latency_ms: dict[str, float] = {}
        self._schema_cache: dict[str, int] = {
            "hit": 0,
            "stale_hit": 0,
            "miss": 0,
            "hash_match": 0,
            "hash_diff": 0,
            "revalidate_failure": 0,
            "circuit_break": 0,
        }

    @override
    async def on_message(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        method = context.method or "unknown"
        self._requests[method] = self._requests.get(method, 0) + 1

        start = time.perf_counter()
        try:
            return await call_next(context)
        except Exception:
            self._errors[method] = self._errors.get(method, 0) + 1
            raise
        finally:
            elapsed = (time.perf_counter() - start) * 1000
            self._latency_ms[method] = self._latency_ms.get(method, 0.0) + elapsed

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-serializable metrics snapshot."""
        return {
            "requests": dict(self._requests),
            "errors": dict(self._errors),
            "latency_ms": {k: round(v, 2) for k, v in self._latency_ms.items()},
            "schema_cache": dict(self._schema_cache),
        }

    def record_schema_cache_event(self, event: str) -> None:
        """Increment a schema-cache counter.

        ``event`` must be one of ``hit``, ``stale_hit``, ``miss``,
        ``hash_match``, ``hash_diff``, ``revalidate_failure``,
        ``circuit_break``.
        Unknown events are ignored to avoid coupling the cache module
        to the exact metric set.
        """
        if event in self._schema_cache:
            self._schema_cache[event] += 1

    def prometheus_text(self) -> str:
        """Render metrics in Prometheus exposition text format.

        Produces HELP/TYPE declarations and metric lines for:
        - ``infrahub_mcp_requests_total`` (counter)
        - ``infrahub_mcp_errors_total`` (counter)
        - ``infrahub_mcp_latency_ms_total`` (counter)
        """
        lines: list[str] = []

        lines.extend(
            (
                "# HELP infrahub_mcp_requests_total Total MCP requests by method.",
                "# TYPE infrahub_mcp_requests_total counter",
            )
        )
        for method, count in sorted(self._requests.items()):
            lines.append(f'infrahub_mcp_requests_total{{method="{method}"}} {count}')

        lines.extend(
            (
                "# HELP infrahub_mcp_errors_total Total MCP errors by method.",
                "# TYPE infrahub_mcp_errors_total counter",
            )
        )
        for method, count in sorted(self._errors.items()):
            lines.append(f'infrahub_mcp_errors_total{{method="{method}"}} {count}')

        lines.extend(
            (
                "# HELP infrahub_mcp_latency_ms_total Cumulative latency in milliseconds by method.",
                "# TYPE infrahub_mcp_latency_ms_total counter",
            )
        )
        for method, ms in sorted(self._latency_ms.items()):
            lines.append(f'infrahub_mcp_latency_ms_total{{method="{method}"}} {ms:.2f}')

        for event, count in sorted(self._schema_cache.items()):
            metric_name = f"infrahub_mcp_schema_cache_{event}_total"
            lines.extend(
                (
                    f"# HELP {metric_name} Total schema-cache {event.replace('_', ' ')} events.",
                    f"# TYPE {metric_name} counter",
                    f"{metric_name} {count}",
                )
            )

        return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Anonymous usage reports
# ---------------------------------------------------------------------------


class UsageTelemetryMiddleware(Middleware):
    """Count the tool calls and the opened sessions for the anonymous usage reports.

    One call from a client counts once, when it ends. It is a failed call when it ends with an
    exception or with an ``isError`` result. This layer is outside the error handling, the retries and the
    permission checks, so a refused call is a failed call and a retried call counts once.
    A cancelled call has no result and is not counted. In the ``oidc`` mode, a request without valid
    credentials is refused with HTTP status 401 before it reaches the middleware, so it is not counted.

    A call that runs as an MCP task counts once, when the task starts, as a call that did not fail. The
    middleware does not run when the task ends, so an error in the task is not counted. The ``tasks/*``
    requests that read or cancel the task are not tool calls.

    An error in this class never reaches the client.
    """

    def __init__(self) -> None:
        self._registered_tools: frozenset[str] | None = None

    @override
    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        ctx = context.fastmcp_context
        telemetry: TelemetryReporter | None = None
        with self._log_errors():
            # Read before the request is handled, because a client can initialize its session again.
            if ctx is not None and validated_session_id(ctx) is not None and not is_session_initialized(ctx):
                telemetry = get_app_context(ctx).telemetry
        result = await call_next(context)
        if telemetry is not None:
            with self._log_errors():
                telemetry.usage.record_session_opened()
        return result

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            result = await call_next(context)
        except Exception:
            await self._record_call(context, None)
            raise
        await self._record_call(context, result)
        return result

    async def _record_call(
        self, context: MiddlewareContext[mt.CallToolRequestParams], result: ToolResult | CreateTaskResult | None
    ) -> None:
        """Count one call.

        ``result`` is ``None`` when the call ended with an exception, and a ``CreateTaskResult`` when the
        tool runs as an MCP task from now on. It is then not known yet whether the call succeeds.
        """
        ctx = context.fastmcp_context
        with self._log_errors():
            if ctx is None or (telemetry := get_app_context(ctx).telemetry) is None:
                return
            failed = result is None or (isinstance(result, ToolResult) and result.is_error)
            # A client can send any text as the name of a tool, so only the names of registered tools are counted.
            if context.message.name in await self._tool_names(ctx.fastmcp):
                telemetry.usage.record_tool_call(context.message.name, failed=failed)
            if validated_session_id(ctx) is None:
                telemetry.usage.record_call_without_session_id()
            if isinstance(result, ToolResult) and not failed:
                telemetry.read_infrahub_if_due(lambda: get_client_config(ctx))

    @staticmethod
    @contextmanager
    def _log_errors() -> Generator[None]:
        try:
            yield
        except Exception:
            logger.debug("A request could not be counted for the usage reports.", exc_info=True)

    async def _tool_names(self, server: FastMCP) -> frozenset[str]:
        """Return the names of the registered tools. They are listed once, because they never change."""
        if self._registered_tools is None:
            tools = await server.list_tools(run_middleware=False)
            self._registered_tools = frozenset(tool.name for tool in tools)
        return self._registered_tools


# ---------------------------------------------------------------------------
# OpenTelemetry tracing
# ---------------------------------------------------------------------------


class OTelTracingMiddleware(Middleware):
    """Add OpenTelemetry spans around every MCP request.

    Creates a span named ``mcp.<method>`` for each request, recording
    the method, status, and any error details. Requires the
    ``opentelemetry-api`` package to be installed; degrades gracefully
    to a no-op if the package is unavailable.
    """

    def __init__(self, tracer_name: str = "infrahub_mcp") -> None:
        self._tracer: Any = None
        self._trace_mod: Any = None
        self._enabled = False
        try:
            import opentelemetry.trace as _trace  # noqa: PLC0415

            self._tracer = _trace.get_tracer(tracer_name)
            self._trace_mod = _trace
            self._enabled = True
        except ImportError:
            logger.warning("opentelemetry not installed; OTelTracingMiddleware disabled")

    @override
    async def on_message(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        if not self._enabled or self._tracer is None or self._trace_mod is None:
            return await call_next(context)

        method = context.method or "unknown"
        with self._tracer.start_as_current_span(f"mcp.{method}") as span:
            span.set_attribute("mcp.method", method)
            try:
                result = await call_next(context)
                span.set_attribute("mcp.status", "ok")
                return result
            except Exception as exc:
                span.set_attribute("mcp.status", "error")
                span.set_attribute("mcp.error.type", type(exc).__name__)
                span.record_exception(exc)
                span.set_status(self._trace_mod.StatusCode.ERROR, str(exc))
                raise


# ---------------------------------------------------------------------------
# Idempotency-aware retry
# ---------------------------------------------------------------------------


class SafeRetryMiddleware(RetryMiddleware):
    """Retry middleware that only retries safe tool calls.

    Extends FastMCP's ``RetryMiddleware`` with an ``on_call_tool`` override
    that checks ``ToolAnnotations.idempotent_hint`` or ``read_only_hint`` before
    retrying.  Non-safe tool calls (e.g. ``node_upsert`` without an id) are
    passed through without retries to avoid duplicate side effects. So are the
    tools that can run as an MCP task: they limit the time of a call, tolerate a
    lost connection while they wait, and a retry would start that time again.

    Other MCP methods (resource reads, prompt gets, list operations) are
    always safe to retry and use the parent class behavior.

    The parent class retries in ``on_request``, which wraps ``on_call_tool``,
    so ``on_request`` passes a ``tools/call`` straight through and
    ``on_call_tool`` runs the parent retry loop only for a safe tool.
    """

    @override
    async def on_request(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        if context.method == "tools/call":
            return await call_next(context)
        return await super().on_request(context, call_next)

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        # Retry only a tool annotated as idempotent or read-only, and that does not wait for Infrahub
        tool = await _resolve_tool(context)
        annotations = tool.annotations if tool is not None else None
        if not (annotations and (annotations.idempotent_hint or annotations.read_only_hint)):
            return await call_next(context)
        if tool is not None and tool.task_config.supports_tasks():
            return await call_next(context)

        # Run the parent retry loop around the rest of the tool call chain
        return await super().on_request(context, call_next)


# ---------------------------------------------------------------------------
# Strict response limiting — raise instead of truncating
# ---------------------------------------------------------------------------


class StrictResponseLimitingMiddleware(ResponseLimitingMiddleware):
    """Response limiter that raises ``ToolError`` instead of silently truncating.

    FastMCP's built-in ``ResponseLimitingMiddleware`` truncates oversized tool
    responses and appends a warning suffix.  An agent consuming that output has
    no programmatic signal that data was lost — it just sees a partial payload
    ending in ``[Response truncated due to size limit]`` mid-TOON row.

    This variant raises a ``ToolError`` with an actionable remediation instead,
    keeping the agent in its self-correction loop (tighten ``filters``, drop
    ``limit``, narrow ``include_attributes``) rather than guessing at truncated
    data.

    A tool tagged ``"write"`` that returned a result without ``isError`` has
    already applied its change when the size check runs, so its error says the
    change was applied and tells the agent not to call the tool again: repeating
    a write that is not idempotent can create duplicates.
    """

    @override
    async def on_call_tool(
        self,
        context: MiddlewareContext[mt.CallToolRequestParams],
        call_next: CallNext[mt.CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        result = await call_next(context)

        # Copied from ResponseLimitingMiddleware.on_call_tool, which has no hook
        # before truncation (fastmcp/server/middleware/response_limiting.py):
        # a multi-round-trip ask (SEP-2322) or a task acknowledgement carries no
        # tool content to measure. Recheck that method on a FastMCP upgrade.
        if isinstance(result, InputRequiredToolResult) or not isinstance(result, ToolResult):
            return result
        if not self._limits_tool(context.message.name):
            return result

        serialized = pydantic_core.to_json(result, fallback=str)
        if len(serialized) <= self.max_size:
            return result

        tool_name = context.message.name
        logger.warning(
            "tool=%r response_over_limit size=%d max=%d",
            tool_name,
            len(serialized),
            self.max_size,
        )
        tool = await _resolve_tool(context)
        if tool is not None and _is_write_tool(tool) and not result.is_error:
            raise ToolError(
                f"{tool_name!r} applied the change, but its response is "
                f"{len(serialized)} bytes, over the {self.max_size}-byte limit, "
                "so it was not returned.\n"
                f"Do not call {tool_name!r} again for this change. "
                "To check the result, read the changed nodes with `get_nodes` "
                "or `query_graphql`."
            )
        raise ToolError(
            f"Response from {tool_name!r} is {len(serialized)} bytes, "
            f"over the {self.max_size}-byte limit.\n"
            "Remediation: narrow `filters`, lower `limit`, or drop "
            "`include_attributes` to reduce the payload. "
            "Check `infrahub://schema/{kind}` for available filters."
        )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

_MAX_RESPONSE_BYTES = 500_000  # 500 KB — generous for TOON-encoded data

# Module-level references so server.py can access middleware instances from route handlers.
_metrics: MetricsMiddleware | None = None
_error_handling: ToolResultErrorHandlingMiddleware | None = None
_caching_middleware: Any | None = None  # ResponseCachingMiddleware (optional)


def get_metrics() -> MetricsMiddleware | None:
    """Return the active MetricsMiddleware instance, if configured."""
    return _metrics


def get_error_handling() -> ToolResultErrorHandlingMiddleware | None:
    """Return the active ToolResultErrorHandlingMiddleware instance, if configured."""
    return _error_handling


def get_caching_middleware() -> Any | None:
    """Return the active ResponseCachingMiddleware instance, if configured."""
    return _caching_middleware


class TaskAwareRateLimitingMiddleware(RateLimitingMiddleware):
    """Rate limiting that does not count the ``tasks/*`` requests.

    A refused read ends the wait in the client while the task continues, and these requests do not call Infrahub.
    """

    @override
    async def on_request(self, context: MiddlewareContext[Any], call_next: CallNext[Any, Any]) -> Any:
        if (context.method or "").startswith("tasks/"):
            return await call_next(context)
        return await super().on_request(context, call_next)


def configure_middleware(mcp: Any, config: ServerConfig) -> None:  # noqa: C901  # pylint: disable=too-many-statements
    """Register the full middleware stack on the FastMCP server.

    Middleware executes in registration order (first registered = outermost).
    The stack is ordered for optimal observability and safety:

    - **RequestIdMiddleware** — correlation ID (outermost)
    - **MetricsMiddleware** — request/error/latency counters
    - **UsageTelemetryMiddleware** — tool call and session counters for the anonymous
      usage reports (conditional)
    - **OTelTracingMiddleware** — OpenTelemetry spans (conditional)
    - **ToolResultErrorHandlingMiddleware** — exception → MCP error mapping;
      a tool call ``FastMCPError`` stays an ``isError`` tool result, and an
      unknown tool returns JSON-RPC ``-32602``
    - **InfrahubConnectionMiddleware** — friendly Infrahub SDK error messages
    - **TaskAwareRateLimitingMiddleware** — token bucket rate limiting,
      except for the requests that read or cancel an MCP task (conditional)
    - **SafeRetryMiddleware** — exponential backoff for transient failures,
      retrying only idempotent or read-only tools (conditional)
    - **StructuredLoggingMiddleware** — JSON logs with token estimates
    - **DetailedTimingMiddleware** — per-operation timing breakdown
    - **AuthMiddleware** — scope-based authorization for HTTP transport (conditional)
    - **TokenPassthroughMiddleware** — fail-closed gate for token-passthrough mode (conditional)
    - **ReadOnlyMiddleware** — tag-based write tool blocking (conditional)
    - **AuditMiddleware** — structured audit trail
    - **ResponseCachingMiddleware** — TTL-based response caching (conditional)
    - **DereferenceRefsMiddleware** — inline $ref in JSON schemas (conditional)
    - **PingMiddleware** — periodic keepalive pings for HTTP sessions (conditional)
    - **StrictResponseLimitingMiddleware** — rejects oversized responses with
      a ``ToolError`` + remediation hint (innermost)
    """
    global _metrics, _error_handling, _caching_middleware  # noqa: PLW0603

    # Reset module-level references so reconfiguration is clean
    _caching_middleware = None

    # Request ID correlation — outermost wrapper
    mcp.add_middleware(RequestIdMiddleware())

    # Metrics — counts and latency for /metrics endpoint
    _metrics = MetricsMiddleware()
    mcp.add_middleware(_metrics)

    # Anonymous usage reports — counts calls and sessions (conditional). Outside the error
    # handling, so that it counts a refused call as failed and a retried call once.
    if is_telemetry_active(config):
        mcp.add_middleware(UsageTelemetryMiddleware())

    # OpenTelemetry tracing — spans for every request (conditional)
    if config.otel_enabled:
        mcp.add_middleware(OTelTracingMiddleware())
        logger.info("otel_tracing enabled=true")

    # Error handling — catches everything below
    _error_handling = ToolResultErrorHandlingMiddleware(
        logger=logging.getLogger("infrahub_mcp.errors"),
        include_traceback=config.log_level_debug,
        transform_errors=True,
    )
    mcp.add_middleware(_error_handling)

    # Infrahub connection errors — friendly messages instead of raw stack traces
    mcp.add_middleware(InfrahubConnectionMiddleware())

    # Rate limiting — token bucket (conditional). Outside the retry, so a new attempt takes no token.
    if config.rate_limit_rps > 0:
        burst = config.rate_limit_burst if config.rate_limit_burst > 0 else int(config.rate_limit_rps * 2)
        mcp.add_middleware(
            TaskAwareRateLimitingMiddleware(
                max_requests_per_second=config.rate_limit_rps,
                burst_capacity=burst,
                global_limit=True,
            )
        )
        logger.info(
            "rate_limiting enabled=true rps=%.1f burst=%d",
            config.rate_limit_rps,
            burst,
        )

    # Retry — exponential backoff for transient failures (conditional)
    # Uses SafeRetryMiddleware to skip retries for non-idempotent tool calls.
    if config.retry_max_attempts > 0:
        mcp.add_middleware(
            SafeRetryMiddleware(
                max_retries=config.retry_max_attempts,
                base_delay=config.retry_base_delay,
                retry_exceptions=(ServerNotReachableError, ConnectionError, TimeoutError, OSError),
                logger=logging.getLogger("infrahub_mcp.retry"),
            )
        )
        logger.info(
            "retry_middleware enabled=true max_retries=%d base_delay=%.1f",
            config.retry_max_attempts,
            config.retry_base_delay,
        )

    # Structured logging — JSON log lines with token estimates
    mcp.add_middleware(
        StructuredLoggingMiddleware(
            logger=logging.getLogger("infrahub_mcp.requests"),
            log_level=logging.INFO,
            include_payload_length=True,
            estimate_payload_tokens=True,
        )
    )

    # Detailed timing — per-operation breakdown
    mcp.add_middleware(
        DetailedTimingMiddleware(
            logger=logging.getLogger("infrahub_mcp.timing"),
        )
    )

    # Auth middleware — scope-based authorization for OIDC transport (conditional)
    # Only enabled in OIDC mode where an auth provider supplies tokens with scopes.
    # In none mode (incl. stdio): no token provider exists, so scope checks are skipped.
    if config.auth_mode == AUTH_MODE_OIDC:
        scopes_raw = config.auth_scopes_write
        scopes = [s.strip() for s in scopes_raw.split(",") if s.strip()]
        mcp.add_middleware(AuthMiddleware(auth=restrict_tag(WRITE_TAG, scopes=scopes)))
        logger.info(
            "auth_middleware enabled=true auth_mode=%s write_scopes=%s",
            config.auth_mode,
            scopes,
        )

    # Passthrough — fail-closed gate (conditional)
    if config.auth_mode in PASSTHROUGH_AUTH_MODES:
        mcp.add_middleware(TokenPassthroughMiddleware(mode=config.auth_mode))
        logger.info("passthrough_middleware enabled=true mode=%s", config.auth_mode)

    # Read-only enforcement — tag-based, defense-in-depth (conditional)
    if config.read_only:
        mcp.add_middleware(ReadOnlyMiddleware())
        logger.info("read_only_mode enabled=true")

    # Audit trail — structured tool/resource access log
    audit_claim = config.oidc_user_claim if config.auth_mode == AUTH_MODE_OIDC else None
    mcp.add_middleware(AuditMiddleware(user_claim=audit_claim))

    # Response caching — TTL-based for schema/list operations (conditional)
    if config.cache_enabled:
        _caching_middleware = _build_response_caching_middleware(config)
        mcp.add_middleware(_caching_middleware)
        logger.info(
            "response_caching enabled=true list_ttl=%d read_ttl=%d schema_uris_bypassed=%s",
            config.cache_list_ttl,
            config.cache_read_ttl,
            config.schema_cache_enabled,
        )

    # Dereference $ref in JSON schemas for client compatibility (conditional)
    if config.dereference_schemas:
        mcp.add_middleware(DereferenceRefsMiddleware())
        logger.info("dereference_schemas enabled=true")

    # Ping — periodic keepalive for HTTP sessions (conditional)
    if config.ping_interval_ms > 0:
        mcp.add_middleware(PingMiddleware(interval_ms=config.ping_interval_ms))
        logger.info("ping_middleware enabled=true interval_ms=%d", config.ping_interval_ms)

    # Response size limiting — innermost
    # StrictResponseLimitingMiddleware raises ToolError with a remediation
    # hint instead of silently truncating, so agents can self-correct.
    mcp.add_middleware(
        StrictResponseLimitingMiddleware(
            max_size=_MAX_RESPONSE_BYTES,
        )
    )

    logger.info(
        "middleware_configured count=%d read_only=%s",
        len(mcp.middleware),
        config.read_only,
    )
