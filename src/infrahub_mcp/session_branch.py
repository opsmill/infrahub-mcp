"""Session branch lifecycle: one module owns the per-caller session branch.

Each caller's writes go to its own session branch. This module keys the branch to
the caller, creates it on the first write, checks it before reuse, recovers when it
was merged or deleted, resets or switches it on request, and caches the instance's
default branch. The state lives in a ``SessionBranches`` object that the server
lifespan stores on ``AppContext``.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import string
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from itertools import islice
from typing import TYPE_CHECKING, Any

import httpx
from fastmcp.exceptions import ToolError
from infrahub_sdk.branch import BranchStatus
from infrahub_sdk.exceptions import BranchNotFoundError, GraphQLError, ServerNotReachableError

from infrahub_mcp.auth import get_caller_identity, get_user_from_token
from infrahub_mcp.connection import get_client
from infrahub_mcp.context import AppContext, get_app_context, runs_as_task
from infrahub_mcp.errors import explain_errors, raise_tool_error

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Awaitable, Callable

    from fastmcp import Context
    from infrahub_sdk.branch import BranchData

_FALLBACK_DEFAULT_BRANCH = "main"
_UNWRITABLE_STATUSES = frozenset({BranchStatus.MERGED, BranchStatus.DELETING})
_MAX_SESSION_ENTRIES = 1024
_PROCESS_SESSION_KEY = "process"
_READ_BRANCHES_HINT = "Check that your account can read the branches."


class SessionBranches:
    """State of each caller's session branch, plus the instance's default branch.

    The branch name and its lock are keyed by the string from ``_session_key``
    (authenticated caller and MCP session id, else the server process). The maps
    keep at most ``max_entries`` idle keys and drop the least recently used idle
    key first. Active keys may temporarily exceed the limit; their branches and
    locks stay until all holders and waiters finish. A reset or recovery for one
    key never disturbs another. The default branch is instance-wide.

    The methods are for this module's functions; other modules use the
    module-level functions. ``cached_count`` and ``lock_count`` are read-only
    diagnostics.
    """

    def __init__(self, max_entries: int = _MAX_SESSION_ENTRIES) -> None:
        self._max_entries = max_entries
        self._branches: OrderedDict[str, str] = OrderedDict()
        self._locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
        # Number of tasks holding or waiting for each key's lock; a key is absent when unused.
        self._lock_users: dict[str, int] = {}
        self._default_branch: str | None = None
        self._default_branch_lock = asyncio.Lock()
        # A new error for each lookup that could not connect; only its identity and address are used.
        self._last_unreachable: ServerNotReachableError | None = None

    @property
    def cached_count(self) -> int:
        """Number of keys that have a cached session branch."""
        return len(self._branches)

    @property
    def lock_count(self) -> int:
        """Number of per-key locks currently kept."""
        return len(self._locks)

    def get(self, key: str) -> str | None:
        """Return the branch stored for ``key`` and mark ``key`` as most recently used."""
        branch = self._branches.get(key)
        if branch is not None:
            self._branches.move_to_end(key)
        return branch

    def set(self, key: str, branch: str) -> None:
        """Store ``branch`` for ``key``, evicting only idle keys past the limit."""
        self._branches[key] = branch
        self._branches.move_to_end(key)
        self._trim_branches()

    def _trim_branches(self) -> None:
        """Drop the oldest idle branches when the cache exceeds its limit."""
        excess = len(self._branches) - self._max_entries
        if excess > 0:
            for unused_key in list(islice((k for k in self._branches if k not in self._lock_users), excess)):
                del self._branches[unused_key]

    def _trim_locks(self) -> None:
        """Drop the oldest idle locks when the cache exceeds its limit."""
        excess = len(self._locks) - self._max_entries
        if excess > 0:
            for unused_key in list(islice((k for k in self._locks if k not in self._lock_users), excess)):
                del self._locks[unused_key]

    def discard(self, key: str) -> None:
        """Forget the branch stored for ``key``, if any."""
        self._branches.pop(key, None)

    @asynccontextmanager
    async def lock(self, key: str) -> AsyncGenerator[None]:
        """Hold the per-key branch lock, creating it on first use.

        Each task that holds or waits for the lock is counted in ``_lock_users``.
        Only locks with no such task are dropped past ``max_entries``, oldest
        first. ``asyncio.Lock.locked()`` is not enough: it is ``False`` between a
        ``release()`` and the woken waiter resuming, and dropping the lock then would
        give a new task for the same key a second, unrelated lock.
        """
        # No await until ``async with lock``: the event loop runs this lookup, count and
        # trim without switching tasks, so no separate guard lock is needed.
        locks = self._locks
        users = self._lock_users
        lock = locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            locks[key] = lock
        locks.move_to_end(key)
        users[key] = users.get(key, 0) + 1
        self._trim_locks()
        try:
            async with lock:
                yield
        finally:
            remaining = users[key] - 1
            if remaining:
                users[key] = remaining
            else:
                del users[key]
                self._trim_branches()
                self._trim_locks()

    async def default_branch(self, lookup: Callable[[], Awaitable[str | None]]) -> str:
        """Return the cached default branch, calling ``lookup`` until it reports one.

        ``lookup`` returns ``None`` when Infrahub reports no default branch. The
        ``main`` fallback is then returned but not cached, so the next call looks
        the default branch up again. When a lookup cannot connect to Infrahub, the
        callers that waited for it fail too, so they do not wait for their own
        connection timeouts one after the other. A connection that is lost after
        it was established fails only its own caller.
        """
        unreachable_before_lock = self._last_unreachable
        async with self._default_branch_lock:
            if self._default_branch is None:
                if self._last_unreachable is not unreachable_before_lock:
                    msg = "The default branch is not known: another request could not connect to Infrahub."
                    raise ToolError(msg) from self._last_unreachable
                try:
                    self._default_branch = await lookup()
                except ServerNotReachableError as exc:
                    if isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
                        self._last_unreachable = ServerNotReachableError(address=exc.address)
                    raise
            return self._default_branch or _FALLBACK_DEFAULT_BRANCH


def _state(ctx: Context) -> tuple[AppContext, SessionBranches]:
    app_ctx = get_app_context(ctx)
    return app_ctx, app_ctx.session_branches


def _session_key(ctx: Context) -> str:
    """Return the key that keeps a caller's session branch between tool calls.

    From MCP protocol version 2026-07-28, every request gets a new session and
    connection object, so those objects cannot hold state between calls. The key
    is built from:

    - ``caller:<digest>``: the authenticated caller (OIDC principal, or the
      passthrough token or Basic credentials), when there is one.
    - ``session:<id>``: the MCP session id, only when the transport issued it
      (a stateful streamable-HTTP session, older protocol versions).
      The raw ``mcp-session-id`` header is not used: on the 2026-07-28 protocol
      and in stateless mode the transport does not validate it, so a client could
      send any value.

    The caller always comes first, so a session id sent by one caller can never
    address another caller's branch. With neither, the key is ``process``: one
    key for the server process. With stdio one process serves one client, so this
    is the client's session. Unauthenticated HTTP clients without a session id
    share this key.

    A background task has no request. Clients start one only on the 2026-07-28
    protocol, where the session id is always absent, so the key is the same as in
    the request that started the task.
    """
    if ctx.request_context is None and not runs_as_task(ctx):
        msg = "request_context must not be None"
        raise RuntimeError(msg)
    parts: list[str] = []
    identity = get_caller_identity()
    if identity is not None:
        parts.append(f"caller:{identity}")
    session_id = _validated_session_id(ctx)
    if session_id is not None:
        parts.append(f"session:{session_id}")
    return "|".join(parts) or _PROCESS_SESSION_KEY


def _validated_session_id(ctx: Context) -> str | None:
    """Return the MCP session id that the transport issued for this connection, or ``None``.

    The MCP SDK sets ``Connection.session_id`` only for a stateful streamable-HTTP
    session whose id the session manager generated. The manager checks that the
    request's credentials match the ones that created the session only when an MCP
    auth provider authenticated the request (``auth_mode=oidc``). In the passthrough
    modes it does not, so any caller can send another caller's session id;
    ``_session_key`` puts the caller identity first for that reason. The id is
    ``None`` for stdio, stateless HTTP and the 2026-07-28 protocol. The SDK exposes
    the connection on the session only as ``_connection`` (FastMCP reads it the
    same way).
    """
    session = getattr(ctx.request_context, "session", None)
    connection = getattr(session, "_connection", None)
    session_id = getattr(connection, "session_id", None)
    return session_id if isinstance(session_id, str) and session_id else None


def get_session_branch(ctx: Context) -> str | None:
    """Return the calling session's active branch, or ``None`` if none is set."""
    _, state = _state(ctx)
    return state.get(_session_key(ctx))


