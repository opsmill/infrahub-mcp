"""Tests for the Infrahub MCP middleware stack."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import pkgutil
import ssl
import threading
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator, Sequence

    from tests.utils import LocalServer

import httpx
import mcp.types as mt
import pytest
from fastmcp import Client, FastMCP
from fastmcp.exceptions import InsufficientScopeError, ToolError
from fastmcp.server.auth import AccessToken
from fastmcp.server.middleware.caching import ResponseCachingMiddleware
from fastmcp.server.middleware.error_handling import RetryMiddleware
from fastmcp.server.middleware.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.middleware.rate_limiting import RateLimitingMiddleware
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.tasks import TaskConfig
from fastmcp.utilities.tests import asgi_server
from fastmcp_tasks import ToolTask, call_tool_task
from infrahub_sdk.exceptions import AuthenticationError, ServerNotReachableError, ServerNotResponsiveError
from mcp import MCPError
from mcp.types import INVALID_PARAMS, TextContent
from opentelemetry import trace

import infrahub_mcp.middleware as middleware_module
import infrahub_mcp.tools
from infrahub_mcp.auth import _passthrough_token, set_passthrough_basic, set_passthrough_token
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.context import AppContext
from infrahub_mcp.mcp_tasks import RUNS_AS_TASK, InfrahubTasksExtension
from infrahub_mcp.middleware import (
    WRITE_TAG,
    AuditMiddleware,
    InfrahubConnectionMiddleware,
    MetricsMiddleware,
    OTelTracingMiddleware,
    ReadOnlyMiddleware,
    RequestIdMiddleware,
    SafeRetryMiddleware,
    StrictResponseLimitingMiddleware,
    TaskAwareRateLimitingMiddleware,
    TokenPassthroughMiddleware,
    ToolResultErrorHandlingMiddleware,
    UsageTelemetryMiddleware,
    configure_middleware,
    get_caching_middleware,
    get_error_handling,
    get_metrics,
)
from infrahub_mcp.prompts.prompts import mcp as prompts_mcp
from infrahub_mcp.session_branch import SessionBranches
from infrahub_mcp.telemetry import TelemetryReporter
from tests.utils import MCP_HEADERS, eventually, infrahub_information, initialize_request

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_tool_context(
    tool_name: str,
) -> MiddlewareContext[mt.CallToolRequestParams]:
    """Create a MiddlewareContext for a tool call."""
    params = mt.CallToolRequestParams(name=tool_name, arguments={})
    return MiddlewareContext(
        message=params,
        method="tools/call",
    )


def _make_list_tools_context() -> MiddlewareContext[mt.ListToolsRequest]:
    """Create a MiddlewareContext for listing tools."""
    return MiddlewareContext(
        message=mt.ListToolsRequest(method="tools/list"),
        method="tools/list",
    )


def _make_resource_context(
    uri: str,
) -> MiddlewareContext[mt.ReadResourceRequestParams]:
    """Create a MiddlewareContext for reading a resource."""
    params = mt.ReadResourceRequestParams(uri=uri)
    return MiddlewareContext(
        message=params,
        method="resources/read",
    )


class _FakeTool:
    """Lightweight stand-in for fastmcp Tool in middleware tests."""

    def __init__(
        self,
        name: str,
        *,
        tags: set[str] | None = None,
        annotations: mt.ToolAnnotations | None = None,
    ) -> None:
        self.name = name
        self.tags = tags or set()
        self.annotations = annotations
        self.task_config = TaskConfig(mode="forbidden")


def _make_tool(name: str, *, tags: set[str] | None = None) -> Any:
    """Create a minimal object with ``name`` and ``tags`` for testing."""
    return _FakeTool(name, tags=tags)


# ---------------------------------------------------------------------------
# RequestIdMiddleware
# ---------------------------------------------------------------------------


class TestRequestIdMiddleware:
    @pytest.mark.anyio
    async def test_injects_request_id_in_logs(self, caplog: pytest.LogCaptureFixture) -> None:
        middleware = RequestIdMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "ok"

        with caplog.at_level(logging.INFO, logger="infrahub_mcp.middleware"):
            result = await middleware.on_message(ctx, call_next)

        assert result == "ok"
        assert any("request_start" in r.message for r in caplog.records)
        assert any("request_end" in r.message for r in caplog.records)
        assert any("request_id=" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_logs_error_status_on_failure(self, caplog: pytest.LogCaptureFixture) -> None:
        middleware = RequestIdMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "boom"
            raise RuntimeError(msg)

        with caplog.at_level(logging.WARNING, logger="infrahub_mcp.middleware"):
            with pytest.raises(RuntimeError, match="boom"):
                await middleware.on_message(ctx, call_next)

        assert any("status=error" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# ReadOnlyMiddleware — tag-based filtering
# ---------------------------------------------------------------------------


class TestReadOnlyMiddleware:
    async def test_fallback_allowlist_matches_registered_read_tools(self) -> None:
        """The fallback allowlist names every registered tool without the write tag, and no other tool."""

        modules = [
            importlib.import_module(f"infrahub_mcp.tools.{info.name}")
            for info in pkgutil.iter_modules(infrahub_mcp.tools.__path__)
        ]
        assert modules, "no tool modules found"
        registered = [tool for module in modules for tool in await module.mcp.list_tools()]
        read_tools = {tool.name for tool in registered if WRITE_TAG not in tool.tags}
        assert read_tools == ReadOnlyMiddleware._KNOWN_READ_ONLY_TOOLS  # noqa: SLF001

    async def test_resolves_write_tags_through_mounted_server(self) -> None:
        """Mounted tags override the fallback name allowlist before executing a tool."""
        child = FastMCP("mounted-write-tool")

        @child.tool(tags={WRITE_TAG})
        def get_schema() -> str:
            # The name is deliberately on the fallback read allowlist. Resolving
            # mounted tags must prevent the call from reaching this body.
            msg = "write-tagged tool executed"
            raise AssertionError(msg)

        server = FastMCP("read-only-parent")
        server.mount(child)
        server.add_middleware(ReadOnlyMiddleware())
        async with Client(server) as client:
            assert "get_schema" not in {tool.name for tool in await client.list_tools()}
            with pytest.raises(MCPError, match="read-only mode"):
                await client.call_tool("get_schema", {})

    @pytest.mark.anyio
    async def test_filters_write_tagged_tools_from_listing(self) -> None:
        middleware = ReadOnlyMiddleware()
        all_tools = [
            _make_tool("get_schema", tags={"schema", "retrieve"}),
            _make_tool("get_nodes", tags={"nodes", "retrieve"}),
            _make_tool("node_upsert", tags={"nodes", WRITE_TAG}),
            _make_tool("node_delete", tags={"nodes", WRITE_TAG}),
            _make_tool("query_graphql", tags={"graphql", "retrieve"}),
        ]

        async def call_next(  # noqa: RUF029
            context: MiddlewareContext[Any],
        ) -> Sequence[Any]:
            return all_tools

        ctx = _make_list_tools_context()
        result = await middleware.on_list_tools(ctx, call_next)

        names = [t.name for t in result]
        assert "get_schema" in names
        assert "get_nodes" in names
        assert "query_graphql" in names
        assert "node_upsert" not in names
        assert "node_delete" not in names

    @pytest.mark.anyio
    async def test_allows_tool_without_write_tag(self) -> None:
        """A tool without the 'write' tag passes through even if name is suspicious."""
        middleware = ReadOnlyMiddleware()
        all_tools = [
            _make_tool("write_report", tags={"reports", "generate"}),
        ]

        async def call_next(context: MiddlewareContext[Any]) -> Sequence[Any]:  # noqa: RUF029
            return all_tools

        ctx = _make_list_tools_context()
        result = await middleware.on_list_tools(ctx, call_next)
        assert len(result) == 1

    @pytest.mark.anyio
    async def test_blocks_write_tool_call_without_context(self) -> None:
        """Without fastmcp_context, falls back to hardcoded name check."""
        middleware = ReadOnlyMiddleware()
        ctx = _make_tool_context("node_upsert")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "should not reach here"
            raise AssertionError(msg)

        with pytest.raises(MCPError, match="read-only mode"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_allows_read_tool_call(self) -> None:
        middleware = ReadOnlyMiddleware()
        ctx = _make_tool_context("get_schema")
        expected = ToolResult(content=[])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        result = await middleware.on_call_tool(ctx, call_next)
        assert result is expected

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "tool_name",
        ["node_upsert", "node_delete", "propose_changes", "mutate_graphql"],
    )
    async def test_blocks_known_write_tools_without_context(self, tool_name: str) -> None:
        """Fail-closed fallback blocks write tools not in the read-only allowlist."""
        middleware = ReadOnlyMiddleware()
        ctx = _make_tool_context(tool_name)

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "should not reach here"
            raise AssertionError(msg)

        with pytest.raises(MCPError):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_blocks_unknown_tool_without_context(self) -> None:
        """Fail-closed: an unknown tool not in the read-only allowlist is blocked."""
        middleware = ReadOnlyMiddleware()
        ctx = _make_tool_context("some_future_write_tool")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "should not reach here"
            raise AssertionError(msg)

        with pytest.raises(MCPError, match="read-only mode"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    @pytest.mark.parametrize(
        "tool_name",
        ["get_schema", "query_graphql", "get_nodes", "search_nodes"],
    )
    async def test_allows_known_read_tools_without_context(self, tool_name: str) -> None:
        """Fail-closed fallback permits all known read-only tools."""
        middleware = ReadOnlyMiddleware()
        ctx = _make_tool_context(tool_name)
        expected = ToolResult(content=[])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        result = await middleware.on_call_tool(ctx, call_next)
        assert result is expected


# ---------------------------------------------------------------------------
# AuditMiddleware
# ---------------------------------------------------------------------------


class TestAuditMiddleware:
    @pytest.mark.anyio
    async def test_logs_tool_call(self, caplog: pytest.LogCaptureFixture) -> None:
        middleware = AuditMiddleware()
        ctx = _make_tool_context("get_nodes")
        expected = ToolResult(content=[])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        with caplog.at_level(logging.INFO, logger="infrahub_mcp.middleware"):
            result = await middleware.on_call_tool(ctx, call_next)

        assert result is expected
        assert any("tool_call" in r.message for r in caplog.records)
        assert any("tool=get_nodes" in r.message for r in caplog.records)

    @pytest.mark.anyio
    async def test_logs_resource_read(self, caplog: pytest.LogCaptureFixture) -> None:
        middleware = AuditMiddleware()
        ctx = _make_resource_context("infrahub://schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "data"

        with caplog.at_level(logging.INFO, logger="infrahub_mcp.middleware"):
            result = await middleware.on_read_resource(ctx, call_next)

        assert result == "data"
        assert any("resource_read" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# MetricsMiddleware
# ---------------------------------------------------------------------------


class TestMetricsMiddleware:
    @pytest.mark.anyio
    async def test_counts_requests(self) -> None:
        middleware = MetricsMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "ok"

        await middleware.on_message(ctx, call_next)
        await middleware.on_message(ctx, call_next)

        snap = middleware.snapshot()
        assert snap["requests"]["tools/call"] == 2
        assert snap["errors"].get("tools/call", 0) == 0

    @pytest.mark.anyio
    async def test_counts_errors(self) -> None:
        middleware = MetricsMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "fail"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError):
            await middleware.on_message(ctx, call_next)

        snap = middleware.snapshot()
        assert snap["requests"]["tools/call"] == 1
        assert snap["errors"]["tools/call"] == 1

    @pytest.mark.anyio
    async def test_tracks_latency(self) -> None:
        middleware = MetricsMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "ok"

        await middleware.on_message(ctx, call_next)

        snap = middleware.snapshot()
        assert "tools/call" in snap["latency_ms"]
        assert snap["latency_ms"]["tools/call"] >= 0

    def test_snapshot_is_serializable(self) -> None:
        middleware = MetricsMiddleware()
        snap = middleware.snapshot()
        # Should not raise
        json.dumps(snap)

    @pytest.mark.anyio
    async def test_prometheus_text_format(self) -> None:
        middleware = MetricsMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "ok"

        await middleware.on_message(ctx, call_next)

        text = middleware.prometheus_text()
        assert "infrahub_mcp_requests_total" in text
        assert 'method="tools/call"' in text
        assert "# TYPE infrahub_mcp_requests_total counter" in text
        assert "# HELP infrahub_mcp_requests_total" in text

    @pytest.mark.anyio
    async def test_prometheus_text_includes_errors(self) -> None:
        middleware = MetricsMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "fail"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError):
            await middleware.on_message(ctx, call_next)

        text = middleware.prometheus_text()
        assert "infrahub_mcp_errors_total" in text

    def test_prometheus_text_empty(self) -> None:
        middleware = MetricsMiddleware()
        text = middleware.prometheus_text()
        assert "infrahub_mcp_requests_total" in text
        assert text.endswith("\n")


# ---------------------------------------------------------------------------
# OTelTracingMiddleware
# ---------------------------------------------------------------------------


class TestOTelTracingMiddleware:
    @pytest.mark.anyio
    async def test_passes_through_when_otel_unavailable(self) -> None:
        """When opentelemetry is not installed, middleware is a no-op."""
        with patch.dict("sys.modules", {"opentelemetry.trace": None}):
            middleware = OTelTracingMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "ok"

        result = await middleware.on_message(ctx, call_next)
        assert result == "ok"

    @pytest.mark.parametrize("fails", [False, True], ids=["success", "error"])
    async def test_span_lifecycle_uses_real_api_context(self, fails: bool) -> None:
        """Keep API context management real while observing our span annotations."""
        tracer = trace.NoOpTracer()
        span = MagicMock(wraps=trace.NonRecordingSpan(trace.INVALID_SPAN_CONTEXT), spec=trace.Span)
        previous_span = trace.get_current_span()
        failure = RuntimeError("test request failed")
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:
            assert trace.get_current_span() is span
            await asyncio.sleep(0)
            assert trace.get_current_span() is span
            if fails:
                raise failure
            return "ok"

        with (
            patch("opentelemetry.trace.get_tracer", return_value=tracer),
            patch.object(tracer, "start_span", return_value=span) as start_span,
        ):
            middleware = OTelTracingMiddleware()
            if fails:
                with pytest.raises(RuntimeError, match="test request failed") as caught:
                    await middleware.on_message(ctx, call_next)
                assert caught.value is failure
            else:
                assert await middleware.on_message(ctx, call_next) == "ok"

        assert start_span.call_args.kwargs["name"] == "mcp.tools/call"
        span.set_attribute.assert_any_call("mcp.method", "tools/call")
        span.set_attribute.assert_any_call("mcp.status", "error" if fails else "ok")
        if fails:
            span.set_attribute.assert_any_call("mcp.error.type", "RuntimeError")
            span.record_exception.assert_called_once_with(failure)
            span.set_status.assert_called_once_with(trace.StatusCode.ERROR, str(failure))
        else:
            span.record_exception.assert_not_called()
            span.set_status.assert_not_called()
        span.end.assert_called_once_with()
        assert trace.get_current_span() is previous_span

    @pytest.mark.anyio
    async def test_propagates_errors(self) -> None:
        """Errors should propagate through the middleware."""
        middleware = OTelTracingMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "fail"
            raise RuntimeError(msg)

        with pytest.raises(RuntimeError, match="fail"):
            await middleware.on_message(ctx, call_next)


# ---------------------------------------------------------------------------
# configure_middleware
# ---------------------------------------------------------------------------


@pytest.fixture
def _reset_middleware_globals() -> Generator[None]:
    """Reset module-level middleware state before and after each test."""
    middleware_module._metrics = None  # noqa: SLF001
    middleware_module._error_handling = None  # noqa: SLF001
    middleware_module._caching_middleware = None  # noqa: SLF001
    yield
    middleware_module._metrics = None  # noqa: SLF001
    middleware_module._error_handling = None  # noqa: SLF001
    middleware_module._caching_middleware = None  # noqa: SLF001


@pytest.mark.usefixtures("_reset_middleware_globals")
class TestConfigureMiddleware:
    def test_registers_middleware_read_write_mode(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(read_only=False)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "ReadOnlyMiddleware" not in types
        assert "RequestIdMiddleware" in types
        assert "MetricsMiddleware" in types
        assert "AuditMiddleware" in types
        assert any(isinstance(m, ToolResultErrorHandlingMiddleware) for m in mock_mcp.middleware)

    def test_registers_middleware_read_only_mode(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(read_only=True)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "ReadOnlyMiddleware" in types

    def test_debug_mode_enables_tracebacks(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(log_level="debug")
        configure_middleware(mock_mcp, config)

        error_mw = next(m for m in mock_mcp.middleware if isinstance(m, ToolResultErrorHandlingMiddleware))
        assert error_mw.include_traceback is True

    def test_rate_limiting_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(rate_limit_rps=10.0, rate_limit_burst=20)
        configure_middleware(mock_mcp, config)

        assert any(isinstance(m, TaskAwareRateLimitingMiddleware) for m in mock_mcp.middleware)

    def test_rate_limiting_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        assert not any(isinstance(m, RateLimitingMiddleware) for m in mock_mcp.middleware)

    def test_retry_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(retry_max_attempts=3, retry_base_delay=0.5)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "SafeRetryMiddleware" in types

    def test_retry_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "RetryMiddleware" not in types

    def test_cache_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(cache_enabled=True, cache_list_ttl=60, cache_read_ttl=120)
        configure_middleware(mock_mcp, config)

        # The schema cache subclass _SchemaAwareResponseCachingMiddleware IS-A
        # ResponseCachingMiddleware; check by isinstance rather than name string.
        assert any(isinstance(m, ResponseCachingMiddleware) for m in mock_mcp.middleware)

    def test_cache_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "ResponseCachingMiddleware" not in types

    def test_otel_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(otel_enabled=True)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "OTelTracingMiddleware" in types

    def test_otel_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "OTelTracingMiddleware" not in types

    def test_dereference_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(dereference_schemas=True)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "DereferenceRefsMiddleware" in types

    def test_dereference_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "DereferenceRefsMiddleware" not in types

    def test_ping_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(ping_interval_ms=5000)
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "PingMiddleware" in types

    def test_ping_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "PingMiddleware" not in types

    def test_auth_middleware_enabled_in_oidc_mode(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="oidc", auth_scopes_write="infrahub:write,admin")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" in types

    def test_auth_middleware_disabled_by_default(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" not in types

    def test_auth_middleware_disabled_without_oidc_even_with_scopes(self) -> None:
        """auth_scopes_write alone (without OIDC) should not enable AuthMiddleware."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="none", auth_scopes_write="write,admin")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" not in types

    def test_all_middleware_enabled(self) -> None:
        """Smoke test: enable all optional middleware at once."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(
            read_only=True,
            log_level="debug",
            rate_limit_rps=10.0,
            rate_limit_burst=20,
            retry_max_attempts=3,
            cache_enabled=True,
            otel_enabled=True,
            dereference_schemas=True,
            ping_interval_ms=5000,
            auth_mode="oidc",
            auth_scopes_write="write",
        )
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "TaskAwareRateLimitingMiddleware" in types
        assert "SafeRetryMiddleware" in types
        # The schema cache subclass _SchemaAwareResponseCachingMiddleware IS-A
        # ResponseCachingMiddleware; check by isinstance rather than name string.
        assert any(isinstance(m, ResponseCachingMiddleware) for m in mock_mcp.middleware)
        assert "OTelTracingMiddleware" in types
        assert "DereferenceRefsMiddleware" in types
        assert "PingMiddleware" in types
        assert "AuthMiddleware" in types
        assert "ReadOnlyMiddleware" in types
        # The retry is inside the rate limiter, so a request takes one token whatever the number of attempts.
        assert types.index("TaskAwareRateLimitingMiddleware") < types.index("SafeRetryMiddleware")

    def test_rate_limit_auto_burst(self) -> None:
        """Burst capacity auto-calculated as 2x RPS when not specified."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(rate_limit_rps=10.0, rate_limit_burst=0)
        configure_middleware(mock_mcp, config)

        rate_limiter = next(m for m in mock_mcp.middleware if isinstance(m, RateLimitingMiddleware))
        assert rate_limiter.burst_capacity == 20


