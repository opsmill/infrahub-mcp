"""Check which destination branch propose_changes uses when none is given."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.context import AppContext
from infrahub_mcp.session_branch import resolve_session_branch
from infrahub_mcp.tools.write import propose_changes
from tests.unit.conftest import make_app_context


def _client(default_branch: str | None) -> MagicMock:
    client = MagicMock()
    branches = {"dev": SimpleNamespace(name="dev", is_default=False)}
    if default_branch is not None:
        branches[default_branch] = SimpleNamespace(name=default_branch, is_default=True)
    client.branch.all = AsyncMock(return_value=branches)
    client.branch.create = AsyncMock()
    client.create = AsyncMock(return_value=MagicMock(id="pc-1", save=AsyncMock()))
    return client


def _ctx(app_ctx: AppContext) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = app_ctx
    ctx.request_context.session._connection.session_id = "s-1"  # noqa: SLF001
    ctx.request_context.request.headers = {}
    ctx.info = AsyncMock()
    ctx.warning = AsyncMock()
    ctx.error = AsyncMock()
    return ctx


async def _ctx_with_session_branch(client: MagicMock) -> MagicMock:
    app_ctx = make_app_context(client=client, config=ServerConfig(auth_mode="none"))
    ctx = _ctx(app_ctx)
    await resolve_session_branch(ctx)
    return ctx


async def test_default_destination_is_the_infrahub_default_branch() -> None:
    client = _client(default_branch="release")
    ctx = await _ctx_with_session_branch(client)

    result = await propose_changes(ctx=ctx, title="Add tags")

    assert result["destination_branch"] == "release"
    assert client.create.await_args.kwargs["destination_branch"] == {"value": "release"}


async def test_default_destination_falls_back_to_main() -> None:
    client = _client(default_branch=None)
    ctx = await _ctx_with_session_branch(client)

    result = await propose_changes(ctx=ctx, title="Add tags")

    assert result["destination_branch"] == "main"


async def test_explicit_destination_skips_the_lookup() -> None:
    client = _client(default_branch="release")
    ctx = await _ctx_with_session_branch(client)

    result = await propose_changes(ctx=ctx, title="Add tags", destination_branch="staging")

    assert result["destination_branch"] == "staging"
    client.branch.all.assert_not_awaited()