_BRANCH_CHARSET = re.compile(r"[A-Za-z0-9._/-]+")
# Placeholder classes exclude '/' so a {user}/unknown placeholder can't greedily
# span the literal path separators of the pattern (e.g. "mcp/{user}/work").
_PLACEHOLDER_PATTERNS = {
    "date": r"\d{8}",
    "hex": r"[0-9a-f]{8}",
    "user": r"[A-Za-z0-9._-]+?",
}
_DEFAULT_PLACEHOLDER_PATTERN = r"[A-Za-z0-9._-]+?"


def branch_name_conforms(name: str, pattern: str) -> bool:
    """Return True if ``name`` matches the configured ``branch_pattern`` convention.

    Literal segments of the pattern must match exactly; placeholders match the
    shape they generate ({date}=8 digits, {hex}=8 lowercase hex, {user}=branch-safe
    characters, non-greedy). A pattern with no placeholders requires an exact
    match. The name must also use only allowed branch characters.
    """
    if _BRANCH_CHARSET.fullmatch(name) is None:
        return False
    regex_parts: list[str] = []
    for literal, field_name, _spec, _conv in string.Formatter().parse(pattern):
        regex_parts.append(re.escape(literal))
        if field_name:
            regex_parts.append(_PLACEHOLDER_PATTERNS.get(field_name, _DEFAULT_PLACEHOLDER_PATTERN))
    return re.fullmatch("".join(regex_parts), name) is not None