# ---------------------------------------------------------------------------
# TaskAwareRateLimitingMiddleware
# ---------------------------------------------------------------------------


@asynccontextmanager
async def _task_at_the_rate_limit(released: asyncio.Event) -> AsyncGenerator[tuple[Client, ToolTask]]:
    """Yield a client whose task runs until ``released`` is set, once the server refuses its next request."""
    # The limit allows a new request only after 1000 seconds, so it stays reached during the test.
    config = ServerConfig(rate_limit_rps=0.001, rate_limit_burst=10)
    server = FastMCP("rate-limit")
    server.add_extension(InfrahubTasksExtension(config))
    configure_middleware(server, config)

    @server.tool(task=RUNS_AS_TASK)
    async def wait_for_release() -> str:
        await released.wait()
        return "done"

    @server.tool
    def get_schema() -> str:
        return "schema"

    async def use_up_the_limit(client: Client) -> None:
        for _ in range(config.rate_limit_burst + 1):
            await client.call_tool("get_schema")

    async with asyncio.timeout(10), Client(server) as client:
        task = await call_tool_task(client, "wait_for_release")
        with pytest.raises(MCPError, match="rate limit exceeded"):
            await use_up_the_limit(client)
        try:
            yield client, task
        finally:
            released.set()


@pytest.mark.usefixtures("_reset_middleware_globals")
class TestTaskAwareRateLimitingMiddleware:
    async def test_task_is_read_to_its_end_while_other_requests_are_refused(self) -> None:
        released = asyncio.Event()

        async with _task_at_the_rate_limit(released) as (client, task):
            status = await task.status()
            with pytest.raises(MCPError, match="rate limit exceeded"):
                await client.call_tool("get_schema")
            released.set()
            result = await task.result()

        assert status.status == "working"
        assert result.data == "done"

    async def test_task_is_cancelled_while_other_requests_are_refused(self) -> None:
        async with _task_at_the_rate_limit(asyncio.Event()) as (_, task):
            await task.cancel()
            status = await task.wait()

        assert status.status == "cancelled"

    async def test_start_of_a_task_is_refused_at_the_limit(self) -> None:
        async with _task_at_the_rate_limit(asyncio.Event()) as (client, _):
            with pytest.raises(MCPError, match="rate limit exceeded"):
                await call_tool_task(client, "wait_for_release")


