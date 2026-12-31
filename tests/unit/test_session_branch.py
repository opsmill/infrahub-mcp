"""Tests for the session branch module, through its interface.

The tests build an ``AppContext`` with ``make_app_context(client=FakeClient(...))``
and a fake ``Context``. In auth mode ``none`` the module reaches Infrahub only
through ``client.branch``, so the fake client is the only adapter. State is read
only through ``get_session_branch``, ``SessionBranches.cached_count`` and
``SessionBranches.lock_count``.
"""

from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest
from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken
from infrahub_sdk.branch import BranchStatus
from infrahub_sdk.exceptions import BranchNotFoundError, GraphQLError, ServerNotReachableError
from mcp.server.connection import Connection
from mcp.server.session import ServerSession

from infrahub_mcp.auth import get_caller_identity, reset_passthrough_token, set_passthrough_token
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.connection import get_default_branch
from infrahub_mcp.session_branch import (
    SessionBranches,
    assert_writable_branch,
    branch_name_conforms,
    explain_write_errors,
    get_session_branch,
    recover_after_write_error,
    reset_or_switch_session_branch,
    resolve_session_branch,
)
from infrahub_mcp.tools.session import get_session_info
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from infrahub_mcp.context import AppContext

_PATTERN = "mcp/session-{date}-{hex}"
_MAX_ENTRIES = 1024
_NO_SESSION = object()


def _branch(status: BranchStatus = BranchStatus.OPEN, *, is_default: bool = False) -> SimpleNamespace:
    return SimpleNamespace(status=status, is_default=is_default)


class FakeClient:
    """Stands in for ``InfrahubClient``: only ``client.branch`` is used by the module."""

    def __init__(self, *, default_branch: str = "main") -> None:
        self.branch = MagicMock()
        self.branch.get = AsyncMock(return_value=_branch())
        self.branch.create = AsyncMock()
        self.branch.all = AsyncMock(
            return_value={default_branch: SimpleNamespace(name=default_branch, is_default=True)}
        )


def _app_ctx(client: FakeClient | None = None, pattern: str = _PATTERN) -> AppContext:
    return make_app_context(
        client=client or FakeClient(),
        config=ServerConfig(auth_mode="none", branch_pattern=pattern),
    )


def _make_ctx(app_ctx: AppContext, session_id: object = None) -> MagicMock:
    """Create a fake Context.

    ``session_id=None`` gives the context its own transport-validated MCP session id;
    ``session_id=_NO_SESSION`` sends none, as the 2026-07-28 protocol does.
    """
    ctx = MagicMock()
    ctx.request_context.lifespan_context = app_ctx
    sid = uuid4().hex if session_id is None else (None if session_id is _NO_SESSION else session_id)
    ctx.request_context.session._connection.session_id = sid  # noqa: SLF001
    ctx.request_context.request.headers = {}
    ctx.info = AsyncMock()
    ctx.warning = AsyncMock()
    ctx.debug = AsyncMock()
    ctx.error = AsyncMock()
    return ctx


def _sessionless_ctx(app_ctx: AppContext) -> MagicMock:
    return _make_ctx(app_ctx, session_id=_NO_SESSION)


async def _seed(ctx: MagicMock, client: FakeClient, branch: str) -> None:
    """Point the session of ``ctx`` at ``branch`` through the interface, then forget the calls."""
    client.branch.get = AsyncMock(return_value=_branch())
    result = await reset_or_switch_session_branch(ctx, branch)
    assert result["session_branch"] == branch
    client.branch.get = AsyncMock()
    client.branch.create = AsyncMock()
    ctx.info.reset_mock()
    ctx.warning.reset_mock()