def has_placeholders(pattern: str) -> bool:
    """Return True if the pattern contains supported placeholders."""
    return any(ph in pattern for ph in ("{date}", "{hex}", "{user}"))


def expand_branch_pattern(pattern: str, *, user_claim: str | None = None) -> str:
    """Expand placeholders in a branch naming pattern.

    Supported placeholders:
        {date} — current date as YYYYMMDD
        {hex}  — 8 random hex characters
        {user} — authenticated user from OIDC token, or 'anonymous'

    Args:
        pattern: Branch naming pattern with placeholders.
        user_claim: JWT claim to use for {user} resolution. When provided,
            attempts to read the OIDC token. When None, always uses 'anonymous'.
    """
    date = datetime.now(UTC).strftime("%Y%m%d")
    slug = secrets.token_hex(4)
    user = get_user_from_token(claim=user_claim) if user_claim is not None else "anonymous"
    return pattern.format(date=date, hex=slug, user=user)


def assert_writable_branch(branch: str, *, default_branch: str) -> None:
    """Reject writes targeting the Infrahub default branch.

    Session branches (``mcp/session-...``) and feature branches bypass this
    guard — only the instance's default branch (typically ``main``) is
    blocked. The default branch is resolved from the Infrahub server via
    ``client.branch.all()`` and cached by ``SessionBranches``.
    """
    if branch == default_branch:
        msg = (
            f"Writes to the default branch {branch!r} are not allowed. "
            "Use the auto-created session branch or a feature branch; "
            "open a proposed change with propose_changes, which a person merges."
        )
        raise ValueError(msg)