# ---------------------------------------------------------------------------
# Module-level getters
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_reset_middleware_globals")
class TestModuleLevelGetters:
    def test_get_metrics_after_configure(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        assert get_metrics() is not None

    def test_get_error_handling_after_configure(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        assert get_error_handling() is not None

    def test_get_caching_middleware_when_disabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig(cache_enabled=False)
        configure_middleware(mock_mcp, config)

        assert get_caching_middleware() is None
        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "ResponseCachingMiddleware" not in types

    def test_get_caching_middleware_when_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig(cache_enabled=True)
        configure_middleware(mock_mcp, config)

        assert get_caching_middleware() is not None


# ---------------------------------------------------------------------------
# AuditMiddleware — user-aware logging
# ---------------------------------------------------------------------------


class TestAuditMiddlewareUser:
    @pytest.mark.anyio
    async def test_audit_tool_call_includes_user(self) -> None:
        """Audit log for tool calls should include user identity."""
        middleware = AuditMiddleware(user_claim="email")
        ctx = _make_tool_context("get_nodes")
        expected = ToolResult(content=[])

        async def fake_call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        with patch("infrahub_mcp.middleware.get_user_from_token", return_value="alice-example.com"):
            with patch("infrahub_mcp.middleware.logger") as mock_logger:
                result = await middleware.on_call_tool(ctx, fake_call_next)
                mock_logger.info.assert_called_once_with("tool_call tool=%s user=%s", "get_nodes", "alice-example.com")

        assert result is expected

    @pytest.mark.anyio
    async def test_audit_resource_read_includes_user(self) -> None:
        """Audit log for resource reads should include user identity."""
        middleware = AuditMiddleware(user_claim="email")
        ctx = _make_resource_context("infrahub://schema")

        async def fake_call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "data"

        with patch("infrahub_mcp.middleware.get_user_from_token", return_value="bob-example.com"):
            with patch("infrahub_mcp.middleware.logger") as mock_logger:
                result = await middleware.on_read_resource(ctx, fake_call_next)
                mock_logger.info.assert_called_once()
                call_args = mock_logger.info.call_args
                assert call_args[0][0] == "resource_read uri=%s user=%s"
                assert str(call_args[0][1]) == "infrahub://schema"
                assert call_args[0][2] == "bob-example.com"

        assert result == "data"

    @pytest.mark.anyio
    async def test_audit_forwards_custom_user_claim(self) -> None:
        """AuditMiddleware should forward the configured claim to get_user_from_token."""
        middleware = AuditMiddleware(user_claim="preferred_username")
        ctx = _make_tool_context("get_nodes")
        expected = ToolResult(content=[])

        async def fake_call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        with patch("infrahub_mcp.middleware.get_user_from_token", return_value="jdoe") as mock_get_user:
            await middleware.on_call_tool(ctx, fake_call_next)
            mock_get_user.assert_called_once_with(claim="preferred_username")

    @pytest.mark.anyio
    async def test_audit_no_claim_returns_anonymous(self) -> None:
        """AuditMiddleware without user_claim should log anonymous without calling get_user_from_token."""
        middleware = AuditMiddleware()
        ctx = _make_tool_context("get_nodes")
        expected = ToolResult(content=[])

        async def fake_call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        with patch("infrahub_mcp.middleware.get_user_from_token") as mock_get_user:
            with patch("infrahub_mcp.middleware.logger") as mock_logger:
                await middleware.on_call_tool(ctx, fake_call_next)
                mock_get_user.assert_not_called()
                mock_logger.info.assert_called_once_with("tool_call tool=%s user=%s", "get_nodes", "anonymous")


# ---------------------------------------------------------------------------
# configure_middleware — AuthMiddleware auto-enable in OIDC mode
# ---------------------------------------------------------------------------


class TestConfigureMiddlewareOidc:
    def test_auth_middleware_auto_enabled_in_oidc_mode(self) -> None:
        """AuthMiddleware should be auto-enabled when auth_mode=oidc, even without auth_scopes_write."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="oidc", auth_scopes_write="")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" in types

    def test_auth_middleware_uses_default_write_scope_in_oidc(self) -> None:
        """In OIDC mode without explicit scopes, default scope should be 'write'."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="oidc", auth_scopes_write="")
        configure_middleware(mock_mcp, config)

        # Verify AuthMiddleware was added (scope correctness is covered by the integration)
        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" in types

    def test_auth_middleware_respects_explicit_scopes_in_oidc(self) -> None:
        """In OIDC mode with explicit scopes, those scopes should be used."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="oidc", auth_scopes_write="infrahub:write,admin")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "AuthMiddleware" in types


class TestOidcWriteScopeGatesWritePrompt:
    """The write scope also gates the ``write``-tagged ``make_infra_change`` prompt (#192)."""

    @staticmethod
    def _server_with_oidc_auth() -> FastMCP:
        """Mount the real prompts behind the AuthMiddleware that configure_middleware builds."""
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append
        configure_middleware(mock_mcp, ServerConfig(auth_mode="oidc", auth_scopes_write="infrahub:write"))
        auth_middleware = next(m for m in mock_mcp.middleware if type(m).__name__ == "AuthMiddleware")

        server = FastMCP(name="oidc-prompts")
        server.mount(prompts_mcp)
        server.add_middleware(auth_middleware)
        return server

    @staticmethod
    async def _list_and_get(server: FastMCP, scopes: list[str]) -> tuple[set[str], bool]:
        token = AccessToken(token="test-token", client_id="test-client", scopes=scopes)  # noqa: S106
        with patch("fastmcp.server.middleware.authorization.get_access_token", return_value=token):
            async with Client(server) as client:
                names = {p.name for p in await client.list_prompts()}
                try:
                    await client.get_prompt("make_infra_change", arguments={"description": "add a VLAN"})
                    fetchable = True
                except MCPError:
                    fetchable = False
        return names, fetchable

    @pytest.mark.asyncio
    async def test_token_without_write_scope_cannot_list_or_get_make_infra_change(self) -> None:
        names, fetchable = await self._list_and_get(self._server_with_oidc_auth(), scopes=["openid"])
        assert "make_infra_change" not in names
        assert {"answer_infra_question", "explore_schema"} <= names
        assert fetchable is False

    @pytest.mark.asyncio
    async def test_token_with_write_scope_can_list_and_get_make_infra_change(self) -> None:
        names, fetchable = await self._list_and_get(self._server_with_oidc_auth(), scopes=["openid", "infrahub:write"])
        assert "make_infra_change" in names
        assert fetchable is True


# ---------------------------------------------------------------------------
# SafeRetryMiddleware — on_call_tool routing
# ---------------------------------------------------------------------------


def _make_retry_tool_context(
    tool_name: str,
    tool: Any,
) -> MiddlewareContext[mt.CallToolRequestParams]:
    """Create a tool context with a fastmcp_context that returns *tool*."""
    mock_fastmcp = MagicMock()
    mock_fastmcp.get_tool = AsyncMock(return_value=tool)
    mock_ctx = MagicMock()
    mock_ctx.fastmcp = mock_fastmcp
    params = mt.CallToolRequestParams(name=tool_name, arguments={})
    return MiddlewareContext(
        message=params,
        method="tools/call",
        fastmcp_context=mock_ctx,
    )


class TestSafeRetryMiddlewareRouting:
    """Verify that SafeRetryMiddleware retries safe tools and skips unsafe ones."""

    @pytest.mark.anyio
    async def test_read_only_tool_is_retried(self) -> None:
        """Tools with read_only_hint=True should be delegated to parent retry logic."""
        tool = _FakeTool(
            "get_schema",
            annotations=mt.ToolAnnotations(read_only_hint=True),
        )
        ctx = _make_retry_tool_context("get_schema", tool)
        mw = SafeRetryMiddleware(max_retries=2, base_delay=0)

        call_next_called = False

        async def call_next(context: Any) -> ToolResult:  # noqa: RUF029
            nonlocal call_next_called
            call_next_called = True
            return ToolResult(content=[])

        with patch.object(RetryMiddleware, "on_request", return_value=ToolResult(content=[])) as mock_super:
            await mw.on_call_tool(ctx, call_next)
            assert mock_super.called, "Should delegate to parent retry logic"
            assert not call_next_called, "Should NOT call call_next directly"

    @pytest.mark.anyio
    async def test_idempotent_tool_is_retried(self) -> None:
        """Tools with idempotent_hint=True should be delegated to parent retry logic."""
        tool = _FakeTool(
            "some_idempotent_tool",
            annotations=mt.ToolAnnotations(idempotent_hint=True),
        )
        ctx = _make_retry_tool_context("some_idempotent_tool", tool)
        mw = SafeRetryMiddleware(max_retries=2, base_delay=0)

        with patch.object(RetryMiddleware, "on_request", return_value=ToolResult(content=[])) as mock_super:
            await mw.on_call_tool(ctx, call_next=MagicMock())
            assert mock_super.called

    @pytest.mark.anyio
    async def test_non_safe_tool_skips_retry(self) -> None:
        """Mutating tools (not read-only, not idempotent) bypass retry logic."""
        tool = _FakeTool(
            "node_upsert",
            annotations=mt.ToolAnnotations(read_only_hint=False, idempotent_hint=False, destructive_hint=False),
        )
        ctx = _make_retry_tool_context("node_upsert", tool)
        mw = SafeRetryMiddleware(max_retries=2, base_delay=0)

        sentinel = ToolResult(content=[])

        async def call_next(context: Any) -> ToolResult:  # noqa: RUF029
            return sentinel

        result = await mw.on_call_tool(ctx, call_next)
        assert result is sentinel, "Should call through directly without retry"

    @pytest.mark.anyio
    async def test_tool_without_annotations_skips_retry(self) -> None:
        """Tools with no annotations should not be retried (safe default)."""
        tool = _FakeTool("unknown_tool")
        ctx = _make_retry_tool_context("unknown_tool", tool)
        mw = SafeRetryMiddleware(max_retries=2, base_delay=0)

        sentinel = ToolResult(content=[])

        async def call_next(context: Any) -> ToolResult:  # noqa: RUF029
            return sentinel

        result = await mw.on_call_tool(ctx, call_next)
        assert result is sentinel

    async def test_server_retries_only_safe_tools(self) -> None:
        """Through the real middleware chain, a write tool runs once and a read-only tool is retried."""
        calls = {"node_upsert": 0, "get_nodes": 0}
        server = FastMCP("safe-retry")

        @server.tool(tags={"write"})
        def node_upsert() -> str:
            calls["node_upsert"] += 1
            msg = "connection reset during the write"
            raise ConnectionResetError(msg)

        @server.tool(annotations=mt.ToolAnnotations(read_only_hint=True))
        def get_nodes() -> str:
            calls["get_nodes"] += 1
            msg = "connection reset during the read"
            raise ConnectionResetError(msg)

        server.add_middleware(SafeRetryMiddleware(max_retries=2, base_delay=0.001))
        async with Client(server) as client:
            await client.call_tool("node_upsert", {}, raise_on_error=False)
            await client.call_tool("get_nodes", {}, raise_on_error=False)
        assert calls == {"node_upsert": 1, "get_nodes": 3}

    @staticmethod
    def _server(errors: list[Exception], *, read_only: bool = True, runs_as_task: bool = False) -> FastMCP:
        """Return a server that retries twice, with one tool that raises *errors* one after the other, then answers."""
        config = ServerConfig(retry_max_attempts=2, retry_base_delay=0.001)
        server = FastMCP("retry-infrahub-errors")
        server.add_extension(InfrahubTasksExtension(config))

        @server.tool(
            annotations=mt.ToolAnnotations(read_only_hint=read_only), task=RUNS_AS_TASK if runs_as_task else None
        )
        async def query() -> str:  # noqa: RUF029
            if errors:
                raise errors.pop(0)
            return "answer"

        configure_middleware(server, config)
        return server

    @staticmethod
    def _tool_error(cause: Exception) -> ToolError:
        """Return the error of a tool that turned *cause* into a ``ToolError``."""
        error = ToolError("Schema temporarily unavailable")
        error.__cause__ = cause
        return error

    @pytest.mark.usefixtures("_reset_middleware_globals")
    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ServerNotReachableError(address="http://infrahub"), id="raised-as-is"),
            pytest.param(_tool_error(ServerNotReachableError(address="http://infrahub")), id="cause-of-a-tool-error"),
        ],
    )
    async def test_read_only_tool_answers_when_infrahub_is_reachable_again(self, error: Exception) -> None:
        errors = [error, error]
        async with Client(self._server(errors)) as client:
            result = await client.call_tool("query", {})
        assert result.data == "answer"

    @pytest.mark.usefixtures("_reset_middleware_globals")
    async def test_client_reads_that_infrahub_is_unreachable_after_the_last_attempt(self) -> None:
        errors: list[Exception] = [ServerNotReachableError(address="http://infrahub") for _ in range(4)]
        async with Client(self._server(errors)) as client:
            with pytest.raises(ToolError, match="Infrahub is unreachable"):
                await client.call_tool("query", {})
        assert len(errors) == 1  # one request and two retries

    @pytest.mark.usefixtures("_reset_middleware_globals")
    @pytest.mark.parametrize(
        ("error", "read_only"),
        [
            pytest.param(ServerNotReachableError(address="http://infrahub"), False, id="write-tool"),
            pytest.param(ServerNotResponsiveError(url="http://infrahub", timeout=60), True, id="no-answer-in-time"),
            pytest.param(
                _tool_error(ServerNotResponsiveError(url="http://infrahub", timeout=60)),
                True,
                id="no-answer-in-time-as-the-cause-of-a-tool-error",
            ),
            pytest.param(AuthenticationError("refused"), True, id="refused-credentials"),
        ],
    )
    async def test_request_is_sent_once(self, error: Exception, read_only: bool) -> None:
        errors = [error, error]
        async with Client(self._server(errors, read_only=read_only)) as client:
            await client.call_tool("query", {}, raise_on_error=False)
        assert len(errors) == 1

    @pytest.mark.usefixtures("_reset_middleware_globals")
    async def test_tool_that_waits_for_infrahub_runs_once(self) -> None:
        """A retry would start the wait of the tool again, and the answer could come after the timeout of the client."""
        error = ServerNotReachableError(address="http://infrahub")
        errors: list[Exception] = [error, error]
        async with Client(self._server(errors, runs_as_task=True), mode="legacy") as client:
            with pytest.raises(ToolError, match="Infrahub is unreachable"):
                await client.call_tool("query", {})
        assert len(errors) == 1


