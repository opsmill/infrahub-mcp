from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from functools import cache
from typing import Any
from unittest.mock import MagicMock

import httpx2
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from graphql import DocumentNode, ExecutionResult, GraphQLSchema, execute_sync, parse, validate
from starlette.middleware import Middleware

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.context import AppContext
from infrahub_mcp.server import _CredentialsPassthroughASGI
from infrahub_mcp.session_branch import SessionBranches


def make_app_context(client: Any = None, config: ServerConfig | None = None) -> AppContext:
    """Build an ``AppContext`` with fresh session-branch state, as the server lifespan does."""
    return AppContext(client=client, config=config or ServerConfig(), session_branches=SessionBranches())


@asynccontextmanager
async def serve_http(server: FastMCP, config: ServerConfig) -> AsyncGenerator[Callable[..., Client]]:
    """Run the server over HTTP in this process, and yield a function that builds a client with the given headers."""
    app = server.http_app(middleware=[Middleware(_CredentialsPassthroughASGI, header=config.token_passthrough_header)])

    def http_client(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
        **options: Any,
    ) -> httpx2.AsyncClient:
        transport = httpx2.ASGITransport(app=app)
        return httpx2.AsyncClient(transport=transport, headers=headers, timeout=timeout, auth=auth, **options)

    def connect(headers: dict[str, str], **options: Any) -> Client:
        transport = StreamableHttpTransport("http://127.0.0.1/mcp", headers=headers, httpx_client_factory=http_client)
        return Client(transport, **options)

    async with app.lifespan(app):
        yield connect


@cache
def _parse_document(schema: GraphQLSchema, document: str) -> DocumentNode:
    parsed = parse(document)
    if errors := validate(schema, parsed):
        raise errors[0]
    return parsed


def execute_document(
    schema: GraphQLSchema,
    document: str,
    resolvers: dict[str, Any],
    *,
    variables: dict[str, Any] | None = None,
    context: Any = None,
) -> ExecutionResult:
    """Execute a GraphQL document as ``graphql_sync`` does, but parse and validate it only once.

    These two steps take longer than the execution, and a tool that waits sends the same query many times.
    """
    return execute_sync(schema, _parse_document(schema, document), resolvers, context, variables)


def make_request_context(app_ctx: AppContext) -> MagicMock:
    """Build the ``Context`` of a tool call that runs in a request; each async method is an ``AsyncMock``."""
    ctx = MagicMock(spec=Context)
    ctx.request_context.lifespan_context = app_ctx
    ctx.request_context.session._connection.session_id = "s-1"  # noqa: SLF001
    return ctx


@pytest.fixture(autouse=True)
def _disable_dotenv_loading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable ``.env`` probing by default so a developer's repo-root ``.env`` never
    leaks into the test environment. Tests that exercise ``.env`` loading clear the
    environment themselves (``patch.dict(..., clear=True)``) and are unaffected.
    """
    monkeypatch.setenv("INFRAHUB_MCP_ENV_FILE", "")


@pytest.fixture
def locationsite_filters() -> dict[str, str]:
    return {
        "contact__value": "String",
        "address__value": "String",
        "city__value": "String",
        "name__value": "String",
        "description__value": "String",
        "devices__type__value": "String",
        "devices__name__value": "String",
        "devices__role__value": "String",
        "devices__description__value": "String",
        "devices__status__value": "String",
        "subscriber_of_groups__name__value": "String",
        "subscriber_of_groups__group_type__value": "String",
        "subscriber_of_groups__description__value": "String",
        "subscriber_of_groups__label__value": "String",
        "circuit_endpoints__description__value": "String",
        "profiles__profile_name__value": "String",
        "profiles__profile_priority__value": "Integer",
        "member_of_groups__name__value": "String",
        "member_of_groups__group_type__value": "String",
        "member_of_groups__description__value": "String",
        "member_of_groups__label__value": "String",
        "tags__description__value": "String",
        "tags__name__value": "String",
        "parent__name__value": "String",
        "parent__description__value": "String",
        "children__role__value": "String",
        "children__facility_id__value": "String",
        "children__serial_number__value": "String",
        "children__height__value": "String",
        "children__status__value": "String",
        "children__asset_tag__value": "String",
        "children__name__value": "String",
        "children__description__value": "String",
        "vlans__name__value": "String",
        "vlans__status__value": "String",
        "vlans__role__value": "String",
        "vlans__vlan_id__value": "Integer",
        "vlans__description__value": "String",
    }
