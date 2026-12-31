import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from importlib.metadata import version
from typing import TYPE_CHECKING, Any

from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from infrahub_mcp.auth import create_auth_provider, passthrough_credentials
from infrahub_mcp.config import ServerConfig, load_config
from infrahub_mcp.connection import (
    create_shared_client,
    infrahub_address,
    is_passthrough,
    prime_env_from_dotenv,
    validate_startup,
)
from infrahub_mcp.constants import AUTH_MODE_OIDC
from infrahub_mcp.context import AppContext, publish_app_context
from infrahub_mcp.infrahub_errors import infrahub_error_message
from infrahub_mcp.mcp_events import InfrahubEventsExtension
from infrahub_mcp.mcp_tasks import InfrahubTasksExtension
from infrahub_mcp.middleware import (
    configure_middleware,
    get_caching_middleware,
    get_error_handling,
    get_metrics,
)
from infrahub_mcp.prompts.prompts import mcp as prompts_mcp
from infrahub_mcp.resources.branches import mcp as branches_resources_mcp
from infrahub_mcp.resources.schema import mcp as schema_resources_mcp
from infrahub_mcp.session_branch import SessionBranches
from infrahub_mcp.tools.generators import mcp as generators_mcp
from infrahub_mcp.tools.generators import write_mcp as generators_write_mcp
from infrahub_mcp.tools.gql import mcp as graphql_mcp
from infrahub_mcp.tools.long_running import mcp as long_running_mcp
from infrahub_mcp.tools.nodes import mcp as nodes_mcp
from infrahub_mcp.tools.schema import mcp as schema_tools_mcp
from infrahub_mcp.tools.session import mcp as session_mcp
from infrahub_mcp.tools.traversal import mcp as traversal_mcp
from infrahub_mcp.tools.write import mcp as write_mcp

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    # ASGI 3.0 application callable type — avoids a runtime dependency on asgiref.
    ASGIApp = Callable[..., Awaitable[None]]

_config: ServerConfig = load_config()


@asynccontextmanager
async def app_lifespan(server: FastMCP) -> AsyncGenerator[AppContext]:  # noqa: ARG001
    """Manage the application lifecycle: load .env, validate config, create client, yield context."""
    prime_env_from_dotenv()
    validate_startup(_config.auth_mode)
    client = create_shared_client(_config.auth_mode)
    app_ctx = AppContext(client=client, config=_config, session_branches=SessionBranches())
    publish_app_context(app_ctx)
    yield app_ctx


logger = logging.getLogger(__name__)

_auth_provider = create_auth_provider(_config)

mcp: FastMCP = FastMCP(
    name="Infrahub MCP Server",
    version=version("infrahub-mcp"),
    lifespan=app_lifespan,
    auth=_auth_provider,
)

# Middleware stack — structured logging, timing, error handling, audit, read-only enforcement
configure_middleware(mcp, _config)

# MCP tasks — tools that wait for Infrahub run in the background when the client supports it
mcp.add_extension(InfrahubTasksExtension(_config))

# MCP events — an agent subscribes to the changes in Infrahub when the client supports it
mcp.add_extension(InfrahubEventsExtension(_config))


@mcp.custom_route("/health", methods=["GET"])
async def health_check(request: Request) -> JSONResponse:  # noqa: ARG001
    """Health check endpoint for container orchestration probes.

    In shared-credential modes (``none``, ``oidc``), validates Infrahub
    connectivity via ``get_version()``. In passthrough modes, no server-side
    credentials exist so we only verify the Infrahub address is configured.
    Returns 200 when healthy, 503 when unhealthy.
    """
    if is_passthrough(_config.auth_mode):
        if not infrahub_address():
            return JSONResponse(
                {"status": "unhealthy", "reason": "INFRAHUB_ADDRESS is not configured"},
                status_code=503,
            )
        return JSONResponse({"status": "healthy", "auth_mode": _config.auth_mode})

    try:
        # A new client for each probe; never None here, since the passthrough modes returned above.
        client = create_shared_client(_config.auth_mode)
        assert client is not None  # noqa: S101
        await client.get_version()
    except Exception as exc:
        found = infrahub_error_message(exc)
        if found is None:
            logger.exception("Health check failed")
            return JSONResponse({"status": "unhealthy"}, status_code=503)
        _, reason = found
        logger.warning("Health check failed: %s", reason)
        return JSONResponse({"status": "unhealthy", "reason": reason}, status_code=503)
    else:
        return JSONResponse({"status": "healthy"})