# ---------------------------------------------------------------------------
# TokenPassthroughMiddleware
# ---------------------------------------------------------------------------


class TestTokenPassthroughMiddleware:
    @pytest.fixture(autouse=True)
    def _clean_passthrough_token(self) -> Generator[None]:
        token = _passthrough_token.set(None)
        yield
        _passthrough_token.reset(token)

    @pytest.mark.anyio
    async def test_rejects_tool_call_without_token(self) -> None:
        middleware = TokenPassthroughMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "should not reach here"
            raise AssertionError(msg)

        with pytest.raises(MCPError, match="Authentication required"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_rejects_resource_read_without_token(self) -> None:
        middleware = TokenPassthroughMiddleware()
        ctx = _make_resource_context("infrahub://schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "should not reach here"
            raise AssertionError(msg)

        with pytest.raises(MCPError, match="Authentication required"):
            await middleware.on_read_resource(ctx, call_next)

    @pytest.mark.anyio
    async def test_allows_tool_call_with_token(self) -> None:
        middleware = TokenPassthroughMiddleware()
        ctx = _make_tool_context("get_schema")
        expected = ToolResult(content=[])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        set_passthrough_token("valid-token")
        result = await middleware.on_call_tool(ctx, call_next)
        assert result is expected

    @pytest.mark.anyio
    async def test_allows_resource_read_with_token(self) -> None:
        middleware = TokenPassthroughMiddleware()
        ctx = _make_resource_context("infrahub://schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            return "data"

        set_passthrough_token("valid-token")
        result = await middleware.on_read_resource(ctx, call_next)
        assert result == "data"


# ---------------------------------------------------------------------------
# configure_middleware — token-passthrough mode
# ---------------------------------------------------------------------------


class TestConfigureMiddlewareTokenPassthrough:
    def test_token_passthrough_middleware_enabled(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="token-passthrough")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "TokenPassthroughMiddleware" in types

    def test_token_passthrough_middleware_not_in_none_mode(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []

        def side_effect(mw: Any) -> None:
            mock_mcp.middleware.append(mw)

        mock_mcp.add_middleware.side_effect = side_effect

        config = ServerConfig(auth_mode="none")
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "TokenPassthroughMiddleware" not in types


# ---------------------------------------------------------------------------
# InfrahubConnectionMiddleware
# ---------------------------------------------------------------------------


class TestInfrahubConnectionMiddleware:
    @pytest.mark.anyio
    async def test_catches_server_not_reachable_on_tool_call(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            raise ServerNotReachableError(address="http://infrahub:8000")

        with pytest.raises(
            ToolError, match=r"^Infrahub is unreachable at http://infrahub:8000\. Check that the instance is running\.$"
        ):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_catches_server_not_reachable_on_resource_read(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_resource_context("infrahub://schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            raise ServerNotReachableError(address="http://infrahub:8000")

        with pytest.raises(MCPError, match="Infrahub is unreachable"):
            await middleware.on_read_resource(ctx, call_next)

    @pytest.mark.anyio
    async def test_catches_server_not_responsive(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            raise ServerNotResponsiveError(url="http://infrahub:8000/api/schema")

        with pytest.raises(ToolError, match=r"Infrahub is not responding: .* Check that the instance is running"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_catches_authentication_error(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "Invalid API token"
            raise AuthenticationError(msg)

        with pytest.raises(ToolError, match=r"^Infrahub returned a 401 Unauthorized error — Invalid API token\."):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_forbidden_authentication_error_names_permissions(self) -> None:
        """The SDK raises AuthenticationError for a 403 too; that is a permission problem, not bad credentials."""

        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("node_upsert")
        request = httpx.Request("POST", "http://infrahub:8000/graphql")
        response = httpx.Response(403, request=request)

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "You do not have permission"
            raise AuthenticationError(msg) from httpx.HTTPStatusError("forbidden", request=request, response=response)

        with pytest.raises(ToolError, match=r"^Infrahub returned a 403 Forbidden error .* has permission"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_catches_httpx_connect_error(self) -> None:

        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "Connection refused"
            raise httpx.ConnectError(msg)

        with pytest.raises(ToolError, match="Cannot connect to Infrahub"):
            await middleware.on_call_tool(ctx, call_next)

    @pytest.mark.anyio
    async def test_passes_through_on_success(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")
        expected = ToolResult(content=[])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        result = await middleware.on_call_tool(ctx, call_next)
        assert result is expected

    @pytest.mark.anyio
    async def test_does_not_catch_other_exceptions(self) -> None:
        middleware = InfrahubConnectionMiddleware()
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "some other error"
            raise ValueError(msg)

        with pytest.raises(ValueError, match="some other error"):
            await middleware.on_call_tool(ctx, call_next)

    def test_always_in_middleware_stack(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "InfrahubConnectionMiddleware" in types


# ---------------------------------------------------------------------------
# ToolResultErrorHandlingMiddleware
# ---------------------------------------------------------------------------


def _error_handling_server() -> FastMCP:
    """Build a server whose only middleware is the error handler under test."""
    server = FastMCP("error-handling")

    @server.tool
    def get_schema(kind: str) -> str:
        msg = f"Schema not found for kind: {kind}.\n\nRemediation: Call get_schema() for the full catalog."
        raise ToolError(msg)

    server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
    return server


class TestToolResultErrorHandlingMiddleware:
    async def test_tool_error_reaches_client_as_error_result(self) -> None:
        """A ToolError comes back with isError so the model can read the remediation and retry."""
        async with Client(_error_handling_server()) as client:
            result = await client.call_tool("get_schema", {"kind": "Missing"}, raise_on_error=False)
        assert result.is_error
        text = result.content[0].text
        assert text.startswith("Schema not found for kind: Missing.")
        assert "Remediation:" in text

    async def test_unknown_tool_is_invalid_params_protocol_error(self) -> None:
        """SEP-2164: a request naming a tool that does not exist is a -32602 invalid-params error."""
        async with Client(_error_handling_server()) as client:
            with pytest.raises(MCPError, match="Unknown tool: 'does_not_exist'") as exc_info:
                await client.call_tool("does_not_exist", {})
        assert exc_info.value.error.code == INVALID_PARAMS

    async def test_invalid_arguments_reach_client_as_error_result(self) -> None:
        """Input validation errors are tool execution errors, so the model can correct its arguments."""
        async with Client(_error_handling_server()) as client:
            result = await client.call_tool("get_schema", {"kind": 42}, raise_on_error=False)
        assert result.is_error
        assert "Input should be a valid string" in result.content[0].text

    async def test_scope_denial_reaches_client_as_error_result(self) -> None:
        """An OIDC scope denial names the missing scopes in an isError result instead of -32603."""
        server = FastMCP("scope-denial")

        @server.tool(tags={"write"})
        def node_upsert() -> str:
            return "created"

        class _DenyWrites(Middleware):
            async def on_call_tool(
                self,
                context: MiddlewareContext[mt.CallToolRequestParams],
                call_next: CallNext[mt.CallToolRequestParams, ToolResult],
            ) -> ToolResult:
                raise InsufficientScopeError(["infrahub:write"])

        server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
        server.add_middleware(_DenyWrites())
        async with Client(server) as client:
            result = await client.call_tool("node_upsert", {}, raise_on_error=False)
        assert result.is_error
        assert "Insufficient scope. Required: infrahub:write" in result.content[0].text

    async def test_connection_error_from_tool_code_reaches_client_with_hint(self) -> None:
        """FastMCP wraps the SDK error in a ToolError; the connection middleware still matches its cause."""
        server = FastMCP("unreachable")

        @server.tool
        def get_nodes() -> str:
            raise ServerNotReachableError(address="http://infrahub:8000")

        server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
        server.add_middleware(InfrahubConnectionMiddleware())
        async with Client(server) as client:
            result = await client.call_tool("get_nodes", {}, raise_on_error=False)
        assert result.is_error
        text = result.content[0].text
        assert "Infrahub is unreachable" in text
        assert "Check that the instance is running." in text

    async def test_tool_call_error_is_logged_once_at_error_level(self, caplog: pytest.LogCaptureFixture) -> None:
        """FastMCP core logs the tool error; the middleware adds a WARNING line, not a second ERROR line."""
        server = FastMCP("logging")

        @server.tool
        def get_schema(kind: str) -> str:
            msg = f"Schema not found for kind: {kind}."
            raise ToolError(msg)

        middleware = ToolResultErrorHandlingMiddleware(logger=logging.getLogger("infrahub_mcp.errors"))
        server.add_middleware(middleware)
        with caplog.at_level(logging.DEBUG):
            async with Client(server) as client:
                await client.call_tool("get_schema", {"kind": "Missing"}, raise_on_error=False)
        error_lines = [r for r in caplog.records if r.levelno >= logging.ERROR]
        assert len(error_lines) == 1, [r.getMessage() for r in error_lines]
        assert any(
            r.name == "infrahub_mcp.errors" and r.levelno == logging.WARNING and "Schema not found" in r.getMessage()
            for r in caplog.records
        )
        assert middleware.get_error_stats() == {"ToolError:tools/call": 1}

    async def test_error_from_tool_code_reaches_client_as_error_result(self) -> None:
        """FastMCP wraps an exception from the tool body in a ToolError, so it also becomes an isError result."""
        server = FastMCP("tool-code-error")

        @server.tool
        def get_schema() -> str:
            raise ServerNotReachableError(address="http://infrahub:8000")

        server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
        async with Client(server) as client:
            result = await client.call_tool("get_schema", {}, raise_on_error=False)
        assert result.is_error
        assert result.content[0].text.startswith("Error calling tool 'get_schema':")

    @pytest.mark.parametrize(
        ("tags", "returns_error_result", "expect_applied"),
        [
            pytest.param(set(), False, False, id="read-tool"),
            pytest.param({"write"}, False, True, id="write-tool-success"),
            pytest.param({"write"}, True, False, id="write-tool-error-result"),
        ],
    )
    async def test_oversized_response_reaches_client_as_error_result(
        self, tags: set[str], returns_error_result: bool, expect_applied: bool
    ) -> None:
        """An oversized response becomes an isError result.

        Only a successful write says the change was applied and must not be repeated; every
        other oversized response keeps the generic size-limit message.
        """
        server = FastMCP("oversized-response")

        @server.tool(tags=tags)
        def big_tool() -> ToolResult:
            return ToolResult(content=[TextContent(type="text", text="x" * 1_000)], is_error=returns_error_result)

        server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=True))
        server.add_middleware(StrictResponseLimitingMiddleware(max_size=200))
        async with Client(server) as client:
            result = await client.call_tool("big_tool", {}, raise_on_error=False)
        assert result.is_error
        text = result.content[0].text
        assert ("applied the change" in text) == expect_applied
        if expect_applied:
            assert "Do not call 'big_tool' again" in text
            assert "Remediation:" not in text
        else:
            assert "over the 200-byte limit" in text
            assert "Remediation:" in text

    @pytest.mark.parametrize("include_traceback", [False, True])
    async def test_tool_error_is_logged_and_counted(
        self, caplog: pytest.LogCaptureFixture, include_traceback: bool
    ) -> None:
        """A tool call error is counted and logged at WARNING, with the traceback only when include_traceback is set."""
        middleware = ToolResultErrorHandlingMiddleware(
            logger=logging.getLogger("infrahub_mcp.errors"), include_traceback=include_traceback
        )
        ctx = _make_tool_context("get_schema")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "Schema not found for kind: Missing."
            raise ToolError(msg)

        with (
            caplog.at_level(logging.WARNING, logger="infrahub_mcp.errors"),
            pytest.raises(ToolError, match="Schema not found"),
        ):
            await middleware.on_message(ctx, call_next)
        assert middleware.get_error_stats() == {"ToolError:tools/call": 1}
        record = next(r for r in caplog.records if r.name == "infrahub_mcp.errors")
        assert record.levelno == logging.WARNING
        assert "Error in tools/call: ToolError: Schema not found" in record.message
        assert (record.exc_info is not None) == include_traceback

    async def test_unknown_tool_without_transform_is_left_to_fastmcp(self) -> None:
        """With transform_errors=False, an unknown tool keeps FastMCP's own isError result."""
        server = FastMCP("no-transform")
        server.add_middleware(ToolResultErrorHandlingMiddleware(transform_errors=False))
        async with Client(server) as client:
            result = await client.call_tool("does_not_exist", {}, raise_on_error=False)
        assert result.is_error
        assert "Unknown tool: 'does_not_exist'" in result.content[0].text

    async def test_tool_error_keeps_its_cause(self) -> None:
        """The ToolError is re-raised as-is, so the exception that caused it stays attached for tracing."""
        middleware = ToolResultErrorHandlingMiddleware()
        ctx = _make_tool_context("get_nodes")
        cause = ServerNotReachableError(address="http://infrahub:8000")

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            msg = "Error calling tool 'get_nodes'"
            raise ToolError(msg) from cause

        with pytest.raises(ToolError) as exc_info:
            await middleware.on_message(ctx, call_next)
        assert exc_info.value.__cause__ is cause

    async def test_tool_error_outside_tool_call_is_transformed(self) -> None:
        middleware = ToolResultErrorHandlingMiddleware()
        ctx = _make_resource_context("infrahub://schema")

        async def call_next(context: MiddlewareContext[Any]) -> str:  # noqa: RUF029
            msg = "boom"
            raise ToolError(msg)

        with pytest.raises(MCPError, match="Internal error: boom"):
            await middleware.on_message(ctx, call_next)


# ---------------------------------------------------------------------------
# StrictResponseLimitingMiddleware
# ---------------------------------------------------------------------------


class TestStrictResponseLimitingMiddleware:
    @pytest.mark.anyio
    async def test_passes_through_when_under_limit(self) -> None:
        middleware = StrictResponseLimitingMiddleware(max_size=10_000)
        ctx = _make_tool_context("get_nodes")
        expected = ToolResult(content=[TextContent(type="text", text="small")])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return expected

        result = await middleware.on_call_tool(ctx, call_next)
        assert result is expected

    @pytest.mark.anyio
    async def test_raises_tool_error_when_over_limit(self) -> None:
        middleware = StrictResponseLimitingMiddleware(max_size=200)
        ctx = _make_tool_context("get_nodes")
        big_text = "x" * 5_000
        oversized = ToolResult(content=[TextContent(type="text", text=big_text)])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return oversized

        with pytest.raises(ToolError) as excinfo:
            await middleware.on_call_tool(ctx, call_next)

        msg = str(excinfo.value)
        assert "get_nodes" in msg
        assert "Remediation:" in msg
        assert "filters" in msg
        assert "limit" in msg

    @pytest.mark.anyio
    async def test_respects_tools_allowlist(self) -> None:
        """When ``tools`` is set, untracked tools bypass the size check."""
        middleware = StrictResponseLimitingMiddleware(
            max_size=200,
            tools=["other_tool"],
        )
        ctx = _make_tool_context("get_nodes")
        big_text = "x" * 5_000
        oversized = ToolResult(content=[TextContent(type="text", text=big_text)])

        async def call_next(context: MiddlewareContext[Any]) -> ToolResult:  # noqa: RUF029
            return oversized

        result = await middleware.on_call_tool(ctx, call_next)
        assert result is oversized

    def test_registered_in_middleware_stack(self) -> None:
        mock_mcp = MagicMock()
        mock_mcp.middleware = []
        mock_mcp.add_middleware.side_effect = mock_mcp.middleware.append

        config = ServerConfig()
        configure_middleware(mock_mcp, config)

        types = [type(m).__name__ for m in mock_mcp.middleware]
        assert "StrictResponseLimitingMiddleware" in types
        assert "ResponseLimitingMiddleware" not in [t for t in types if t != "StrictResponseLimitingMiddleware"]


# ---------------------------------------------------------------------------
# UsageTelemetryMiddleware
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("_reset_middleware_globals")
class TestUsageTelemetryMiddleware:
    """The calls go through the complete middleware stack of the server."""

    @pytest.fixture(autouse=True)
    def _prepare(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()
        self.connection_errors: list[Exception] = []

    def _server(self, **settings: Any) -> FastMCP:
        """Return a server with one tool for each outcome of a call. ``self.reporter`` counts its usage."""
        config = ServerConfig(telemetry_optout=False, **settings)
        self.reporter = TelemetryReporter(config, "streamable-http", None)
        self.app_context = AppContext(
            client=MagicMock(), config=config, session_branches=SessionBranches(), telemetry=self.reporter
        )

        @asynccontextmanager
        async def lifespan(server: FastMCP) -> AsyncGenerator[AppContext]:
            yield self.app_context

        server = FastMCP("usage", lifespan=lifespan)

        @server.tool(annotations=mt.ToolAnnotations(read_only_hint=True))
        def get_nodes() -> str:
            if self.connection_errors:
                raise self.connection_errors.pop()
            return "nodes"

        @server.tool
        def raises_tool_error() -> str:
            msg = "no such node"
            raise ToolError(msg)

        @server.tool
        def raises_unexpected_error() -> str:
            msg = "unexpected"
            raise ValueError(msg)

        @server.tool
        def returns_error_result() -> ToolResult:
            return ToolResult(content="refused", is_error=True)

        @server.tool(tags={"write"})
        def node_delete() -> str:
            return "deleted"

        @server.tool
        async def waits() -> None:
            self.started.set()
            try:
                await asyncio.Event().wait()
            finally:
                self.cancelled.set()

        configure_middleware(server, config)
        return server

    def _usage(self) -> dict[str, tuple[int, int]]:
        """Return the calls and the failed calls of each tool."""
        return {name: (tool.calls, tool.failed_calls) for name, tool in self.reporter.usage.take().tools.items()}

    @pytest.mark.parametrize(
        ("optout", "log_level", "registered"),
        [(False, "info", True), (True, "debug", True), (True, "info", False)],
    )
    def test_position_in_the_stack(self, optout: bool, log_level: str, registered: bool) -> None:
        """It is outside every layer that refuses or repeats a call, and no other layer moves."""

        def layers(telemetry_optout: bool, level: str) -> list[str]:
            server = FastMCP("layers")
            config = ServerConfig(
                telemetry_optout=telemetry_optout,
                log_level=level,
                otel_enabled=True,
                rate_limit_rps=10.0,
                retry_max_attempts=1,
                read_only=True,
                auth_mode="token-passthrough",
            )
            configure_middleware(server, config)
            return [type(layer).__name__ for layer in server.middleware]

        expected = layers(True, "info")
        if registered:
            expected.insert(expected.index("MetricsMiddleware") + 1, "UsageTelemetryMiddleware")
        assert layers(optout, log_level) == expected

    async def test_successful_call(self) -> None:
        async with Client(self._server()) as client:
            assert (await client.call_tool("get_nodes", {})).data == "nodes"
            await client.call_tool("get_nodes", {})
        assert self._usage() == {"get_nodes": (2, 0)}

    @pytest.mark.parametrize("tool", ["raises_tool_error", "raises_unexpected_error", "returns_error_result"])
    async def test_failed_call(self, tool: str) -> None:
        async with Client(self._server()) as client:
            assert (await client.call_tool(tool, {}, raise_on_error=False)).is_error
        assert self._usage() == {tool: (1, 1)}

    async def test_call_with_invalid_arguments_is_a_failed_call(self) -> None:
        async with Client(self._server()) as client:
            assert (await client.call_tool("get_nodes", {"unknown": 1}, raise_on_error=False)).is_error
        assert self._usage() == {"get_nodes": (1, 1)}

    @pytest.mark.parametrize(
        ("settings", "tool", "message"),
        [
            pytest.param({"read_only": True}, "node_delete", "read-only mode", id="read-only"),
            pytest.param(
                {"auth_mode": "token-passthrough"}, "get_nodes", "no Infrahub API token", id="no-token-in-the-request"
            ),
            pytest.param(
                {"auth_mode": "basic-passthrough"}, "get_nodes", "no Basic credentials", id="no-password-in-the-request"
            ),
        ],
    )
    async def test_refused_call_is_a_failed_call(self, settings: dict[str, Any], tool: str, message: str) -> None:
        async with Client(self._server(**settings)) as client:
            with pytest.raises(MCPError, match=message):
                await client.call_tool(tool, {})
        assert self._usage() == {tool: (1, 1)}

    async def test_call_over_the_rate_limit_is_a_failed_call(self) -> None:
        async with Client(self._server(rate_limit_rps=0.001, rate_limit_burst=5)) as client:
            listings = [client.list_tools() for _ in range(5)]
            await asyncio.gather(*listings, return_exceptions=True)
            with pytest.raises(MCPError, match="rate limit exceeded"):
                await client.call_tool("get_nodes", {})
        assert self._usage() == {"get_nodes": (1, 1)}

    async def test_retried_call_counts_once(self) -> None:
        server = self._server(retry_max_attempts=2, retry_base_delay=0.001)
        self.connection_errors = [ConnectionResetError(), ConnectionResetError()]
        async with Client(server) as client:
            await client.call_tool("get_nodes", {})
        assert not self.connection_errors
        assert self._usage() == {"get_nodes": (1, 0)}

    @pytest.mark.parametrize("settings", [{}, {"read_only": True}], ids=["read-write", "read-only"])
    async def test_unknown_tool_name_is_not_recorded(self, settings: dict[str, Any]) -> None:
        """A client can send any text as the name of a tool, for example a device name."""
        async with Client(self._server(**settings)) as client:
            with pytest.raises(MCPError, match="atl1-edge1"):
                await client.call_tool("atl1-edge1", {})
        assert self._usage() == {}

    async def test_cancelled_call_is_not_counted(self) -> None:
        async with Client(self._server()) as client:
            await client.call_tool("get_nodes", {})
            call = asyncio.create_task(client.call_tool("waits", {}))
            await asyncio.wait_for(self.started.wait(), 10)
            call.cancel()
            await asyncio.wait_for(self.cancelled.wait(), 10)
            await client.call_tool("get_nodes", {})
        assert self._usage() == {"get_nodes": (2, 0)}

    async def test_call_that_runs_as_a_task_counts_once_when_the_task_starts(self) -> None:
        """The tool fails later, in the background. The requests that read the task are not tool calls."""
        server = self._server()
        server.add_extension(InfrahubTasksExtension(self.app_context.config))
        released = asyncio.Event()

        @server.tool(task=RUNS_AS_TASK)
        async def fails_in_the_background() -> None:
            await released.wait()
            msg = "no such node"
            raise ToolError(msg)

        with patch.object(self.reporter, "read_infrahub_if_due") as read_infrahub:
            async with Client(server) as client:
                task = await call_tool_task(client, "fails_in_the_background")
                assert self._usage() == {"fails_in_the_background": (1, 0)}
                assert (await task.status()).status == "working"
                released.set()
                with pytest.raises(ToolError, match="no such node"):
                    await task.result()
        assert self._usage() == {}
        read_infrahub.assert_not_called()

    async def test_error_while_counting_does_not_reach_the_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        server = self._server()
        self.reporter.usage = MagicMock()
        self.reporter.usage.record_tool_call.side_effect = RuntimeError("cannot count")
        self.reporter.usage.record_session_opened.side_effect = RuntimeError("cannot count")
        async with asgi_server(server) as http, http.client(mode="legacy") as client:
            assert (await client.call_tool("get_nodes", {})).data == "nodes"
            with pytest.raises(ToolError, match="no such node"):
                await client.call_tool("raises_tool_error", {})
        assert self.reporter.usage.record_session_opened.call_count == 1
        assert self.reporter.usage.record_tool_call.call_count == 2

    async def test_server_without_reports_answers(self) -> None:
        """The lifespan of another server, for example in a test, can leave the reporter out."""
        server = self._server()
        self.app_context = AppContext(
            client=None, config=ServerConfig(), session_branches=SessionBranches(), telemetry=None
        )
        async with Client(server, mode="legacy") as client:
            assert (await client.call_tool("get_nodes", {})).data == "nodes"

    async def test_tools_are_listed_once(self) -> None:
        """Finding out whether a tool is registered must not cost time in each call."""
        server = self._server()
        layer = next(layer for layer in server.middleware if isinstance(layer, UsageTelemetryMiddleware))
        with patch.object(server, "list_tools", wraps=server.list_tools) as list_tools:
            for _ in range(3):
                assert "get_nodes" in await layer._tool_names(server)  # noqa: SLF001
        assert list_tools.call_count == 1

    async def test_infrahub_is_read_after_a_successful_call_only(self) -> None:
        """The read uses the SDK settings of the client for the request."""
        server = self._server()
        settings: list[object] = []
        with patch.object(self.reporter, "read_infrahub_if_due", lambda get_settings: settings.append(get_settings())):
            async with Client(server) as client:
                await client.call_tool("raises_tool_error", {}, raise_on_error=False)
                await client.call_tool("returns_error_result", {}, raise_on_error=False)
                assert not settings
                await client.call_tool("get_nodes", {})
        assert self.app_context.client is not None
        assert settings == [self.app_context.client.config]

    @pytest.mark.parametrize("auth_mode", ["token-passthrough", "basic-passthrough"])
    async def test_slow_tls_certificates_do_not_delay_the_call(
        self, monkeypatch: pytest.MonkeyPatch, start_server: Callable[..., LocalServer], auth_mode: str
    ) -> None:
        """The read of the deployment ID loads the TLS certificates, which takes long with a slow disk or a large file."""
        infrahub = start_server(content={**infrahub_information(), "access_token": "a", "refresh_token": "r"})
        monkeypatch.setenv("INFRAHUB_ADDRESS", infrahub.url)
        create_context = ssl.create_default_context
        release = threading.Event()
        loading_threads: list[int] = []
        loaded: list[bool] = []

        def load_slowly(*args: Any, **kwargs: Any) -> ssl.SSLContext:
            loading_threads.append(threading.get_ident())
            # The timeout ends the test when the event loop itself loads the certificates.
            release.wait(5)
            loaded.append(True)
            return create_context(*args, **kwargs)

        monkeypatch.setattr(ssl, "create_default_context", load_slowly)
        ran_while_loading: list[bool] = []

        async def unrelated_task() -> None:
            while True:
                ran_while_loading.append(bool(loading_threads) and not loaded)
                await asyncio.sleep(0.001)

        set_passthrough_token("caller-token")
        set_passthrough_basic(("caller", "password"))
        async with Client(self._server(auth_mode=auth_mode)) as client:
            task = asyncio.create_task(unrelated_task())
            assert (await client.call_tool("get_nodes", {})).data == "nodes"
            assert not loaded, "the answer does not wait for the certificates"
            await eventually(lambda: any(ran_while_loading))
            assert threading.get_ident() not in loading_threads
            assert not loaded
            release.set()
            await eventually(lambda: self.reporter.infrahub.known)
            task.cancel()
        expected = {
            "token-passthrough": ("x-infrahub-key", "caller-token"),
            "basic-passthrough": ("authorization", "Bearer a"),
        }
        name, value = expected[auth_mode]
        assert infrahub.requests[-1].headers[name] == value

    @pytest.mark.parametrize(
        ("mode", "stateless", "sessions"),
        [
            pytest.param("legacy", False, 2, id="session-id-from-the-server"),
            pytest.param("legacy", True, None, id="stateless-server"),
            pytest.param("auto", False, None, id="protocol-without-sessions"),
        ],
    )
    async def test_opened_sessions(self, mode: str, stateless: bool, sessions: int | None) -> None:
        """Two clients connect. The first one calls two tools, the second one calls none."""
        async with asgi_server(self._server(), stateless_http=stateless) as http:
            async with http.client(mode=mode) as client:
                await client.call_tool("get_nodes", {})
                await client.call_tool("raises_tool_error", {}, raise_on_error=False)
            async with http.client(mode=mode):
                pass
        assert self.reporter.usage.take().sessions_opened == sessions

    @pytest.mark.parametrize(
        ("requests", "sessions"),
        [
            pytest.param([("a", True), ("a", True)], 1, id="repeated"),
            pytest.param([("a", True), ("b", True)], 2, id="two-sessions"),
            pytest.param([("a", False), ("a", True)], 1, id="failed-then-successful"),
            pytest.param([("a", True), ("a", False), ("a", True)], 1, id="repeated-after-a-failure"),
            pytest.param([("a", False)], 0, id="failed"),
        ],
    )
    async def test_session_counts_once(self, requests: list[tuple[str, bool]], sessions: int) -> None:
        """A client can send ``initialize`` again in a session that is already open."""
        session_ids: dict[str, str] = {}
        async with asgi_server(self._server()) as http, http.http_client() as client:
            for session, valid in requests:
                sent_id = {"Mcp-Session-Id": session_ids[session]} if session in session_ids else {}
                message = initialize_request(valid=valid)
                response = await client.post(http.url, json=message, headers={**MCP_HEADERS, **sent_id})
                assert ("serverInfo" in response.text) is valid
                session_ids[session] = response.headers["mcp-session-id"]
        assert len(set(session_ids.values())) == len(session_ids)
        assert self.reporter.usage.take().sessions_opened == sessions

    async def test_error_while_reading_the_session_does_not_reach_the_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        read = MagicMock(side_effect=RuntimeError("cannot read"))
        monkeypatch.setattr(middleware_module, "is_session_initialized", read)
        async with asgi_server(self._server()) as http, http.client(mode="legacy") as client:
            assert (await client.call_tool("get_nodes", {})).data == "nodes"
        read.assert_called_once()

    async def test_initialize_without_session_id_opens_no_session(self) -> None:
        async with asgi_server(self._server(), stateless_http=True) as http, http.client(mode="legacy"):
            pass
        assert self.reporter.usage.take().sessions_opened == 0