def _is_branch_conflict(exc: GraphQLError) -> bool:
    """Return True if the GraphQL error indicates a branch name conflict."""
    msg = str(exc).lower()
    return "already exists" in msg or "unique" in msg or "duplicate" in msg


async def _create_branch_with_pattern(app_ctx: AppContext, ctx: Context) -> str:
    """Create a session branch from a pattern with placeholders, retrying on collision."""
    client = get_client(ctx)
    pattern = app_ctx.config.branch_pattern
    max_retries = app_ctx.config.max_branch_retries
    user_claim = app_ctx.config.oidc_user_claim if app_ctx.config.auth_mode == "oidc" else None
    for attempt in range(max_retries):
        branch_name = expand_branch_pattern(pattern, user_claim=user_claim)
        await ctx.info(f"Auto-creating session branch: {branch_name}")
        try:
            await client.branch.create(
                branch_name=branch_name,
                sync_with_git=False,
                wait_until_completion=True,
            )
            return branch_name
        except GraphQLError as exc:
            if not _is_branch_conflict(exc) or attempt == max_retries - 1:
                msg = (
                    f"Failed to create branch '{branch_name}' after "
                    f"{attempt + 1} attempt(s) using pattern '{pattern}': {exc}. "
                    "Retry; if it persists, the Infrahub branch API may be unavailable."
                )
                raise ToolError(msg) from exc
            # Collision — retry with a new hex

    msg = (
        f"Failed to generate a unique branch name after {max_retries} attempts "
        f"using pattern '{pattern}'. Try a pattern with {{hex}} for uniqueness."
    )
    raise ToolError(msg)


async def _create_branch_fixed(app_ctx: AppContext, ctx: Context) -> str:
    """Create a session branch with a fixed name (no placeholders)."""
    client = get_client(ctx)
    branch_name = app_ctx.config.branch_pattern
    await ctx.info(f"Auto-creating session branch: {branch_name}")
    try:
        await client.branch.create(
            branch_name=branch_name,
            sync_with_git=False,
            wait_until_completion=True,
        )
    except GraphQLError as exc:
        if _is_branch_conflict(exc):
            msg = (
                f"Branch '{branch_name}' already exists (it may have been merged and is now "
                "read-only). A fixed branch pattern cannot recover onto a fresh branch. "
                "Use a branch pattern with {hex} or {date} placeholders so recovery can create "
                "a unique branch, or delete the existing branch first."
            )
            raise ToolError(msg) from exc
        await raise_tool_error(
            ctx,
            f"Failed to create branch {branch_name!r}: {exc}",
            "Check that the account can create a branch, and that INFRAHUB_MCP_BRANCH_PATTERN is a name that "
            "Infrahub accepts.",
        )
    return branch_name


async def _get_branch(ctx: Context, branch_name: str) -> BranchData:
    async with explain_errors(ctx, _READ_BRANCHES_HINT):
        return await get_client(ctx).branch.get(branch_name=branch_name)


async def get_default_branch(ctx: Context) -> str:
    """Return the Infrahub default branch name, lazily resolved via the SDK and cached.

    Queries ``client.branch.all()`` and picks the branch with ``is_default=True``.
    The name is cached on ``SessionBranches`` for the lifetime of the server process,
    so the round-trip happens once. When Infrahub reports no default branch, ``main``
    is returned and nothing is cached.
    """
    _, state = _state(ctx)

    async def lookup() -> str | None:
        async with explain_errors(ctx, _READ_BRANCHES_HINT):
            branches = await get_client(ctx).branch.all()
        return next((b.name for b in branches.values() if b.is_default), None)

    return await state.default_branch(lookup)