@mcp.custom_route("/metrics", methods=["GET"])
async def metrics_endpoint(request: Request) -> Response:  # noqa: ARG001, RUF029
    """Metrics endpoint for monitoring (Prometheus, Grafana, Datadog).

    Returns Prometheus exposition format when ``INFRAHUB_MCP_PROMETHEUS_ENABLED=true``,
    otherwise returns JSON with request counts, error counts, cumulative latency,
    error stats from ErrorHandlingMiddleware, and cache statistics.
    """
    metrics = get_metrics()
    if metrics is None:
        return JSONResponse({"error": "metrics not configured"}, status_code=503)

    # Prometheus text format
    if _config.prometheus_enabled:
        return Response(
            content=metrics.prometheus_text(),
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    # JSON format with enriched data
    data = metrics.snapshot()

    # Include error stats from ErrorHandlingMiddleware
    error_mw = get_error_handling()
    if error_mw is not None:
        data["error_stats"] = error_mw.get_error_stats()

    # Include cache statistics if caching is enabled
    caching = get_caching_middleware()
    if caching is not None:
        try:
            cache_stats = caching.statistics()
            data["cache"] = cache_stats.model_dump(exclude_none=True)
        except Exception:
            logger.debug("Failed to retrieve cache statistics", exc_info=True)

    return JSONResponse(data)


@mcp.prompt()
def infrahub_agent() -> str:
    """System prompt for the Infrahub infrastructure agent."""
    access_mode = "read-only" if _config.read_only else "read and write"
    prompt = (
        f"You are an infrastructure specialist with {access_mode} access to "
        "Infrahub — a graph-based infrastructure data management platform.\n\n"
        "## Data formats\n\n"
        "Structured arrays (schema details, node attribute results) are encoded in\n"
        "**TOON** (Token-Oriented Object Notation) to reduce token usage.\n"
        "TOON declares field names once in a header, then lists rows of values.\n"
        "Treat TOON exactly like a table: the header is the column spec, each indented row is one record.\n\n"
        "## Schema discovery (always do this first)\n\n"
        "Read the ``infrahub://schema`` resource to discover available kinds before querying.\n"
        "If your client does not support MCP resources, call the ``get_schema`` tool instead —\n"
        "it provides the same data.\n\n"
        "| Resource | Tool equivalent | What it contains |\n"
        "|---|---|---|\n"
        "| `infrahub://schema` | `get_schema()` | All node kinds available in this instance |\n"
        "| `infrahub://schema/{kind}` | `get_schema(kind='...')` | Full schema + filter map for a specific kind |\n"
        "| `infrahub://graphql-schema` | *(none)* | Complete GraphQL SDL for advanced queries |\n"
        "| `infrahub://branches` | *(none)* | All branches, including your active session branch |\n\n"
        "Never guess kind names or filter keys — discover them first.\n\n"
        "## Available tools\n\n"
        "### Read\n"
        "- **`get_schema`** — discover available kinds and their attributes/filters. "
        "Use when resources are not available.\n"
        "- **`get_nodes`** — retrieve objects of a given kind, with optional filters. "
        "Pass `include_attributes=True` for full attribute data.\n"
        "- **`search_nodes`** — find nodes whose attribute values contain a piece of text.\n"
        "- **`query_graphql`** — execute a read-only GraphQL query.\n"
        '- **`find_paths`** — shortest path(s) between two nodes ("how are these connected?"). '
        "Requires Infrahub 1.10+.\n"
        "- **`find_reachable`** — nodes of given kinds reachable from a source "
        '("what\'s the blast radius?"). Requires Infrahub 1.10+.\n'
        "- **`get_session_info`** — get the name of your session branch, if you have one.\n"
        "- **`get_generators`** — list the generators, or the nodes that one generator can run for.\n"
        "- **`get_branch_diff`** — list the nodes added, updated or removed on a branch, "
        "compared with the default branch.\n"
        "- **`wait_for_task`** — wait until an Infrahub task ends, and return its result.\n"
        "- **`wait_for_proposed_change_checks`** — wait until Infrahub has run the checks of a proposed change, "
        "and return their result.\n\n"
        "When one of the last three tools returns `finished: false`, its result is not known yet: "
        "follow its `message`. Start the operation again only when the `message` says so.\n\n"
        'For "what is connected to X" or impact analysis, prefer `find_paths`/`find_reachable` '
        "over hand-built deep GraphQL queries."
    )

    if not _config.read_only:
        prompt += """

### Write
- **`node_upsert`** — create or update a node, with its attributes and relationships. Omit `id`/`hfid` to create; \
supply one to update. An update replaces the peer of a relationship of cardinality one, and adds peers to a \
relationship of cardinality many without removing the others.
- **`node_delete`** — delete a node by `id` or `hfid`.
- **`mutate_graphql`** — execute a GraphQL mutation, for example to remove a peer.
- **`run_generator`** — start a generator on your session branch, then call `wait_for_task` with the returned \
`task_id`. A generator also deletes the nodes that it created earlier and no longer creates.
- **`propose_changes`** — open a proposed change from your session branch to the default branch for human review.
- **`reset_session_branch`** — reset or switch your session branch: call with no arguments to start \
fresh (the next write creates a new branch), or pass a branch name to switch to it (created if it \
matches the configured pattern).

## Branch-per-session workflow

All writes are branch-isolated. On your first write, a session branch is
automatically created. The default branch is never modified directly.

If your session branch is merged or deleted, the next write automatically recovers
onto a fresh branch — you do not need to restart. Use `reset_session_branch` to
switch branches deliberately.

When changes are ready:

1. Call `get_branch_diff` to review them.
2. Call `propose_changes(title, description)` to open a proposed change for human review.
3. If the user wants you to continue after the merge and your client supports MCP events, subscribe now to \
`infrahub.proposed_change.merged` with the returned `id` as `proposed_change_id`. Then read the `state` of the \
proposed change once with `query_graphql`, because the subscription does not report an earlier merge.
4. Call `wait_for_proposed_change_checks` with this `id`, then tell the user whether the checks passed \
and why any of them failed.

## Safety rules

- Never modify the default branch directly.
- Never merge a proposed change, even when its checks passed: a human reviews it and merges it in Infrahub.
- Prefer `node_upsert` over raw GraphQL mutations to set attributes and relationships.
- Always confirm with the user before deleting nodes."""
    else:
        prompt += """

## Read-only mode

This server is running in **read-only mode**. Write operations (node creation,
updates, deletions, generator runs, and GraphQL mutations) are disabled. Only the
read tools are available."""

    return prompt


# Resources — consumed as context, not as tool calls
mcp.mount(schema_resources_mcp)
mcp.mount(branches_resources_mcp)

# Prompts — parameterized workflow guides
mcp.mount(prompts_mcp)

# Tools — read tools always available
mcp.mount(graphql_mcp)
mcp.mount(nodes_mcp)
mcp.mount(session_mcp)
mcp.mount(schema_tools_mcp)
mcp.mount(traversal_mcp)
mcp.mount(long_running_mcp)
mcp.mount(generators_mcp)

# Write tools — hidden in read-only mode
if not _config.read_only:
    mcp.mount(write_mcp)
    mcp.mount(generators_write_mcp)
else:
    # Also hides write prompts (make_infra_change) that would point at missing tools.
    mcp.disable(tags={"write"})


# ---------------------------------------------------------------------------
# Token passthrough — ASGI-level header extraction
# ---------------------------------------------------------------------------


class _CredentialsPassthroughASGI:
    """ASGI middleware that extracts caller credentials from an HTTP header.

    ``passthrough_credentials`` holds the recognised header shapes. Non-HTTP
    scopes (e.g. websocket lifespan) are passed through unchanged.
    """

    def __init__(self, app: "ASGIApp", *, header: str = "Authorization") -> None:
        self._app = app
        self._header = header.lower().encode("latin-1")

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:  # type: ignore[type-arg]
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        with passthrough_credentials(headers.get(self._header, b"").decode("latin-1")):
            await self._app(scope, receive, send)


_OAUTH_DISCOVERY_SEGMENTS = (
    "/.well-known/oauth-authorization-server",
    "/.well-known/oauth-protected-resource",
    "/.well-known/openid-configuration",
)


class _OAuthDiscoveryInterceptASGI:
    """ASGI middleware returning RFC 6749 JSON 404 for OAuth/OIDC discovery probes.

    MCP clients probe well-known paths for OAuth support even when the server
    doesn't use OIDC.  Without this, Starlette returns plain-text "Not Found"
    which clients fail to parse as JSON, causing ``SyntaxError`` messages.
    Only intercepts the specific OAuth/OIDC discovery endpoints (including
    path-suffixed variants like ``/mcp``) and ``/register``.
    """

    def __init__(self, app: "ASGIApp") -> None:
        self._app = app

    @staticmethod
    def _is_oauth_probe(path: str) -> bool:
        normalized = path.rstrip("/")
        if normalized == "/register":
            return True
        return any(segment in normalized for segment in _OAUTH_DISCOVERY_SEGMENTS)

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:  # type: ignore[type-arg]
        if scope["type"] == "http":
            path: str = scope.get("path", "")
            if self._is_oauth_probe(path):
                response = JSONResponse(
                    {"error": "invalid_request", "error_description": "OAuth is not enabled on this server."},
                    status_code=404,
                )
                await response(scope, receive, send)
                return
        await self._app(scope, receive, send)


def get_asgi_middleware() -> list[object]:
    """Return Starlette ASGI middleware for the current auth mode."""
    from starlette.middleware import Middleware as StarletteMiddleware  # noqa: PLC0415

    middlewares: list[object] = []
    if is_passthrough(_config.auth_mode):
        middlewares.append(StarletteMiddleware(_CredentialsPassthroughASGI, header=_config.token_passthrough_header))
    if _config.auth_mode != AUTH_MODE_OIDC:
        middlewares.append(StarletteMiddleware(_OAuthDiscoveryInterceptASGI))
    return middlewares