class TestResolveSessionBranch:
    async def test_returns_cached_branch_when_it_still_exists(self) -> None:
        """A still-writable cached branch is reused — no re-create."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)
        await _seed(ctx, client, "mcp/session-20260101-0000aaaa")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.OPEN))

        result = await resolve_session_branch(ctx)

        assert result == "mcp/session-20260101-0000aaaa"
        assert get_session_branch(ctx) == "mcp/session-20260101-0000aaaa"
        client.branch.create.assert_not_called()
        client.branch.get.assert_called_once_with(branch_name="mcp/session-20260101-0000aaaa")

    @pytest.mark.parametrize("status", [BranchStatus.OPEN, BranchStatus.NEED_REBASE])
    async def test_reuses_writable_statuses(self, status: BranchStatus) -> None:
        """OPEN and NEED_REBASE branches are writable and reused."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)
        await _seed(ctx, client, "mcp/session-20260101-0000bbbb")
        client.branch.get = AsyncMock(return_value=_branch(status))

        result = await resolve_session_branch(ctx)

        assert result == "mcp/session-20260101-0000bbbb"
        client.branch.create.assert_not_called()

    async def test_recreates_when_cached_branch_was_deleted(self) -> None:
        """A deleted cached branch (BranchNotFoundError) triggers creation of a new one."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)
        await _seed(ctx, client, "mcp/session-20260101-0000cccc")
        client.branch.get = AsyncMock(side_effect=BranchNotFoundError(identifier="mcp/session-20260101-0000cccc"))

        result = await resolve_session_branch(ctx)

        assert result != "mcp/session-20260101-0000cccc"
        assert result.startswith("mcp/session-")
        assert get_session_branch(ctx) == result
        client.branch.create.assert_called_once()
        ctx.warning.assert_awaited()

    @pytest.mark.parametrize("status", [BranchStatus.MERGED, BranchStatus.DELETING])
    async def test_recovers_when_cached_branch_unwritable(self, status: BranchStatus) -> None:
        """A merged/deleting cached branch (present but read-only) is recovered onto a new branch."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)
        await _seed(ctx, client, "mcp/session-20260101-0000dddd")
        client.branch.get = AsyncMock(return_value=_branch(status))

        result = await resolve_session_branch(ctx)

        assert result != "mcp/session-20260101-0000dddd"
        assert result.startswith("mcp/session-")
        assert get_session_branch(ctx) == result
        client.branch.create.assert_called_once()
        ctx.warning.assert_awaited_once()
        warning = ctx.warning.await_args.args[0]
        assert "'mcp/session-20260101-0000dddd'" in warning  # SC-005: old + new named
        assert repr(result) in warning

    async def test_creates_when_no_cached_branch(self) -> None:
        """First write of a session creates a new branch — no validation lookup."""
        client = FakeClient()
        client.branch.get = AsyncMock()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)

        result = await resolve_session_branch(ctx)

        assert result.startswith("mcp/session-")
        assert get_session_branch(ctx) == result
        client.branch.create.assert_called_once()
        client.branch.get.assert_not_called()

    async def test_recovery_isolated_per_session(self) -> None:
        """Recovery in one session does not touch another session's branch (FR-010 / SC-006)."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx_a = _make_ctx(app_ctx)
        ctx_b = _make_ctx(app_ctx)
        await _seed(ctx_a, client, "mcp/session-20260101-0000000a")
        await _seed(ctx_b, client, "mcp/session-20260101-0000000b")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.MERGED))

        await resolve_session_branch(ctx_a)

        # Session B is untouched by Session A's recovery.
        assert get_session_branch(ctx_b) == "mcp/session-20260101-0000000b"
        assert get_session_branch(ctx_a) != "mcp/session-20260101-0000000a"

    async def test_concurrent_first_writes_converge_on_one_branch(self) -> None:
        """Concurrent writes in one session create exactly one branch (FR-008)."""
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)

        first, second = await asyncio.gather(resolve_session_branch(ctx), resolve_session_branch(ctx))

        assert first == second
        client.branch.create.assert_called_once()


class TestSessionKey:
    """The key is checked through its effect: which contexts share a session branch."""

    async def test_uses_validated_session_id_when_present(self) -> None:
        app_ctx = _app_ctx()
        created = await resolve_session_branch(_make_ctx(app_ctx, session_id="abc"))

        assert get_session_branch(_make_ctx(app_ctx, session_id="abc")) == created
        assert get_session_branch(_make_ctx(app_ctx, session_id="xyz")) is None
        assert get_session_branch(_sessionless_ctx(app_ctx)) is None

    @pytest.mark.parametrize(
        ("protocol_version", "session_id"),
        [("2025-06-18", "abc"), ("2026-07-28", None)],
    )
    async def test_reads_session_id_from_real_sdk_session(self, protocol_version: str, session_id: str | None) -> None:
        """The key reads the session id where the MCP SDK stores it.

        The other tests mock ``session._connection.session_id``. This one builds the
        SDK's own objects, so a rename in the SDK fails here instead of silently
        moving every stateful session onto the shared ``process`` key.
        """
        app_ctx = _app_ctx()
        ctx = _make_ctx(app_ctx)
        connection = Connection(MagicMock(), protocol_version=protocol_version, session_id=session_id)
        ctx.request_context.session = ServerSession(MagicMock(), connection)

        created = await resolve_session_branch(ctx)

        same_key = _make_ctx(app_ctx, session_id=_NO_SESSION if session_id is None else session_id)
        assert get_session_branch(same_key) == created
        assert get_session_branch(_make_ctx(app_ctx, session_id="other-id")) is None

    async def test_ignores_unvalidated_session_id_header(self) -> None:
        """A raw ``mcp-session-id`` header is not part of the key.

        On the 2026-07-28 protocol and in stateless mode the transport does not
        validate the header, so a client could send random ids to fill the shared
        map and evict other callers' branches.
        """
        app_ctx = _app_ctx()
        ctx = _sessionless_ctx(app_ctx)
        ctx.request_context.request.headers = {"mcp-session-id": "attacker-chosen"}

        created = await resolve_session_branch(ctx)

        assert get_session_branch(_sessionless_ctx(app_ctx)) == created

    async def test_falls_back_to_process_key_without_session_or_credentials(self) -> None:
        app_ctx = _app_ctx()
        created = await resolve_session_branch(_sessionless_ctx(app_ctx))

        assert get_session_branch(_sessionless_ctx(app_ctx)) == created
        assert get_session_branch(_make_ctx(app_ctx)) is None

    async def test_uses_hashed_caller_identity_without_session_id(self) -> None:
        app_ctx = _app_ctx()
        reset_token = set_passthrough_token("secret-token-a")
        try:
            created = await resolve_session_branch(_sessionless_ctx(app_ctx))
            identity_a = get_caller_identity()
            assert get_session_branch(_sessionless_ctx(app_ctx)) == created
        finally:
            reset_passthrough_token(reset_token)
        reset_token = set_passthrough_token("secret-token-b")
        try:
            assert get_session_branch(_sessionless_ctx(app_ctx)) is None
        finally:
            reset_passthrough_token(reset_token)

        assert get_session_branch(_sessionless_ctx(app_ctx)) is None
        assert identity_a is not None
        assert "secret-token" not in identity_a

    async def test_session_id_cannot_cross_callers(self) -> None:
        """Two callers sending the same session id get different keys."""
        app_ctx = _app_ctx()
        reset_token = set_passthrough_token("secret-token-a")
        try:
            created = await resolve_session_branch(_make_ctx(app_ctx, session_id="shared"))
            assert get_session_branch(_make_ctx(app_ctx, session_id="shared")) == created
        finally:
            reset_passthrough_token(reset_token)
        reset_token = set_passthrough_token("secret-token-b")
        try:
            assert get_session_branch(_make_ctx(app_ctx, session_id="shared")) is None
        finally:
            reset_passthrough_token(reset_token)

    async def test_branch_survives_new_session_object_per_call(self) -> None:
        """Regression: a new session object on every call must still find the branch.

        From protocol 2026-07-28 each request gets a new session object, so keying on
        it made ``propose_changes`` fail with "No session branch exists yet".
        """
        app_ctx = _app_ctx()

        created = await resolve_session_branch(_sessionless_ctx(app_ctx))

        assert get_session_branch(_sessionless_ctx(app_ctx)) == created


def _access_token(value: str, claims: dict[str, str], *, subject: str | None = None) -> AccessToken:
    return AccessToken(token=value, client_id="app", scopes=[], subject=subject, claims=claims)


class TestCallerIdentity:
    @staticmethod
    def _identity(token: AccessToken) -> str | None:
        with patch("fastmcp.server.dependencies.get_access_token", return_value=token):
            return get_caller_identity()

    def test_oidc_identity_differs_per_subject(self) -> None:
        claims = {"iss": "https://idp.example"}
        user_a = _access_token("tok-a", {**claims, "sub": "alice"})
        user_b = _access_token("tok-b", {**claims, "sub": "bob"})

        assert self._identity(user_a) != self._identity(user_b)

    def test_oidc_identity_stable_across_tokens_of_one_subject(self) -> None:
        claims = {"iss": "https://idp.example", "sub": "alice"}
        first = _access_token("tok-1", claims)
        refreshed = _access_token("tok-2", claims)

        assert self._identity(first) == self._identity(refreshed)

    def test_oidc_identity_uses_token_subject_without_sub_claim(self) -> None:
        """A verifier that sets ``subject`` but no ``sub`` claim keeps one identity across refreshes."""
        claims = {"iss": "https://idp.example"}
        first = _access_token("tok-1", claims, subject="alice")
        refreshed = _access_token("tok-2", claims, subject="alice")
        from_claim = _access_token("tok-3", {**claims, "sub": "alice"})

        assert self._identity(first) == self._identity(refreshed) == self._identity(from_claim)

    def test_oidc_without_subject_uses_stable_user_claim(self) -> None:
        """Without ``sub``, a user claim keeps the identity across token refreshes."""
        claims = {"iss": "https://idp.example", "preferred_username": "alice"}
        first = self._identity(_access_token("tok-1", claims))
        refreshed = self._identity(_access_token("tok-2", claims))
        other = self._identity(_access_token("tok-3", {**claims, "preferred_username": "bob"}))

        assert first == refreshed
        assert first != other

    def test_oidc_tokens_without_user_claim_never_collide(self) -> None:
        """Without any user claim, client id and issuer are the same for every user: use the token."""
        claims = {"iss": "https://idp.example"}
        user_a = _access_token("tok-a", claims)
        user_b = _access_token("tok-b", claims)

        identity_a = self._identity(user_a)
        assert identity_a is not None
        assert identity_a != self._identity(user_b)
        assert "tok-a" not in identity_a


class TestSessionStateLifecycle:
    async def test_active_branch_survives_eviction_until_waiter_reuses_it(self) -> None:
        """An active key remains cached while another task waits for its lock."""
        state = SessionBranches(max_entries=1)

        async def waiting_reader() -> str | None:
            async with state.lock("key"):
                return state.get("key")

        async with AsyncExitStack() as holder:
            await holder.enter_async_context(state.lock("key"))
            state.set("key", "mcp/first")
            waiter = asyncio.create_task(waiting_reader())
            await asyncio.sleep(0)
            assert not waiter.done()

            async with state.lock("other"):
                state.set("other", "mcp/other")
                assert state.cached_count == 2
                assert state.get("key") == "mcp/first"

            assert state.cached_count == 1
            assert state.get("key") == "mcp/first"

        assert await waiter == "mcp/first"

    async def test_least_recently_used_entry_dropped_past_limit(self) -> None:
        """The branch map keeps at most 1024 keys (no unbounded growth)."""
        app_ctx = _app_ctx()
        contexts = [_make_ctx(app_ctx, session_id=f"s{index}") for index in range(_MAX_ENTRIES + 1)]

        for ctx in contexts:
            await resolve_session_branch(ctx)

        assert app_ctx.session_branches.cached_count == _MAX_ENTRIES
        assert get_session_branch(contexts[0]) is None
        assert get_session_branch(contexts[-1]) is not None

    async def test_reading_a_branch_keeps_its_key_from_eviction(self) -> None:
        """A key whose branch is read is the most recently used, so it is not dropped first."""
        app_ctx = _app_ctx()
        active = _sessionless_ctx(app_ctx)
        active_branch = await resolve_session_branch(active)
        others = [_make_ctx(app_ctx, session_id=f"s{index}") for index in range(_MAX_ENTRIES - 1)]
        for ctx in others:
            await resolve_session_branch(ctx)

        assert get_session_branch(active) == active_branch
        await resolve_session_branch(_make_ctx(app_ctx, session_id="new"))

        assert get_session_branch(active) == active_branch
        assert get_session_branch(others[0]) is None

    async def test_lock_trim_skips_locks_in_use(self) -> None:
        """Past the limit, unused locks are dropped even when the oldest lock is in use."""
        state = _app_ctx().session_branches

        async def acquire_busy() -> None:
            async with state.lock("busy"):
                pass

        async with state.lock("busy"):
            for index in range(_MAX_ENTRIES + 5):
                async with state.lock(f"session:{index}"):
                    pass

            assert state.lock_count == _MAX_ENTRIES
            # "busy" kept its lock: a second task for it has to wait.
            contender = asyncio.create_task(acquire_busy())
            for _ in range(3):
                await asyncio.sleep(0)
            assert not contender.done()
        await contender
        assert state.lock_count == _MAX_ENTRIES

    async def test_lock_trim_runs_after_active_keys_are_released(self) -> None:
        """A burst of active keys returns to the lock limit as they become idle."""
        state = SessionBranches(max_entries=2)

        async with state.lock("first"):
            async with state.lock("second"):
                async with state.lock("third"):
                    assert state.lock_count == 3
                assert state.lock_count == 2
            assert state.lock_count == 2
        assert state.lock_count == 2

    async def test_lock_with_waiters_is_not_dropped_after_release(self) -> None:
        """A lock whose waiter has not resumed yet stays in the map.

        ``asyncio.Lock.locked()`` is ``False`` between ``release()`` and the waiter
        resuming. Dropping the lock then would let a new task for the same key take
        a second lock and create a second branch.
        """
        state = _app_ctx().session_branches
        events: list[tuple[str, str]] = []

        async def use_key(name: str) -> None:
            async with state.lock("key"):
                events.append((name, "in"))
                for _ in range(3):
                    await asyncio.sleep(0)
                events.append((name, "out"))

        holder = AsyncExitStack()
        await holder.enter_async_context(state.lock("key"))
        waiter_task = asyncio.create_task(use_key("waiter"))
        try:
            await asyncio.sleep(0)
            # Fill the map so that "key" is the least recently used lock.
            for index in range(_MAX_ENTRIES - 1):
                async with state.lock(f"session:{index}"):
                    pass
            assert state.lock_count == _MAX_ENTRIES

            await holder.aclose()
            # The holder released the lock; the waiter has not resumed yet.
            assert not waiter_task.done()
            async with state.lock("other"):
                assert state.lock_count == _MAX_ENTRIES
            # A new task for "key" must queue behind the waiter on the same lock.
            third_task = asyncio.create_task(use_key("third"))
            await asyncio.gather(waiter_task, third_task)
        finally:
            await holder.aclose()
            await waiter_task

        assert events == [("waiter", "in"), ("waiter", "out"), ("third", "in"), ("third", "out")]


class TestBranchNameConforms:
    @pytest.mark.parametrize(
        ("name", "expected"),
        [
            ("mcp/session-20260604-ab12cd34", True),
            ("mcp/session-2026-ab12cd34", False),  # {date} wrong length
            ("mcp/session-20260604-ZZZZ", False),  # {hex} not 8 lowercase hex
            ("totally-random-name", False),  # no match
            ("mcp/session-20260604-ab12cd34/extra", False),  # trailing extra
        ],
    )
    def test_default_pattern(self, name: str, expected: bool) -> None:
        assert branch_name_conforms(name, "mcp/session-{date}-{hex}") is expected

    def test_fixed_pattern_requires_exact_match(self) -> None:
        assert branch_name_conforms("mybranch", "mybranch") is True
        assert branch_name_conforms("other", "mybranch") is False

    def test_user_placeholder_respects_separators(self) -> None:
        assert branch_name_conforms("mcp/alice/work", "mcp/{user}/work") is True
        assert branch_name_conforms("mcp/alice/nope", "mcp/{user}/work") is False
        # {user} must not span literal '/' separators (would otherwise over-match).
        assert branch_name_conforms("mcp/a/b/work", "mcp/{user}/work") is False

    def test_rejects_disallowed_characters(self) -> None:
        assert branch_name_conforms("mcp/session-20260604-ab12cd34 ", "mcp/session-{date}-{hex}") is False


class TestAssertWritableBranch:
    def test_rejects_default_branch(self) -> None:
        with pytest.raises(ValueError, match="default branch 'main'"):
            assert_writable_branch("main", default_branch="main")

    def test_allows_non_default_branch(self) -> None:
        assert_writable_branch("mcp/session-20260420-abcd", default_branch="main")
        assert_writable_branch("feature/x", default_branch="main")

    def test_respects_custom_default(self) -> None:
        with pytest.raises(ValueError, match="default branch 'release'"):
            assert_writable_branch("release", default_branch="release")
        assert_writable_branch("main", default_branch="release")


class TestGetDefaultBranch:
    async def test_looks_up_once_and_caches(self) -> None:
        client = FakeClient(default_branch="release")
        app_ctx = _app_ctx(client)

        assert await get_default_branch(_make_ctx(app_ctx)) == "release"
        assert await get_default_branch(_make_ctx(app_ctx)) == "release"
        client.branch.all.assert_awaited_once()

    async def test_falls_back_to_main(self) -> None:
        client = FakeClient()
        client.branch.all = AsyncMock(return_value={"dev": SimpleNamespace(name="dev", is_default=False)})

        assert await get_default_branch(_make_ctx(_app_ctx(client))) == "main"

    async def test_fallback_is_not_cached(self) -> None:
        client = FakeClient()
        client.branch.all = AsyncMock(return_value={"dev": SimpleNamespace(name="dev", is_default=False)})
        app_ctx = _app_ctx(client)

        assert await get_default_branch(_make_ctx(app_ctx)) == "main"
        client.branch.all = AsyncMock(return_value={"release": SimpleNamespace(name="release", is_default=True)})
        assert await get_default_branch(_make_ctx(app_ctx)) == "release"
        assert await get_default_branch(_make_ctx(app_ctx)) == "release"
        client.branch.all.assert_awaited_once()

    @pytest.mark.parametrize(
        ("cause", "lookups"),
        [
            pytest.param(httpx.ConnectTimeout("no answer"), 1, id="connection-not-established"),
            pytest.param(httpx.RemoteProtocolError("closed"), 2, id="connection-lost"),
        ],
    )
    async def test_callers_that_waited_for_a_failed_lookup(self, cause: Exception, lookups: int) -> None:
        """Only a connection that is not established fails the callers that waited: each of them would wait for it."""
        client = FakeClient(default_branch="release")
        answer = client.branch.all.return_value
        calls = 0

        async def fail_once() -> object:
            nonlocal calls
            calls += 1
            await asyncio.sleep(0)
            if calls == 1:
                raise ServerNotReachableError(address="http://infrahub") from cause
            return answer

        client.branch.all.side_effect = fail_once
        app_ctx = _app_ctx(client)

        first, *others = await asyncio.gather(
            *(get_default_branch(_make_ctx(app_ctx)) for _ in range(3)), return_exceptions=True
        )

        assert calls == lookups
        assert isinstance(first, ServerNotReachableError)
        if lookups == 1:
            assert all(isinstance(o, ToolError) and isinstance(o.__cause__, ServerNotReachableError) for o in others)
        else:
            assert others == ["release", "release"]
        assert await get_default_branch(_make_ctx(app_ctx)) == "release"


class TestResetSessionBranch:
    async def test_reset_no_arg_clears_entry(self) -> None:
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx = _make_ctx(app_ctx)
        await _seed(ctx, client, "mcp/session-x")

        result = await reset_or_switch_session_branch(ctx, None)

        assert result == {
            "session_branch": None,
            "previous_branch": "mcp/session-x",
            "created": False,
            "action": "reset",
        }
        assert get_session_branch(ctx) is None

    async def test_reset_no_arg_safe_when_empty(self) -> None:
        ctx = _make_ctx(_app_ctx())

        result = await reset_or_switch_session_branch(ctx, None)

        assert result["action"] == "reset"
        assert result["previous_branch"] is None

    async def test_switch_to_existing_writable(self) -> None:
        client = FakeClient()
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.OPEN))
        ctx = _make_ctx(_app_ctx(client))

        result = await reset_or_switch_session_branch(ctx, "mcp/session-existing")

        assert result == {
            "session_branch": "mcp/session-existing",
            "previous_branch": None,
            "created": False,
            "action": "switched",
        }
        assert get_session_branch(ctx) == "mcp/session-existing"
        client.branch.create.assert_not_called()

    async def test_create_on_conformant_missing(self) -> None:
        client = FakeClient()
        client.branch.get = AsyncMock(side_effect=BranchNotFoundError(identifier="x"))
        ctx = _make_ctx(_app_ctx(client))

        result = await reset_or_switch_session_branch(ctx, "mcp/session-20260101-deadbeef")

        assert result["action"] == "created"
        assert result["created"] is True
        assert result["session_branch"] == "mcp/session-20260101-deadbeef"
        client.branch.create.assert_called_once()

    async def test_error_on_nonconformant_missing(self) -> None:
        client = FakeClient()
        client.branch.get = AsyncMock(side_effect=BranchNotFoundError(identifier="x"))
        ctx = _make_ctx(_app_ctx(client))

        with pytest.raises(ToolError, match="omit"):
            await reset_or_switch_session_branch(ctx, "totally-random-name")

        client.branch.create.assert_not_called()

    async def test_reject_default_branch(self) -> None:
        ctx = _make_ctx(_app_ctx())

        with pytest.raises(ToolError, match="propose_changes"):
            await reset_or_switch_session_branch(ctx, "main")

    async def test_reject_merged_target(self) -> None:
        client = FakeClient()
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.MERGED))
        ctx = _make_ctx(_app_ctx(client))

        with pytest.raises(ToolError, match="read-only"):
            await reset_or_switch_session_branch(ctx, "mcp/session-merged")

    async def test_refused_session_branch_stays_the_session_branch(self) -> None:
        """``get_session_info`` still names the merged branch, without its status."""
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-merged")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.MERGED))

        with pytest.raises(ToolError, match=r"is read-only \(status MERGED\)"):
            await reset_or_switch_session_branch(ctx, "mcp/session-merged")

        assert (await get_session_info(ctx))["session_branch"] == "mcp/session-merged"

    async def test_reject_branch_resolving_to_default(self) -> None:
        """A target whose resolved branch is is_default is rejected even if the name differs."""
        client = FakeClient()
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.OPEN, is_default=True))
        ctx = _make_ctx(_app_ctx(client))

        with pytest.raises(ToolError, match="instance default branch"):
            await reset_or_switch_session_branch(ctx, "mcp/session-aliasmain")

    async def test_switch_isolated_per_session(self) -> None:
        client = FakeClient()
        app_ctx = _app_ctx(client)
        ctx_a = _make_ctx(app_ctx)
        ctx_b = _make_ctx(app_ctx)
        await _seed(ctx_b, client, "mcp/session-B")

        result = await reset_or_switch_session_branch(ctx_a, None)

        assert result["action"] == "reset"
        assert get_session_branch(ctx_b) == "mcp/session-B"


class TestRecoverAfterWriteError:
    async def test_merged_branch_confirmed_then_cleared_and_raises(self) -> None:
        """Read-only error + Infrahub confirms MERGED → clear the branch and raise retryable."""
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-merged")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.MERGED))
        exc = GraphQLError(errors=[{"message": "Branch 'mcp/session-merged' has been merged and is read-only"}])

        with pytest.raises(ToolError) as raised:
            await recover_after_write_error(ctx, exc)

        assert str(raised.value) == (
            "Session branch 'mcp/session-merged' is read-only (status MERGED); it was cleared during the write."
            "\n\nRemediation: Retry the operation — a fresh session branch will be created automatically."
        )
        assert get_session_branch(ctx) is None

    async def test_read_only_attribute_error_does_not_clear(self) -> None:
        """FR-011 false-positive guard: 'read-only' attribute error on a writable branch must NOT clear it."""
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-ok")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.OPEN))  # branch is actually fine
        exc = GraphQLError(errors=[{"message": "Attribute 'name' is read-only and cannot be updated"}])

        await recover_after_write_error(ctx, exc)  # must NOT raise

        assert get_session_branch(ctx) == "mcp/session-ok"
        client.branch.get.assert_awaited_once_with(branch_name="mcp/session-ok")

    async def test_non_read_only_error_is_noop(self) -> None:
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-ok")
        exc = GraphQLError(errors=[{"message": "some unrelated validation failure"}])

        await recover_after_write_error(ctx, exc)  # returns without raising

        assert get_session_branch(ctx) == "mcp/session-ok"
        client.branch.get.assert_not_called()  # cheap pre-filter short-circuits, no round-trip


class TestExplainWriteErrors:
    async def test_merged_session_branch_leads_to_a_new_one(self) -> None:
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-merged")
        client.branch.get = AsyncMock(return_value=_branch(BranchStatus.MERGED))

        with pytest.raises(ToolError, match="a fresh session branch will be created automatically"):
            async with explain_write_errors(ctx, "Check the data."):
                raise GraphQLError(errors=[], message="Branch 'mcp/session-merged' has been merged")

        assert get_session_branch(ctx) is None

    async def test_other_error_of_infrahub_gets_the_next_step_of_the_tool(self) -> None:
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-ok")

        with pytest.raises(ToolError) as raised:
            async with explain_write_errors(ctx, "Check the data."):
                raise GraphQLError(errors=[], message="The name is mandatory")

        assert str(raised.value) == "The name is mandatory\n\nRemediation: Check the data."
        assert get_session_branch(ctx) == "mcp/session-ok"

    async def test_error_of_the_session_branch_check_keeps_its_own_next_step(self) -> None:
        client = FakeClient()
        ctx = _make_ctx(_app_ctx(client))
        await _seed(ctx, client, "mcp/session-ok")
        client.branch.get = AsyncMock(side_effect=GraphQLError(errors=[], message="The database failed"))

        with pytest.raises(ToolError) as raised:
            async with explain_write_errors(ctx, "Check the data."):
                raise GraphQLError(errors=[], message="The attribute is read-only")

        assert str(raised.value) == (
            "The database failed\n\nRemediation: Check that your account can read the branches."
        )


class TestErrorsOfTheBranchRequests:
    async def test_refused_list_of_the_branches(self) -> None:
        client = FakeClient()
        client.branch.all = AsyncMock(side_effect=GraphQLError(errors=[], message="Permission denied"))

        with pytest.raises(ToolError) as raised:
            await get_default_branch(_make_ctx(_app_ctx(client)))

        assert str(raised.value) == "Permission denied\n\nRemediation: Check that your account can read the branches."

    async def test_fixed_name_that_infrahub_refuses_leads_to_the_setting(self) -> None:
        client = FakeClient()
        client.branch.create = AsyncMock(side_effect=GraphQLError(errors=[], message="Branch name is not valid"))

        with pytest.raises(ToolError) as raised:
            await resolve_session_branch(_make_ctx(_app_ctx(client, pattern="my work")))

        assert str(raised.value) == (
            "Failed to create branch 'my work': Branch name is not valid\n\n"
            "Remediation: Check that the account can create a branch, and that INFRAHUB_MCP_BRANCH_PATTERN is a name "
            "that Infrahub accepts."
        )

    async def test_unknown_branch_that_the_server_does_not_create_leads_to_the_names(self) -> None:
        client = FakeClient()
        client.branch.get = AsyncMock(side_effect=BranchNotFoundError(identifier="typo"))

        with pytest.raises(ToolError, match=r"'typo' does not exist .*\n\nRemediation: Read infrahub://branches"):
            await reset_or_switch_session_branch(_make_ctx(_app_ctx(client)), "typo")

        client.branch.create.assert_not_awaited()