async def _stale_branch_reason(ctx: Context, branch_name: str) -> str | None:
    """Return why a cached branch can't be reused, or ``None`` if it is writable.

    A single ``branch.get()`` validates the branch against Infrahub:
    - missing (deleted, merged-then-pruned, dev reset) -> ``BranchNotFoundError``
    - status MERGED / DELETING -> still present but read-only / being removed

    A merged branch is **not** deleted in Infrahub — it stays present and
    read-only — so existence alone is insufficient; the status must be checked.
    """
    try:
        branch = await _get_branch(ctx, branch_name)
    except BranchNotFoundError:
        return "no longer exists on Infrahub"
    if branch.status in _UNWRITABLE_STATUSES:
        return f"is read-only (status {branch.status.value})"
    return None


async def _provision_session_branch(app_ctx: AppContext, ctx: Context) -> str:
    """Create a new session branch using the configured pattern."""
    if has_placeholders(app_ctx.config.branch_pattern):
        return await _create_branch_with_pattern(app_ctx, ctx)
    return await _create_branch_fixed(app_ctx, ctx)


async def resolve_session_branch(ctx: Context) -> str:
    """Return this session's branch, auto-creating it on the first write of the session.

    Scoped per caller (keyed by ``_session_key``). Uses the branch pattern
    from ``ServerConfig.branch_pattern``:
    - Patterns with placeholders ({date}, {hex}, {user}) are expanded.
      If creation fails due to a name conflict, a new {hex} is generated (up to max retries).
    - Fixed names (no placeholders) attempt a single creation.

    The cached branch is validated against Infrahub before reuse. If it has been
    deleted **or merged (now read-only)**, the cache is cleared and a fresh branch
    is provisioned automatically — the caller is warned, naming both the old and
    new branch — so writes recover without a server restart.
    """
    app_ctx, state = _state(ctx)
    key = _session_key(ctx)
    async with state.lock(key):
        current = state.get(key)
        stale_reason: str | None = None
        if current is not None:
            stale_reason = await _stale_branch_reason(ctx, current)
            if stale_reason is not None:
                state.discard(key)
        if current is None or stale_reason is not None:
            created = await _provision_session_branch(app_ctx, ctx)
            state.set(key, created)
            if stale_reason is not None:
                await ctx.warning(
                    f"Session branch {current!r} {stale_reason}; recovered onto a new branch {created!r}."
                )
            return created
        return current


async def _clear_if_session_branch_stale(ctx: Context) -> str | None:
    """Clear the calling session's branch if it is no longer writable; return the reason.

    The branch status is confirmed against Infrahub before anything is cleared —
    the write error text alone is ambiguous (a read-only *attribute* error also
    contains "read-only"). Returns ``"<branch> <reason>"`` when the cached branch
    was stale and has now been cleared, or ``None`` when it is still writable.
    """
    _, state = _state(ctx)
    key = _session_key(ctx)
    async with state.lock(key):
        branch = state.get(key)
        if branch is None:
            return None
        reason = await _stale_branch_reason(ctx, branch)
        if reason is None:
            return None
        state.discard(key)
        return f"{branch!r} {reason}"


_READ_ONLY_MARKERS = ("read-only", "read only", "has been merged")


def _is_read_only_error(exc: GraphQLError) -> bool:
    """Return True if a GraphQL error indicates the target branch is merged/read-only."""
    text = str(exc).lower()
    return any(marker in text for marker in _READ_ONLY_MARKERS)


async def recover_after_write_error(ctx: Context, exc: GraphQLError) -> None:
    """Recover from a session branch merged/deleted mid-write (FR-011).

    Only acts when the error *looks* branch-related (cheap pre-filter) **and**
    Infrahub confirms the session branch is no longer writable: it then clears the
    cached branch and raises a retryable error so the next write provisions a fresh
    one. The failed mutation is deliberately not replayed (an arbitrary mutation
    could partially apply). For any other error — including an unrelated read-only
    *attribute* error on a perfectly writable branch — it returns so the caller's
    normal error handling proceeds and the valid session branch is preserved.
    """
    if not _is_read_only_error(exc):
        return
    detail = await _clear_if_session_branch_stale(ctx)
    if detail is None:
        return
    await raise_tool_error(
        ctx=ctx,
        error=f"Session branch {detail}; it was cleared during the write.",
        remediation="Retry the operation — a fresh session branch will be created automatically.",
    )


@asynccontextmanager
async def explain_write_errors(
    ctx: Context, next_step: str | None = None, *, node_not_found: str | None = None
) -> AsyncGenerator[None]:
    """Do what ``explain_errors`` does, for a write on the session branch: see ``recover_after_write_error``."""
    try:
        yield
    except GraphQLError as exc:
        await recover_after_write_error(ctx, exc)
        async with explain_errors(ctx, next_step, node_not_found=node_not_found):
            raise


async def reset_or_switch_session_branch(ctx: Context, branch: str | None) -> dict[str, Any]:
    """Reset or switch the calling session's branch (backs the ``reset_session_branch`` tool).

    - ``branch is None``: clear the cached branch so the next write provisions a fresh one.
    - ``branch`` given: point this session at it. Rejects the default branch and
      read-only/merged branches. If the branch does not exist and the name conforms
      to ``branch_pattern``, it is created; otherwise an actionable error is raised.

    Affects only the calling key (see ``_session_key``). Conversations that share
    the key, such as two conversations of one caller without an MCP session, see
    the change too.
    """
    app_ctx, state = _state(ctx)
    key = _session_key(ctx)
    async with state.lock(key):
        previous = state.get(key)

        if branch is None:
            state.discard(key)
            await ctx.info(f"Session branch reset (was {previous!r}); next write will create a new one.")
            return {"session_branch": None, "previous_branch": previous, "created": False, "action": "reset"}

        default_branch = await get_default_branch(ctx)
        try:
            assert_writable_branch(branch, default_branch=default_branch)
        except ValueError as exc:
            await raise_tool_error(ctx=ctx, error=str(exc))

        created = False
        try:
            existing = await _get_branch(ctx, branch)
        except BranchNotFoundError:
            if not branch_name_conforms(branch, app_ctx.config.branch_pattern):
                await raise_tool_error(
                    ctx=ctx,
                    error=f"Branch {branch!r} does not exist and does not match the configured "
                    f"branch pattern {app_ctx.config.branch_pattern!r}.",
                    remediation="Read infrahub://branches for the names of the branches, use a name that matches the "
                    "pattern, or omit 'branch' to auto-create a session branch.",
                )
            await ctx.info(f"Creating branch {branch!r} (matches the configured pattern).")
            try:
                await get_client(ctx).branch.create(branch_name=branch, sync_with_git=False, wait_until_completion=True)
            except GraphQLError as exc:
                await raise_tool_error(
                    ctx=ctx,
                    error=f"Failed to create branch {branch!r}: {exc}",
                    remediation="Choose a different name, or omit 'branch' to auto-create a session branch.",
                )
            created = True
        else:
            # Resolve is_default on the actual branch — robust against case/alias
            # variants that a name-only compare in assert_writable_branch would miss.
            if existing.is_default:
                await raise_tool_error(
                    ctx=ctx,
                    error=f"Branch {branch!r} resolves to the instance default branch; writes to it are not allowed.",
                    remediation="Use the session branch or a feature branch, then open a proposed change with "
                    "propose_changes, which a person merges.",
                )
            if existing.status in _UNWRITABLE_STATUSES:
                await raise_tool_error(
                    ctx=ctx,
                    error=f"Branch {branch!r} is read-only (status {existing.status.value}); "
                    "cannot target it for writes.",
                    remediation="Choose a writable branch, or omit 'branch' to create a fresh session branch.",
                )

        state.set(key, branch)
        return {
            "session_branch": branch,
            "previous_branch": previous,
            "created": created,
            "action": "created" if created else "switched",
        }
