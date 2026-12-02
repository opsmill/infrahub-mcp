"""Hash-validated schema cache for the Infrahub MCP server.

In passthrough auth modes (``token-passthrough`` / ``basic-passthrough``)
``get_client(ctx)`` builds a fresh ``InfrahubClient`` per request, which
discards the SDK's per-client schema cache. Without an extra layer, every
schema-touching request would refetch ``/api/schema``.

This module provides a process-wide cache stored on ``AppContext`` keyed
by branch name. The cache is correctness-preserving via the upstream
schema hash returned from ``GET /api/schema/summary``:

- A short skip-window (``schema_cache_ttl``) lets bursts of requests
  serve from cache without any upstream call.
- Past the skip-window, the helper fetches the cheap ``/summary`` payload
  and compares ``main`` against the cached ``BranchSchema.hash``. Match
  extends the cache; differ triggers a full refetch.
- A read also primes the SDK's per-client cache of the ``InfrahubClient``
  it was handed via ``client.schema.set_cache(...)``, so that client's
  subsequent ``client.schema.*`` calls inside the same request hit the SDK
  cache. The public helpers take the caller's client for that reason: a
  tool that goes on to query data through the SDK passes its own, because
  in passthrough modes a client the helper built for itself would be
  primed and then dropped on return, while the tool's own client — built a
  moment earlier by the same ``get_client(ctx)`` — still held an empty SDK
  cache and refetched ``/api/schema`` on its first ``client.filters``.
- In the passthrough modes a hit is not free for every caller. The
  credential belongs to the caller and ``get_client`` only checks that one
  is present, so a hot entry is served without an upstream call only to a
  client whose SDK cache already holds the branch — which a per-request
  passthrough client acquires only through a validated probe or fetch
  earlier in the same request. An unprimed passthrough client probes
  ``/summary`` with its own credential first: a whole tool call costs one
  probe, and a rejected token raises ``AuthenticationError`` to that caller
  alone. That probe runs *outside* the branch's cache lock whenever there
  is a warm, unbroken entry to compare against, so concurrent callers on
  one branch probe simultaneously rather than one after another; only the
  shared work — a cold fetch, or the refetch a hash difference triggers —
  is single-flighted under the lock. A probe that cannot be answered from
  the entry alone falls back to the lock path. Such a caller is never
  handed stale schema either: inside the
  failure throttle, or when its own probe fails transiently, the read fails
  closed with the schema-unavailable error. During an outage passthrough
  reads therefore fail as they did before this cache existed, while the
  shared-credential modes (``none``, ``oidc``), whose lifespan client the
  server itself validated, keep serving stale within the breaker thresholds.
- Transient revalidation/refetch failures serve stale + emit a WARN log;
  configurable circuit-break thresholds bound how long stale data may be
  served before reads fail closed: a run of consecutive failed probes, or a
  failure streak that has lasted ``schema_cache_max_staleness_seconds``.
  The streak is timed from its *first* failed probe, not from the last
  success, so idle time with no failed probe never counts: a branch nobody
  read for an hour is served stale on its first transient blip like any
  other, rather than failing closed on it. A broken entry is not terminal:
  reads retry revalidation so the cache recovers on its own once Infrahub
  is healthy again.
- Upstream probes are throttled to one per ``min(schema_cache_ttl, 30 s)``
  per branch from the first failure onward, whatever the breaker state:
  reads that land inside that window serve the stale entry (or, once the
  breaker has tripped, fail fast) instead of queueing on the branch's cache
  lock behind their own upstream timeout. A failed *cold* fetch is remembered
  the same way, so an empty cache during an outage costs one upstream
  timeout per window rather than one per request, and a marker is dropped
  once its window has elapsed so the branch names an outage walks through
  do not accumulate.
- The cache holds at most ``schema_cache_max_branches`` branches (64 by
  default, ``0`` disables the bound) and evicts the least recently used one
  past that. Branch names are caller input and the default ``branch_pattern``
  mints one per session, so without a bound a long-lived server keeps one
  full ``BranchSchema`` for every session it ever served. An
  eviction costs only a cold fetch on that branch's next read; a branch with
  a fetch in flight is never the victim. This reverses ADR 0010's rejection
  of eviction (see :func:`_evict_lru`).
- A rejected credential (HTTP 401/403, or the SDK's ``AuthenticationError``)
  is not a transient failure. In passthrough modes the credential belongs
  to the caller, so it says nothing about upstream health: the read raises
  ``AuthenticationError`` to that caller — it is not served the stale
  entry — and leaves the entry, its failure counter, the breaker and the
  cold-failure marker untouched, so other callers keep being served and
  the next one probes with its own credential.
- A 404 from ``/api/schema/summary`` means the endpoint is not available
  (an older server, or a proxy that does not forward it), not that the
  branch is gone and not that upstream is failing. It counts no failure:
  under the branch lock the probe is replaced by a full ``/api/schema``
  fetch, whose hash is compared with the cached one, so reads keep working
  and the breaker heals even though ``/summary`` never answers. Each read
  past the skip-window then costs one full fetch instead of one probe.
- A kind absent from the cached ``BranchSchema`` forces one revalidation
  regardless of the skip-window, so a kind added upstream is found before
  the window elapses. Forced probes are debounced to one per
  ``_FORCED_REVALIDATE_DEBOUNCE_SECONDS`` per branch — any attempt counts,
  successful or failed — and honour the failure throttle above, so a tool
  call resolving several unknown kinds, or a burst of misses queued behind
  one probe, costs one ``/summary`` round-trip rather than one per kind.
- The GraphQL SDL (``GET /schema.graphql``) is not fetched with the
  structured schema. Its only reader, ``infrahub://graphql-schema``, fills
  it lazily under a separate per-branch lock, so a slow or failing SDL
  endpoint never holds up the structured-schema tools, and branches nobody
  reads the SDL of never store one. A failed fill fails that resource alone
  and is throttled like any other probe: further SDL reads inside
  ``min(schema_cache_ttl, 30 s)`` fail fast without contacting upstream. A
  rejected credential on that fill is caller-scoped like everywhere else:
  the SDL is fetched through ``client._get`` with ``raise_for_status()``,
  the same shape as the ``/summary`` probe, so a 401/403 answered by
  ``/schema.graphql`` itself is classified and never arms the throttle.

See ``specs/archive/20260504-203256-schema-cache/`` for the full design.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import httpx
from fastmcp.exceptions import ToolError
from infrahub_sdk.exceptions import AuthenticationError, BranchNotFoundError, SchemaNotFoundError

from infrahub_mcp.constants import AUTH_MODE_BASIC_PASSTHROUGH, AUTH_MODE_TOKEN_PASSTHROUGH
from infrahub_mcp.utils import AppContext, get_app_ctx, get_default_branch, resolve_client

if TYPE_CHECKING:
    from contextlib import AbstractAsyncContextManager
    from typing import Any, NoReturn

    from fastmcp import Context
    from infrahub_sdk.client import InfrahubClient
    from infrahub_sdk.schema import BranchSchema, MainSchemaTypesAPI

    from infrahub_mcp.config import ServerConfig

logger = logging.getLogger("infrahub_mcp.schema_cache")


@dataclass(frozen=True, slots=True)
class CachedSchemaEntry:
    """Immutable per-branch cache snapshot.

    Storing each cache value as an immutable dataclass means readers can
    pull the entry from the dict without holding a lock — under the GIL
    a single dict assignment is atomic, so a reader either sees the old
    entry or the new one, never a torn intermediate.

    An entry lives until something removes it: a ``/summary`` probe
    reporting the branch gone, or :func:`_evict_lru` reclaiming the least
    recently used branch once the cache is over
    ``schema_cache_max_branches``. Neither is a correctness event — the next
    read of that branch cold-fetches it — so nothing here may be treated as
    permanent for the process lifetime.
    """

    branch: str
    schema: BranchSchema
    schema_hash: str
    """The ``main`` schema hash a ``/summary`` probe is compared against.

    ``schema.hash`` as ``/api/schema`` returned it, when the payload carried
    one. A cold entry whose payload omitted the hash (the SDK then defaults
    it to ``""``) stores ``""`` on purpose and mismatches its first probe;
    the hash-diff refetch that follows stores the hash that probe reported,
    which was taken *before* its fetch. See :func:`_cold_fetch_under_lock`
    for why the cold path does not probe ``/summary`` for the hash itself.
    """
    graphql_sdl: str | None
    """Raw GraphQL SDL for the branch, or ``None`` until something reads it.

    The SDL has a single reader, :func:`get_cached_graphql_sdl`, which fills
    it lazily (:func:`_fill_graphql_sdl`). A fetch or refetch of ``schema``
    therefore stores ``None`` here instead of downloading the SDL that most
    branches are never asked for. ``schema`` itself is never optional — every
    structured-schema tool depends on it.
    """
    fetched_at_monotonic: float
    """Monotonic time of the last *successful* fetch or revalidation.

    Drives the skip-window only. The staleness threshold is not measured
    from here — see ``failing_since_monotonic``.
    """
    consecutive_failures: int = 0
    last_attempt_monotonic: float = 0.0
    """Monotonic time of the last upstream *attempt*, successful or not.

    Distinct from ``fetched_at_monotonic`` (last *success*, which drives the
    skip-window) and from ``failing_since_monotonic`` (first failure of the
    current streak, which drives the staleness threshold). Together with
    ``consecutive_failures`` this field throttles probes after a failure,
    whether or not the breaker has tripped: while the last attempt failed
    less than ``min(schema_cache_ttl, 30 s)`` ago, reads serve the stale
    entry (breaker not tripped) or fail fast (breaker tripped) instead of
    each queueing on the branch's cache lock behind its own upstream
    timeout. On its
    own it also debounces the revalidations a kind miss forces (see
    :data:`_FORCED_REVALIDATE_DEBOUNCE_SECONDS`).
    """
    failing_since_monotonic: float | None = None
    """Monotonic time of the first failed probe of the current streak, or ``None`` outside one.

    This is the timestamp ``schema_cache_max_staleness_seconds`` is measured
    from: the threshold bounds how long a branch is served stale *during a
    failure streak*. :func:`_note_failure` sets it when a failure lands on
    an entry with no streak in progress and carries it forward on every
    later failure; every success — hash match, hash-diff refetch, cold
    fetch — builds an entry with it back to ``None``. Measuring from
    ``fetched_at_monotonic`` instead would count idle time: a branch nobody
    read for longer than the threshold was already "past" it when the next
    read arrived, so one transient blip on that read's probe failed it
    closed at ``consecutive_failures == 1`` where serving stale was the
    documented behaviour. ``None`` rather than ``0.0`` for the same reason
    as ``graphql_sdl_last_failure_monotonic``, and so an entry carrying a
    failure count but no streak start is never read as failing since boot.
    """
    circuit_break_recorded: bool = False
    """Whether the current broken streak has already been counted.

    Keeps the ``circuit_break`` metric at one event per streak rather than
    one per blocked read. Any successful fetch or revalidation builds a
    fresh entry with this back to ``False``, so a later trip is counted
    again.
    """
    graphql_sdl_last_failure_monotonic: float | None = None
    """Monotonic time of the last failed lazy SDL fill, or ``None`` if none failed.

    Set only by :func:`_fill_graphql_sdl` and consulted only there: while it
    is less than ``min(schema_cache_ttl, 30 s)`` old, further
    ``infrahub://graphql-schema`` reads fail fast instead of each paying an
    upstream timeout under the branch's cache lock. It lives on the entry
    rather than
    in a side table because it describes *this* entry's missing SDL: a
    successful fill sets ``graphql_sdl`` and makes it moot, and a hash-diff
    refetch or an eviction builds a fresh entry that drops it, so nothing has
    to clear it. ``None`` rather than ``0.0`` so a monotonic clock that is
    still near zero at boot cannot read as a failure moments ago. Structured-
    schema readers never look at it.
    """


# Status codes ``/api/schema/summary`` answers for a branch that no longer
# exists. Infrahub raises ``BranchNotFoundError`` (``HTTP_CODE = 400``) from
# the endpoint's branch dependency, and the SDK maps 400 from ``/api/schema``
# to ``BranchNotFoundError`` too. 404 is not included: Infrahub uses it for a
# missing resource, so a 404 here means the endpoint itself is missing (a
# proxy that does not forward it, an older server). Treating that as "branch
# gone" would drop every entry, ``main`` included, on each probe; see
# ``_PROBE_UNSUPPORTED_STATUS_CODES`` for what a 404 does instead.
_BRANCH_GONE_STATUS_CODES: frozenset[int] = frozenset({httpx.codes.BAD_REQUEST})

# Status codes that mean ``/api/schema/summary`` is not available at all, so
# the hash probe cannot be made. Counting them as transient failures tripped
# the breaker, and only a successful ``/summary`` probe resets it, so schema
# reads failed until a restart while ``/api/schema`` was healthy. A probe that
# answers one of these is replaced by a full ``/api/schema`` fetch instead
# (:func:`_refetch_under_lock`), whose hash is compared with the cached one.
_PROBE_UNSUPPORTED_STATUS_CODES: frozenset[int] = frozenset({httpx.codes.NOT_FOUND})


class _BranchGoneError(Exception):
    """Raised by ``_fetch_summary_hash`` when ``/summary`` answers 400 for the branch."""


class _ProbeUnsupportedError(Exception):
    """Raised by ``_fetch_summary_hash`` when ``/summary`` answers 404: the endpoint is not available."""


# Status codes that mean Infrahub rejected the *caller's* credential rather
# than failing the request: 401 (missing or invalid token) and 403 (token
# lacks the permission). The same pair ``InfrahubClient.execute_graphql``
# maps to ``AuthenticationError``.
_AUTH_STATUS_CODES: frozenset[int] = frozenset({httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN})


def _is_auth_error(exc: BaseException) -> bool:
    """Return True when *exc* means Infrahub rejected the caller's credential.

    In passthrough auth modes the credential belongs to the caller, so a
    401/403 is a property of that caller's request, not of upstream health,
    and must not be counted like a transient failure. Two shapes reach this
    module from the SDK (``infrahub_sdk`` 1.22.2):

    - ``httpx.HTTPStatusError`` whose ``response.status_code`` is 401 or
      403. ``InfrahubClient._get`` never raises on status:
      ``_default_request_method`` (``client.py``) maps only
      ``httpx.NetworkError`` and ``httpx.ReadTimeout`` to
      ``ServerNotReachableError`` / ``ServerNotResponsiveError`` and returns
      the response, and the ``@handle_relogin`` wrapper on ``_get`` only
      retries a 401 whose body says ``Expired Signature``. The status
      therefore surfaces from ``response.raise_for_status()`` — ours in
      :func:`_fetch_summary_hash` for ``/api/schema/summary`` and in
      :func:`_fetch_graphql_sdl` for ``/schema.graphql``, the SDK's in
      ``InfrahubSchemaBase._parse_schema_response`` (``schema/__init__.py``)
      for ``/api/schema`` behind ``client.schema._fetch``. With
      username/password credentials (``basic-passthrough``) ``_get`` first
      awaits ``login()``, which raises the same type when
      ``POST /api/auth/login`` rejects the password.
    - ``infrahub_sdk.exceptions.AuthenticationError``, which
      ``login(refresh=True)`` raises when ``POST /api/auth/refresh`` answers
      anything but 401, and which ``execute_graphql`` maps 401/403 to — not
      on this module's path, but the type the rest of the server already
      surfaces for a rejected credential (``InfrahubConnectionMiddleware``).

    Both shapes reach :func:`_fill_graphql_sdl` too: :func:`_fetch_graphql_sdl`
    goes through the same ``client._get`` and calls ``raise_for_status()``
    itself, so a refused ``login()`` or refresh on the way to
    ``/schema.graphql`` and a 401/403 answered by ``/schema.graphql`` itself
    (``token-passthrough``, where ``login()`` returns early) are both
    classified here. The SDK's ``get_graphql_schema`` is deliberately not
    used: it folds every non-200 into a bare ``ValueError`` that cannot be
    typed, which is what used to leave an SDL-only rejection transient.
    """
    if isinstance(exc, AuthenticationError):
        return True
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _AUTH_STATUS_CODES


def _raise_auth_error(exc: Exception, *, branch: str) -> NoReturn:
    """Surface a rejected credential to the caller as ``AuthenticationError``.

    Normalises the ``httpx.HTTPStatusError`` shape to the SDK's public
    exception so a bad token fails a schema read the same way it fails a
    GraphQL query — ``InfrahubConnectionMiddleware`` turns it into the
    "check your credentials" MCP error — instead of leaking a raw
    ``HTTPStatusError``; :func:`_revalidate_under_lock` normalises a gone
    branch to ``BranchNotFoundError`` for the same reason. Nothing about the
    entry, its counters, the breaker or the cold-failure marker is touched:
    this caller's credential was rejected, other callers are unaffected.
    The log line carries the status and the exception's repr, which names
    the URL and status only — the credential travels in request headers and
    is part of neither.
    """
    status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    logger.warning("schema_cache_auth_error branch=%s status=%s exception=%r", branch, status, exc)
    if isinstance(exc, AuthenticationError):
        raise exc
    msg = f"Infrahub answered HTTP {status} for the schema of branch {branch!r}"
    raise AuthenticationError(msg) from exc


def _now() -> float:
    return time.monotonic()


def _is_circuit_broken(
    entry: CachedSchemaEntry,
    *,
    max_consecutive_failures: int,
    max_staleness_seconds: int,
    now: float,
) -> bool:
    """Return True when *entry* has crossed either circuit-break threshold.

    The consecutive-failures threshold counts failed probes. The staleness
    threshold times the current failure streak from its first failed probe
    (``failing_since_monotonic``), not from the last success: an entry with
    no streak in progress is never broken by staleness however long ago it
    was last fetched, because idle time says nothing about upstream health.
    A threshold of 0 disables that clause.
    """
    if max_consecutive_failures and entry.consecutive_failures >= max_consecutive_failures:
        return True
    if not max_staleness_seconds or entry.failing_since_monotonic is None:
        return False
    return (now - entry.failing_since_monotonic) >= max_staleness_seconds


def _within_window(since_monotonic: float, *, window_seconds: float, now: float) -> bool:
    """Return True when *since_monotonic* is less than *window_seconds* ago.

    The one time-window primitive behind every window in this module. A
    *window_seconds* of 0 or less disables the window: the answer is always
    False, so the caller's window never applies.
    """
    if window_seconds <= 0:
        return False
    return (now - since_monotonic) < window_seconds


def _is_within_skip_window(entry: CachedSchemaEntry, *, skip_window_seconds: int, now: float) -> bool:
    return _within_window(entry.fetched_at_monotonic, window_seconds=skip_window_seconds, now=now)


def _is_retry_throttled(last_attempt_monotonic: float, *, throttle_seconds: int, now: float) -> bool:
    """Return True when an upstream attempt happened less than *throttle_seconds* ago.

    Callers consult this after a *failed* attempt, whatever the breaker
    state, so a failing branch costs one upstream timeout per window rather
    than one per request: before the breaker trips the read serves the
    stale entry, after it trips the read fails fast, and on a cold cache the
    read fails fast too. A ``throttle_seconds`` of 0 disables the throttle.
    """
    return _within_window(last_attempt_monotonic, window_seconds=throttle_seconds, now=now)


_MAX_RECOVERY_PROBE_SECONDS = 30
"""Upper bound, in seconds, on the per-branch probe-throttle window.

The window is ``min(schema_cache_ttl, _MAX_RECOVERY_PROBE_SECONDS)`` and
applies after any failed upstream attempt — a failed revalidation probe or a
failed cold fetch — whether or not the breaker has tripped. Throttling by the
skip-window alone would tie recovery latency to a freshness knob: an operator
raising ``schema_cache_ttl`` to an hour to cut upstream load would also leave
a failing branch serving stale (or, once tripped, rejecting reads) for an
hour after Infrahub came back, which defeats the self-healing breaker.
Clamping bounds worst-case recovery at half a minute whatever the TTL, and
one probe per 30 s is negligible load even through a sustained outage —
probes are single-flight under the branch's cache lock. ``schema_cache_ttl =
0`` still
disables the throttle entirely.
"""


def _recovery_probe_seconds(config: ServerConfig) -> int:
    """Return the probe-throttle window applied after a failed upstream attempt."""
    return min(config.schema_cache_ttl, _MAX_RECOVERY_PROBE_SECONDS)


_FORCED_REVALIDATE_DEBOUNCE_SECONDS = 2
"""Debounce, in seconds, on the revalidations a kind miss forces.

:func:`get_cached_kind` bypasses the skip-window when a kind is absent from
the cached ``BranchSchema``, so a kind added upstream is found before the
window elapses. Undebounced, every miss paid a ``/summary`` round-trip under
the branch's cache lock even when the previous miss had just proved the cache
current. Misses are rare — ``BranchSchema.nodes`` already folds nodes,
generics, profiles and templates together, so a cached kind's relationship
peers are present — but they cluster: an agent retrying a mistyped kind,
``schema.py`` gathering ``get_cached_kind`` over peers and ``tools/nodes.py``
looping over them when a peer really is unknown, or concurrent misses queued
behind one probe. Two seconds coalesces one call's fan-out and a short retry
burst while staying far below the skip-window, so the case the forced probe
exists for still works: a miss more than 2 s after the previous attempt
probes, and a kind added upstream is found then. The value is deliberately
independent of ``schema_cache_ttl`` — with the skip-window off, the
``get_cached_branch_schema`` read that precedes every miss has itself just
probed, which makes the forced probe redundant anyway. Any attempt arms the
debounce; a failed one also arms the longer failure throttle, which forced
reads honour as well.
"""


def _is_forced_probe_debounced(entry: CachedSchemaEntry, *, now: float) -> bool:
    """Return True when any upstream attempt for *entry* landed inside the forced-revalidation debounce."""
    return _within_window(entry.last_attempt_monotonic, window_seconds=_FORCED_REVALIDATE_DEBOUNCE_SECONDS, now=now)


def _branch_lock(app_ctx: AppContext, branch: str) -> AbstractAsyncContextManager[None]:
    """Hold *branch*'s structured-schema lock for the block.

    :func:`_ensure_entry` holds it across the upstream fetch or probe, so the
    full fetch of a branch is single-flight. Different branches use different
    locks, and the lazy SDL fill uses a separate one
    (``AppContext._schema_sdl_locks``), so neither another branch's fetch nor
    a slow ``/schema.graphql`` holds up this branch's structured reads. The
    lock exists only while a task holds or waits for it
    (:class:`~infrahub_mcp.keyed_locks.KeyedLocks`), so branch names, which
    are caller input, leave nothing behind.
    """
    return app_ctx._schema_cache_locks.hold(branch)  # noqa: SLF001


def _touch(app_ctx: AppContext, branch: str) -> None:
    """Mark *branch* as the most recently used entry, if it is still cached.

    Called wherever an entry is *served* as well as wherever one is written,
    so a branch that stays hot without being rewritten — every read inside
    its skip-window — is not the one :func:`_evict_lru` picks. A missing key
    is not an error: the entry may have been evicted, or dropped by a
    branch-gone probe, between the lookup that produced it and this call.
    """
    if branch in app_ctx.schema_cache:
        app_ctx.schema_cache.move_to_end(branch)


def _evict_lru(app_ctx: AppContext, *, keep: str | None = None) -> None:
    """Evict least-recently-used entries until the cache is within its bound.

    ``ServerConfig.schema_cache_max_branches`` caps how many branches the
    process-wide cache holds; ``0`` disables the cap. The bound exists
    because branch names are caller input and the default ``branch_pattern``
    mints one per session: without it a long-lived server accumulates one
    full ``BranchSchema`` — plus that branch's SDL — for every session it
    ever served, since the only other way out of the cache is a 400
    from ``/summary``, which requires the abandoned branch to be read again.

    A branch someone currently holds or waits on the lock for is never the
    victim: that task is in the middle of a fetch and is about to write the
    entry back, so evicting it would only make the write re-grow the map.
    Neither is *keep*, the entry the caller has just stored. If every
    remaining branch is protected — pathological, and only reachable with a
    cap far below the concurrency — the cache is left over its bound for now
    rather than the caller being blocked; the next store tries again.

    Evicting goes through :func:`_drop_entry`, which also drops the shared
    lifespan client's SDK-cache copy of the branch.
    """
    cap = app_ctx.config.schema_cache_max_branches
    if not cap:
        return
    locks = app_ctx._schema_cache_locks  # noqa: SLF001
    while len(app_ctx.schema_cache) > cap:
        victim = next(
            (branch for branch in app_ctx.schema_cache if branch != keep and not locks.in_use(branch)),
            None,
        )
        if victim is None:
            return
        _drop_entry(app_ctx, victim)
        logger.debug("schema_cache_evicted branch=%s max_branches=%d", victim, cap)


def _drop_entry(app_ctx: AppContext, branch: str) -> None:
    """Remove *branch* from the cache and from everything that would outlive its entry.

    The one removal path for an entry — LRU eviction and a branch-gone answer
    alike — and safe against a concurrent removal: ``pop`` rather than
    ``del``, because :func:`_validate_caller_outside_lock` removes a
    branch-gone entry without the branch lock, so a lock holder probing the
    same branch can find it already gone.

    It also drops the shared lifespan client's SDK-cache copy. In the
    shared-client modes :func:`_install_into_client` primes
    ``app_ctx.client.schema.cache`` with every branch served, and nothing
    else ever removes one, so the ``BranchSchema`` an eviction releases here
    would stay referenced there and ``schema_cache_max_branches`` would bound
    nothing. In the passthrough modes there is no lifespan client and
    per-request clients die with their request.
    """
    app_ctx.schema_cache.pop(branch, None)
    if app_ctx.client is not None:
        app_ctx.client.schema.cache.pop(branch, None)


def _sweep_cold_failures(app_ctx: AppContext, *, now: float) -> None:
    """Drop cold-failure markers that have aged out of the probe-throttle window.

    A marker past its window already fails nothing fast — every reader of
    ``AppContext.schema_cache_cold_failures`` goes through
    :func:`_raise_if_cold_fetch_throttled`, which ignores it — so it is dead
    weight, and the branch name is caller input: through an outage, a client
    walking distinct branch names would otherwise leave one marker per name
    for the life of the process. Swept from the one place that grows the
    map, immediately before a new marker is recorded. Cold failures are rare
    enough that the linear scan costs nothing.
    """
    window = _recovery_probe_seconds(app_ctx.config)
    expired = [
        branch
        for branch, failed_at in app_ctx.schema_cache_cold_failures.items()
        if not _is_retry_throttled(failed_at, throttle_seconds=window, now=now)
    ]
    for branch in expired:
        del app_ctx.schema_cache_cold_failures[branch]


def _store_entry(app_ctx: AppContext, entry: CachedSchemaEntry) -> None:
    """Store *entry* as its branch's cache value, then enforce the cache bound.

    The one write path into ``AppContext.schema_cache``. Every writer goes
    through here so that recency ordering and the bound cannot be bypassed
    by a new call site: a plain assignment to an existing key leaves an
    ``OrderedDict`` entry where it was, which would let a branch rewritten
    on every read still age out as least recently used.
    """
    app_ctx.schema_cache[entry.branch] = entry
    app_ctx.schema_cache.move_to_end(entry.branch)
    _evict_lru(app_ctx, keep=entry.branch)


async def _resolve_branch(ctx: Context, branch: str | None) -> str:
    """Return the resolved branch name, mapping ``None``/empty to the default branch."""
    if branch:
        return branch
    return await get_default_branch(ctx)


async def _branch_get(client: InfrahubClient, path: str, branch: str) -> httpx.Response:
    """``GET`` *path* on *client*'s address for *branch*, returning the raw response.

    The query string is built with ``urlencode``, mirroring the SDK's
    ``client.schema._fetch``. Infrahub allows ``#``, ``&``, ``+``, ``%`` and
    ``/`` in branch names; interpolated raw, ``#`` drops the query as a
    fragment and ``&`` splits it, so the request would answer for the default
    branch and its payload be paired with this branch's cache entry.

    No status handling happens here: each caller decides what its endpoint's
    non-200 answers mean.
    """
    url = f"{client.address}{path}?{urlencode([('branch', branch)])}"
    return await client._get(url=url)  # noqa: SLF001  # pylint: disable=protected-access


async def _fetch_summary_hash(client: InfrahubClient, branch: str) -> str:
    """Return the current ``main`` schema hash from ``GET /api/schema/summary``.

    Raises :class:`_BranchGoneError` on HTTP 400 (see
    :data:`_BRANCH_GONE_STATUS_CODES`) so the caller can evict the cache
    entry, and :class:`_ProbeUnsupportedError` on HTTP 404 (see
    :data:`_PROBE_UNSUPPORTED_STATUS_CODES`) so the caller can fall back to a
    full fetch. Other HTTP errors propagate.

    The Infrahub SDK does not yet expose a public wrapper for this
    endpoint; the request goes through :func:`_branch_get`, the same shape as
    :func:`_fetch_graphql_sdl` for ``/schema.graphql``.
    TODO: swap for ``client.schema.summary()`` once the upstream SDK PR
    lands.
    """
    response = await _branch_get(client, "/api/schema/summary", branch)
    if response.status_code in _BRANCH_GONE_STATUS_CODES:
        raise _BranchGoneError(branch)
    if response.status_code in _PROBE_UNSUPPORTED_STATUS_CODES:
        raise _ProbeUnsupportedError(branch)
    response.raise_for_status()
    payload: dict[str, Any] = response.json()
    main_hash = payload.get("main")
    if not main_hash:
        msg = f"/api/schema/summary did not return 'main' hash for branch {branch!r}"
        raise RuntimeError(msg)
    return str(main_hash)


async def _fetch_graphql_sdl(client: InfrahubClient, branch: str) -> str:
    """Fetch the raw GraphQL SDL for *branch* via ``GET /schema.graphql``.

    The SDL is branch-specific and is cached alongside the structured
    ``BranchSchema`` for the same branch, so the branch must be threaded
    through — otherwise a non-default branch's schema would be paired with
    the default branch's SDL.

    The request goes through :func:`_branch_get` rather than the SDK's
    ``client.schema.get_graphql_schema(branch=...)`` for two reasons. The SDK
    interpolates the branch into the query string raw (``?branch={branch}``),
    which mispairs branches exactly as :func:`_branch_get` describes — here
    that would store the default branch's SDL as this branch's. And the SDK
    folds every non-200 into a bare ``ValueError``; ``raise_for_status()``
    surfaces it as ``httpx.HTTPStatusError`` instead, so a 401/403 answered
    by this endpoint is caller-scoped through :func:`_is_auth_error` like
    every other probe in this module. A branch-gone 400 is not special
    here: the lazy fill treats any non-auth error as transient. The body is returned
    as the SDK would return it.
    """
    response = await _branch_get(client, "/schema.graphql", branch)
    response.raise_for_status()
    return response.text


async def _full_fetch(client: InfrahubClient, branch: str) -> BranchSchema:
    """Fetch the full ``BranchSchema`` for *branch*.

    The GraphQL SDL is not fetched here. It has one reader
    (``infrahub://graphql-schema``), so :func:`get_cached_graphql_sdl` fills
    it lazily, and a cold fetch or a refetch after a hash change costs one
    round-trip instead of two.

    The SDK's public ``client.schema.fetch()`` returns only the kinds dict,
    not the ``BranchSchema`` that carries the schema hash the revalidation
    compares, so this uses the inner ``client.schema._fetch()``.
    TODO: swap for a public SDK accessor when one lands.
    """
    branch_schema: BranchSchema = await client.schema._fetch(branch=branch)  # noqa: SLF001  # pylint: disable=protected-access
    return branch_schema


def _record_circuit_break(metrics: Any, branch: str, threshold: str, failing_for_seconds: float) -> None:
    """Record a circuit-break *transition* (entry newly crossed a threshold).

    Called once per transition, not once per blocked read, so the counter
    measures how often the breaker tripped rather than how many requests it
    rejected. ``failing_for_seconds`` is the duration of the failure streak
    that tripped it — the quantity the staleness threshold measures — not
    the age of the data since the last success, which would include idle
    time the breaker deliberately ignores.
    """
    if metrics is not None:
        metrics.record_schema_cache_event("circuit_break")
    logger.error(
        "schema_cache_circuit_break branch=%s threshold=%s failing_for_seconds=%.1f",
        branch,
        threshold,
        failing_for_seconds,
    )


def _breach_threshold_name(entry: CachedSchemaEntry, *, max_failures: int) -> str:
    return "consecutive_failures" if max_failures and entry.consecutive_failures >= max_failures else "max_staleness"


def _note_failure(
    *,
    app_ctx: AppContext,
    entry: CachedSchemaEntry,
    metrics: Any,
    now: float,
) -> CachedSchemaEntry:
    """Store a failure-incremented copy of *entry* and report a fresh break.

    Returns the stored entry. A failure landing on an entry with no streak
    in progress starts one: ``failing_since_monotonic`` is stamped *now* and
    the staleness threshold counts from there; a failure inside a streak
    carries the stamp forward. Emits the ``circuit_break`` metric/log at
    most once per broken streak — the first failed probe that leaves the
    entry broken — so the counter measures trips rather than rejected
    reads. A rejected credential never reaches here: both callers route it
    through :func:`_raise_auth_error` first, so one caller's bad token
    cannot move the counter or trip the breaker for everyone.
    """
    config = app_ctx.config
    max_failures = config.schema_cache_max_consecutive_failures
    max_staleness = config.schema_cache_max_staleness_seconds

    failing_since = now if entry.failing_since_monotonic is None else entry.failing_since_monotonic
    new_entry = replace(
        entry,
        consecutive_failures=entry.consecutive_failures + 1,
        last_attempt_monotonic=now,
        failing_since_monotonic=failing_since,
    )
    if metrics is not None:
        metrics.record_schema_cache_event("revalidate_failure")

    broken = _is_circuit_broken(
        new_entry,
        max_consecutive_failures=max_failures,
        max_staleness_seconds=max_staleness,
        now=now,
    )
    if broken and not new_entry.circuit_break_recorded:
        new_entry = replace(new_entry, circuit_break_recorded=True)
        _record_circuit_break(
            metrics,
            entry.branch,
            _breach_threshold_name(new_entry, max_failures=max_failures),
            now - failing_since,
        )
    _store_entry(app_ctx, new_entry)
    return new_entry


def _entry_after_await(app_ctx: AppContext, entry: CachedSchemaEntry) -> CachedSchemaEntry:
    """Return *entry*'s branch entry as it is now, for a lock holder updating it after an upstream call.

    The lock holder read *entry* before awaiting, but
    :func:`_validate_caller_outside_lock` writes without the branch lock: it
    may have stored a hash-match refresh of the same snapshot meanwhile, or
    dropped the entry on a branch-gone answer. Updating the pre-await copy
    would overwrite the first and put the second back, so updates start from
    the current entry, and a dropped one raises the branch-gone answer that
    removed it. Eviction never removes a branch whose lock is held, so a
    missing entry here always means that answer.
    """
    current = app_ctx.schema_cache.get(entry.branch)
    if current is None:
        logger.warning("schema_cache_branch_gone branch=%s", entry.branch)
        raise BranchNotFoundError(identifier=entry.branch)
    return current


def _store_hash_match(app_ctx: AppContext, entry: CachedSchemaEntry, metrics: Any) -> CachedSchemaEntry:
    """Store *entry* refreshed after a ``/summary`` probe matched its hash, and return the stored copy.

    The cache is current: the skip-window restarts and any failure streak ends.
    """
    now = _now()
    refreshed = replace(
        entry,
        fetched_at_monotonic=now,
        consecutive_failures=0,
        last_attempt_monotonic=now,
        failing_since_monotonic=None,
        circuit_break_recorded=False,
    )
    _store_entry(app_ctx, refreshed)
    if metrics is not None:
        metrics.record_schema_cache_event("hash_match")
    return refreshed


def _note_transient_failure(
    exc: Exception,
    *,
    app_ctx: AppContext,
    entry: CachedSchemaEntry,
    metrics: Any,
    event: str,
) -> CachedSchemaEntry:
    """Handle an upstream failure that landed on an existing *entry*. Caller holds the branch lock.

    A rejected credential is not an upstream-health signal: it is raised to
    this caller through :func:`_raise_auth_error` with *entry* untouched.
    Anything else is transient — counted by :func:`_note_failure` on the
    branch's current entry (see :func:`_entry_after_await`), logged as
    *event* and returned as the failure-incremented entry for the caller to
    serve stale.
    """
    if _is_auth_error(exc):
        _raise_auth_error(exc, branch=entry.branch)
    entry = _entry_after_await(app_ctx, entry)
    new_entry = _note_failure(app_ctx=app_ctx, entry=entry, metrics=metrics, now=_now())
    logger.warning(
        "%s branch=%s exception=%r",
        event,
        entry.branch,
        exc,
    )
    return new_entry


async def _cold_fetch_under_lock(
    *,
    app_ctx: AppContext,
    client: InfrahubClient,
    branch: str,
) -> CachedSchemaEntry:
    """Cold-fetch path: no entry exists for *branch*. Caller holds *branch*'s lock.

    A failed structured-schema fetch is remembered in
    ``AppContext.schema_cache_cold_failures`` so reads landing inside the
    probe-throttle window fail fast instead of each paying an upstream
    timeout under the lock (see :func:`_raise_if_cold_fetch_throttled`); the
    failure itself still propagates unchanged to the caller. Recording a
    marker first sweeps the ones whose window has elapsed
    (:func:`_sweep_cold_failures`), which bounds that map to the branches
    that failed inside the window rather than every branch name an outage
    was asked for.
    ``BranchNotFoundError`` is not remembered: an unknown branch is a fast,
    caller-specific answer rather than an upstream-health signal, and it
    must keep surfacing as ``BranchNotFoundError``. Nor is a rejected
    credential (:func:`_is_auth_error`): it is this caller's problem, so it
    surfaces as ``AuthenticationError`` and the next caller probes with its
    own credential instead of being failed fast by the marker. Every other
    failure — network, timeout, other 4xx, 5xx — is treated uniformly,
    matching the revalidation path (ADR 0010). The SDL is not part of
    this fetch (see :func:`_full_fetch`), so an SDL failure never arms the
    marker.

    ``/api/schema`` may omit the schema hash (the SDK then reports
    ``BranchSchema.hash == ""``). Such an entry is stored with ``""`` on
    purpose, and the cold path makes no ``/summary`` call to fill it in: a
    hash fetched *after* the content would pair a newer hash with older
    content whenever the schema changed in between, and every later probe
    would then hash-match, leaving that change invisible until the next
    unrelated one. The API offers no consistent snapshot of both, so the
    empty hash instead mismatches the first probe past the skip-window and
    the refetch in :func:`_revalidate_under_lock` stores the probe's hash —
    taken *before* its fetch, so the stored hash is never newer than the
    content and the next probe detects any change. The degenerate case
    costs exactly one extra full refetch, and the pairing is self-correcting.
    """
    try:
        branch_schema = await _full_fetch(client, branch)
    except BranchNotFoundError:
        raise
    except Exception as exc:
        if _is_auth_error(exc):
            _raise_auth_error(exc, branch=branch)
        failed_at = _now()
        _sweep_cold_failures(app_ctx, now=failed_at)
        app_ctx.schema_cache_cold_failures[branch] = failed_at
        logger.warning(
            "schema_cache_cold_fetch_failure branch=%s exception=%r",
            branch,
            exc,
        )
        raise
    now = _now()
    entry = CachedSchemaEntry(
        branch=branch,
        schema=branch_schema,
        # "" on purpose when the payload carried no hash. Probing /summary here
        # would run *after* the fetch and could pair a newer hash with older
        # content, hiding that change from every later probe. The first
        # past-window probe mismatches "" and the refetch stores its own
        # pre-fetch hash instead (see _revalidate_under_lock).
        schema_hash=branch_schema.hash or "",
        graphql_sdl=None,
        fetched_at_monotonic=now,
        consecutive_failures=0,
        last_attempt_monotonic=now,
    )
    _store_entry(app_ctx, entry)
    app_ctx.schema_cache_cold_failures.pop(branch, None)
    return entry


async def _revalidate_under_lock(
    *,
    app_ctx: AppContext,
    client: InfrahubClient,
    entry: CachedSchemaEntry,
    metrics: Any,
) -> CachedSchemaEntry:
    """Revalidate an existing cache entry. Caller holds the entry's branch lock.

    On hash match: refresh the entry's ``fetched_at_monotonic``, zero its
    ``consecutive_failures`` and clear ``failing_since_monotonic`` (cache is
    current; any failure streak is over).

    On hash differ: full refetch and replace the entry. The new entry's
    SDL is ``None`` until :func:`get_cached_graphql_sdl` fills it.

    On 400 from ``/summary`` (branch gone): evict the entry and
    raise the public :class:`~infrahub_sdk.exceptions.BranchNotFoundError`.
    The private ``_BranchGoneError`` never escapes this module, so a deleted
    branch fails the same way here as it does on a cold cache miss — where
    the SDK itself raises ``BranchNotFoundError`` from ``/api/schema``. A
    ``BranchNotFoundError`` from the hash-diff refetch (the branch deleted
    between the probe and the refetch) is handled the same way.

    On 404 from ``/summary`` (the endpoint is not available, see
    :data:`_PROBE_UNSUPPORTED_STATUS_CODES`): no failure is counted; a full
    ``/api/schema`` fetch replaces the probe and its hash is compared with
    the cached one (:func:`_refetch_under_lock`).

    On a rejected credential (:func:`_is_auth_error`) from either call:
    raise ``AuthenticationError`` to this caller and leave the entry exactly
    as it was — no failure counted, no attempt stamped, breaker unchanged.
    The caller asked upstream with a credential upstream rejected, so it is
    not handed the stale schema either; the entry stays servable for other
    callers, and the next one probes with its own credential.

    On any other failure (transient): preserve the existing entry's
    schema/hash/SDL, increment ``consecutive_failures``, stamp
    ``last_attempt_monotonic`` and — if this failure starts a streak —
    ``failing_since_monotonic`` (see :func:`_note_failure`). Emit WARN log.
    Return the (failure-incremented) entry.
    """
    branch = entry.branch
    try:
        upstream_hash = await _fetch_summary_hash(client, branch)
    except _BranchGoneError as exc:
        # ``_drop_entry`` pops: an unvalidated passthrough caller probing outside
        # the lock may already have removed this entry while we awaited.
        _drop_entry(app_ctx, branch)
        logger.warning("schema_cache_branch_gone branch=%s", branch)
        raise BranchNotFoundError(identifier=branch) from exc
    except _ProbeUnsupportedError:
        # /summary is not available here: compare by fetching /api/schema
        # instead. The 404 itself is not a failure and counts nothing.
        logger.info("schema_cache_summary_unsupported branch=%s", branch)
        return await _refetch_under_lock(app_ctx=app_ctx, client=client, entry=entry, metrics=metrics, probe_hash=None)
    except Exception as exc:  # noqa: BLE001
        return _note_transient_failure(
            exc, app_ctx=app_ctx, entry=entry, metrics=metrics, event="schema_cache_revalidate_failure"
        )

    if upstream_hash == entry.schema_hash:
        return _store_hash_match(app_ctx, _entry_after_await(app_ctx, entry), metrics)

    return await _refetch_under_lock(
        app_ctx=app_ctx, client=client, entry=entry, metrics=metrics, probe_hash=upstream_hash
    )


async def _refetch_under_lock(
    *,
    app_ctx: AppContext,
    client: InfrahubClient,
    entry: CachedSchemaEntry,
    metrics: Any,
    probe_hash: str | None,
) -> CachedSchemaEntry:
    """Fetch ``/api/schema`` for *entry*'s branch and store the result. Caller holds the branch lock.

    *probe_hash* is the hash a ``/summary`` probe just reported as different
    from the cached one, or ``None`` when ``/summary`` answered 404
    (:data:`_PROBE_UNSUPPORTED_STATUS_CODES`) and this fetch replaces the
    probe. In that case the fetched schema's own hash is compared with the
    cached one: an equal, non-empty hash is a hash match — the cached
    snapshot and its SDL are kept and any failure streak ends, exactly as
    after a matching probe — and anything else stores the fetched schema.
    Either way the read succeeded, so the breaker heals through this path
    even though ``/summary`` never answers.

    Failures are handled as on the hash-diff refetch: a gone branch evicts
    and raises ``BranchNotFoundError``, a rejected credential raises to this
    caller with the entry untouched, and any other failure is counted as
    transient (:func:`_note_transient_failure`).
    """
    branch = entry.branch
    try:
        branch_schema = await _full_fetch(client, branch)
    except BranchNotFoundError:
        # Deleted between the probe and the refetch (the SDK maps the 400 from
        # /api/schema to this). That is the probe's branch-gone answer arriving
        # one call late, not a transient failure to serve stale through.
        _drop_entry(app_ctx, branch)
        logger.warning("schema_cache_branch_gone branch=%s", branch)
        raise
    except Exception as exc:  # noqa: BLE001
        return _note_transient_failure(
            exc, app_ctx=app_ctx, entry=entry, metrics=metrics, event="schema_cache_refetch_failure"
        )

    # Not stored if a lock-free probe found the branch gone while this refetch ran.
    current = _entry_after_await(app_ctx, entry)
    if probe_hash is None and branch_schema.hash and branch_schema.hash == current.schema_hash:
        return _store_hash_match(app_ctx, current, metrics)
    now = _now()
    refreshed = CachedSchemaEntry(
        branch=branch,
        schema=branch_schema,
        schema_hash=branch_schema.hash or probe_hash or "",
        graphql_sdl=None,
        fetched_at_monotonic=now,
        consecutive_failures=0,
        last_attempt_monotonic=now,
    )
    _store_entry(app_ctx, refreshed)
    if metrics is not None:
        metrics.record_schema_cache_event("hash_diff")
    return refreshed


def _install_into_client(client: InfrahubClient, entry: CachedSchemaEntry) -> None:
    """Pre-populate the fresh client's per-client SDK cache for *entry*'s branch.

    After this call, ``client.schema.all(branch=entry.branch)`` and
    ``client.schema.get(kind=..., branch=entry.branch)`` are served from
    the SDK's in-memory cache, transparently to existing call sites.
    """
    client.schema.set_cache(schema=entry.schema, branch=entry.branch)


_PASSTHROUGH_AUTH_MODES = frozenset({AUTH_MODE_TOKEN_PASSTHROUGH, AUTH_MODE_BASIC_PASSTHROUGH})
"""Auth modes in which the credential behind a client is the caller's, not the server's."""


def _caller_is_validated(app_ctx: AppContext, client: InfrahubClient, branch: str) -> bool:
    """Return True when *client* may be served a hot entry for *branch* without asking upstream.

    In the shared-credential modes (``none``, ``oidc``) every read goes
    through the lifespan client, whose credential the server owns and
    Infrahub accepted when the entry was fetched, so a hot entry is servable
    to any caller. In the passthrough modes the credential is the caller's
    and :func:`infrahub_mcp.utils.get_client` only checks that one is
    *present*: served straight from a hot entry, a caller with a garbage
    token would get the full schema without Infrahub ever seeing the token.

    The signal that Infrahub has seen it is the client's own SDK cache.
    ``client.schema.cache`` holds *branch* only after an upstream call on
    this very client that upstream answered — :func:`_install_into_client`
    after a probe or fetch, or the SDK's own ``/api/schema`` fetch — and a
    passthrough client lives for one request, so a primed one was validated
    earlier in the same request. That makes a whole tool call cost one
    ``/summary`` probe rather than one per helper call. An unprimed
    passthrough client must probe with its own credential before it is
    served — outside the branch lock against a warm entry
    (:func:`_validate_caller_outside_lock`), on the lock path otherwise;
    nothing is memoized across requests on purpose.
    """
    if app_ctx.config.auth_mode not in _PASSTHROUGH_AUTH_MODES:
        return True
    return branch in client.schema.cache


_UNREACHABLE_HINT = "The Infrahub server may be unreachable; check server health and try again."
_CIRCUIT_BREAK_MSG = f"circuit-break threshold reached. {_UNREACHABLE_HINT}"


def _raise_schema_unavailable(branch: str, msg_suffix: str) -> NoReturn:
    msg = f"Schema temporarily unavailable for branch {branch!r}: {msg_suffix}"
    raise ToolError(msg)


def _raise_if_attempt_throttled(
    branch: str,
    failed_at: float | None,
    *,
    config: ServerConfig,
    now: float,
    what: str,
) -> None:
    """Fail fast when the attempt named by *what* failed inside the probe-throttle window.

    *failed_at* is the monotonic stamp of that failed attempt, or ``None``
    when there is none to throttle on. The error names *what* and the
    seconds left before the next upstream attempt is allowed.
    """
    if failed_at is None:
        return
    window = _recovery_probe_seconds(config)
    if not _is_retry_throttled(failed_at, throttle_seconds=window, now=now):
        return
    elapsed = now - failed_at
    retry_in = math.ceil(window - elapsed)
    _raise_schema_unavailable(
        branch,
        f"{what} failed {elapsed:.0f} s ago; the next upstream attempt is in {retry_in} s. {_UNREACHABLE_HINT}",
    )


def _raise_if_cold_fetch_throttled(app_ctx: AppContext, *, branch: str, now: float) -> None:
    """Fail fast when the last cold fetch for *branch* failed inside the probe-throttle window.

    With no entry to serve stale from, the only alternative to failing fast
    is taking the lock and probing again — exactly the one-timeout-per-
    request serialization the throttle exists to prevent. The marker is set
    by :func:`_cold_fetch_under_lock` and cleared by its next success; a read
    landing past the window falls through and probes again, dropping the
    spent marker on its way through.
    """
    _raise_if_attempt_throttled(
        branch,
        app_ctx.schema_cache_cold_failures.get(branch),
        config=app_ctx.config,
        now=now,
        what="the last schema fetch",
    )
    # Not throttled, so any marker for this branch is past its window and
    # throttles nothing from here on: drop it rather than wait for the sweep
    # that the next cold failure anywhere runs.
    app_ctx.schema_cache_cold_failures.pop(branch, None)


def _check_circuit_break(
    entry: CachedSchemaEntry,
    *,
    config: ServerConfig,
    branch: str,
    now: float,
    msg_suffix: str,
) -> None:
    """Raise ``ToolError`` if *entry* has crossed a circuit-break threshold.

    Call this *after* a revalidation attempt: the breaker is a fail-closed
    exit for reads whose recovery attempt just failed, never a latch that
    rejects reads without trying upstream first. The ``circuit_break``
    metric is recorded at the transition in :func:`_note_failure`, not
    here, so it counts trips rather than rejected requests.
    """
    if not _is_circuit_broken(
        entry,
        max_consecutive_failures=config.schema_cache_max_consecutive_failures,
        max_staleness_seconds=config.schema_cache_max_staleness_seconds,
        now=now,
    ):
        return
    _raise_schema_unavailable(branch, msg_suffix)


def _try_serve_from_cache(
    *,
    app_ctx: AppContext,
    client: InfrahubClient,
    resolved_branch: str,
    force_revalidate: bool,
    metrics: Any,
) -> CachedSchemaEntry | None:
    """Hot-path attempt: return a servable entry without acquiring the branch's cache lock.

    Returns the entry if it is within the skip-window (``hit``), or if it is
    past the skip-window but its last probe failed inside the probe-throttle
    window (served stale, ``stale_hit``). Returns ``None`` if the caller
    must take the lock: cold cache, past the skip-window with no recent
    failed probe, or a broken entry due for a recovery probe.

    ``force_revalidate`` — a kind miss in :func:`get_cached_kind` — swaps the
    skip-window for the much shorter forced-revalidation debounce: the entry
    is served (``hit``) when any upstream attempt landed less than
    :data:`_FORCED_REVALIDATE_DEBOUNCE_SECONDS` ago, otherwise the caller
    must probe. It bypasses the skip-window, not the probe budget: the
    failure throttle and the breaker apply to a forced read exactly as to a
    regular one, since a missing kind says nothing about upstream health.

    Raises ``ToolError`` when a probe would be pointless: a cold cache whose
    last fetch failed inside the window, or a circuit-broken entry whose
    last probe did. That keeps a failing branch — cold or warm, tripped or
    not — at one upstream timeout per window rather than one per request.
    A circuit-broken entry is otherwise neither served nor rejected
    outright: it falls through to the lock path so revalidation can heal it
    once Infrahub recovers.

    Both shortcuts — ``hit`` and ``stale_hit`` — are for callers whose
    credential Infrahub has already accepted (:func:`_caller_is_validated`).
    In the shared-credential modes that is every caller. In the passthrough
    modes it is only a client already primed for *resolved_branch* by a
    validated upstream call earlier in this request. An unprimed passthrough
    client leaves before either shortcut is considered and returns ``None``,
    so that caller probes ``/summary`` with its own credential: against a
    warm, unbroken entry in :func:`_validate_caller_outside_lock` without
    taking the lock, and on the lock path in every other case. A recent
    failure does not fail it closed here: its probe runs concurrently with
    every other caller's, so it costs that caller one round-trip, as it did
    before this cache existed, and holds up nobody else.

    Both shortcuts also mark the branch as most recently used, so a hot
    branch served from cache without ever being rewritten is not the one
    :func:`_evict_lru` reclaims.

    :func:`_ensure_entry` calls this again after acquiring the lock, so
    waiters queued behind a probe observe its outcome instead of repeating
    it: a failure serves them stale (or fails fast), and a forced probe's
    fresh attempt debounces the forced reads behind it. An unvalidated
    waiter is not served here; :func:`_raise_if_failed_while_queued` fails it
    fast after a failure that landed while it waited.
    """
    config = app_ctx.config
    now = _now()
    entry = app_ctx.schema_cache.get(resolved_branch)
    if entry is None:
        _raise_if_cold_fetch_throttled(app_ctx, branch=resolved_branch, now=now)
        return None

    throttle_seconds = _recovery_probe_seconds(config)
    if _is_circuit_broken(
        entry,
        max_consecutive_failures=config.schema_cache_max_consecutive_failures,
        max_staleness_seconds=config.schema_cache_max_staleness_seconds,
        now=now,
    ):
        if _is_retry_throttled(entry.last_attempt_monotonic, throttle_seconds=throttle_seconds, now=now):
            _raise_schema_unavailable(resolved_branch, _CIRCUIT_BREAK_MSG)
        return None

    if not _caller_is_validated(app_ctx, client, resolved_branch):
        # Infrahub has not seen this passthrough caller's credential: it probes
        # with it, outside the lock (see _validate_caller_outside_lock). That
        # probe runs concurrently with other callers' probes, so a recent
        # failure is no reason to fail this caller closed before it has tried.
        return None
    throttled = bool(entry.consecutive_failures) and _is_retry_throttled(
        entry.last_attempt_monotonic, throttle_seconds=throttle_seconds, now=now
    )

    current = (
        _is_forced_probe_debounced(entry, now=now)
        if force_revalidate
        else _is_within_skip_window(entry, skip_window_seconds=config.schema_cache_ttl, now=now)
    )
    if current:
        if metrics is not None:
            metrics.record_schema_cache_event("hit")
        _touch(app_ctx, resolved_branch)
        _install_into_client(client, entry)
        return entry

    if throttled:
        # Past the skip-window (or the forced debounce), but the last probe
        # failed moments ago: probing again would only serialize this read
        # behind another upstream timeout. Serve stale — the documented
        # transient-failure semantics — and let the first read to land after
        # the window do the next probe.
        if metrics is not None:
            metrics.record_schema_cache_event("stale_hit")
        _touch(app_ctx, resolved_branch)
        _install_into_client(client, entry)
        return entry
    return None


def _fast_validation_candidate(
    app_ctx: AppContext, client: InfrahubClient, resolved_branch: str
) -> CachedSchemaEntry | None:
    """Return the entry an unvalidated passthrough caller may validate outside the lock, if any.

    Three conditions, all of them narrowing:

    - The caller must be unvalidated (:func:`_caller_is_validated` False),
      which only a passthrough client not yet primed for *resolved_branch*
      is. In the shared-credential modes the predicate is always True, so
      the fast path never runs there: those callers share one credential
      and have no per-caller check to make, and the lock's single-flight is
      already the right behaviour for them.
    - An entry must exist. A cold branch has nothing to validate against
      and its full fetch is exactly the shared work the lock exists for.
    - The entry must not be circuit-broken. A broken entry's recovery probe
      carries breaker bookkeeping that belongs under the lock, and a branch
      already failing closed is not the latency-critical case.
    """
    if _caller_is_validated(app_ctx, client, resolved_branch):
        return None
    entry = app_ctx.schema_cache.get(resolved_branch)
    if entry is None:
        return None
    config = app_ctx.config
    if _is_circuit_broken(
        entry,
        max_consecutive_failures=config.schema_cache_max_consecutive_failures,
        max_staleness_seconds=config.schema_cache_max_staleness_seconds,
        now=_now(),
    ):
        return None
    return entry


def _fail_unvalidated_probe(app_ctx: AppContext, branch: str, exc: Exception, metrics: Any) -> NoReturn:
    """Count a transient failure of an unvalidated caller's lock-free probe, then fail that caller closed.

    The failure is counted here, once, on the branch's current entry, so the
    caller does not probe a second time under the lock. No ``await`` runs
    between the read and the write, so no other task can interleave. An
    entry removed while the probe ran (evicted, or dropped by a branch-gone
    answer) is not put back. The caller is not served the stale entry: its
    credential was never checked.
    """
    current = app_ctx.schema_cache.get(branch)
    if current is not None:
        _note_failure(app_ctx=app_ctx, entry=current, metrics=metrics, now=_now())
    logger.warning("schema_cache_revalidate_failure branch=%s exception=%r", branch, exc)
    _raise_schema_unavailable(
        branch,
        f"schema revalidation failed and this caller's credential could not be checked. {_UNREACHABLE_HINT}",
    )


async def _validate_caller_outside_lock(
    *,
    app_ctx: AppContext,
    client: InfrahubClient,
    resolved_branch: str,
    metrics: Any,
) -> CachedSchemaEntry | None:
    """Second hot-path attempt: check an unvalidated passthrough caller's credential without the lock.

    Returns the entry to serve, or ``None`` meaning "carry on to the lock
    path". Runs after :func:`_try_serve_from_cache` has declined and before
    :func:`_ensure_entry` takes the branch lock.

    The branch lock exists to make the expensive *shared* work single-flight:
    the full fetch. A passthrough caller's ``/summary`` probe is neither. It
    must carry that caller's own credential, so N concurrent callers on one
    branch cannot be coalesced into one probe — and run under the lock they
    were N *sequential* probes, each waiting out every earlier caller's
    round-trip. The pre-cache baseline issued its heavier ``/api/schema``
    fetches concurrently, so that serialization could make the cache raise
    p99 latency under load instead of lowering it. Probing here lets those
    N probes fly at once; only a refetch still queues behind the lock.

    Concurrency: every write here is a single atomic dict assignment of a
    frozen entry, so a refresh racing another writer is last-write-wins on
    near-identical values and never tears — the reasoning
    :class:`CachedSchemaEntry` documents for lock-free readers. The entry is
    re-read after the await for the same reason: it may have been replaced
    or evicted meanwhile.

    Outcomes:

    - Branch gone: evict and raise ``BranchNotFoundError``, as
      :func:`_revalidate_under_lock` does.
    - Rejected credential: :func:`_raise_auth_error`, caller-scoped, with
      the entry and every counter untouched — the property the whole
      passthrough design rests on.
    - Any other failure: count it on the entry and fail this caller closed
      with ``ToolError`` (:func:`_fail_unvalidated_probe`), without probing
      again under the lock. During an outage each unvalidated caller pays one
      upstream timeout, as before this cache existed, and the counted
      failures trip the breaker, after which callers fail fast.
    - Hash match: the credential was accepted *and* the cache is current, so
      serve without ever taking the lock.
    - Hash differ: fall through to the lock, since the refetch is shared
      work. That caller probes once more under the lock — bounded, and only
      right after a real schema change.
    - ``/summary`` answers 404 (:data:`_PROBE_UNSUPPORTED_STATUS_CODES`):
      fall through to the lock without counting a failure. There the probe
      is replaced by an ``/api/schema`` fetch made with this caller's
      credential (:func:`_refetch_under_lock`), which validates the caller
      as any successful upstream call does, so it is still never served
      stale.
    """
    entry = _fast_validation_candidate(app_ctx, client, resolved_branch)
    if entry is None:
        return None

    try:
        upstream_hash = await _fetch_summary_hash(client, resolved_branch)
    except _BranchGoneError as exc:
        # No lock is held here, so this may be the removal that leaves the
        # branch's lock unheld: ``_drop_entry`` drops that lock too.
        _drop_entry(app_ctx, resolved_branch)
        logger.warning("schema_cache_branch_gone branch=%s", resolved_branch)
        raise BranchNotFoundError(identifier=resolved_branch) from exc
    except _ProbeUnsupportedError:
        # /summary is not available: the lock path replaces the probe with a
        # single-flight /api/schema fetch made with this caller's credential.
        return None
    except Exception as exc:  # noqa: BLE001
        if _is_auth_error(exc):
            _raise_auth_error(exc, branch=resolved_branch)
        _fail_unvalidated_probe(app_ctx, resolved_branch, exc, metrics)

    entry = app_ctx.schema_cache.get(resolved_branch)
    if entry is None or upstream_hash != entry.schema_hash:
        return None

    refreshed = _store_hash_match(app_ctx, entry, metrics)
    _install_into_client(client, refreshed)
    return refreshed


def _attempt_state(entry: CachedSchemaEntry | None) -> tuple[int, float] | None:
    """Return *entry*'s failure count and last-attempt stamp, or ``None`` when there is no entry."""
    if entry is None:
        return None
    return entry.consecutive_failures, entry.last_attempt_monotonic


def _raise_if_failed_while_queued(
    app_ctx: AppContext,
    client: InfrahubClient,
    branch: str,
    *,
    entry: CachedSchemaEntry | None,
    attempt_before_lock: tuple[int, float] | None,
) -> None:
    """Fail an unvalidated caller fast when another caller's upstream attempt failed while it waited for the lock.

    Called under the branch lock, after :func:`_try_serve_from_cache` has
    declined. That re-check never serves an unvalidated passthrough caller,
    so without this every caller queued behind a failed refetch repeated the
    probe and the refetch in turn, and N queued callers waited N upstream
    timeouts one after another. *attempt_before_lock* is
    :func:`_attempt_state` taken just before the caller asked for the lock.
    The caller fails fast only when the entry now records a failure that was
    not there then: an earlier failure, from before it queued, still lets it
    probe with its own credential, and a success while it waited (failure
    count back to zero) lets it probe as usual. Nothing is counted and the
    caller is not served the stale entry: its credential was never checked.
    """
    if entry is None or not entry.consecutive_failures:
        return
    if _caller_is_validated(app_ctx, client, branch):
        return
    if _attempt_state(entry) == attempt_before_lock:
        return
    _raise_schema_unavailable(
        branch,
        "another request's schema revalidation failed while this one waited, "
        f"and this caller's credential could not be checked. {_UNREACHABLE_HINT}",
    )


async def _ensure_entry(
    *,
    ctx: Context,
    client: InfrahubClient,
    branch: str | None,
    force_revalidate: bool,
) -> CachedSchemaEntry:
    """Core cache flow: returns a current entry for *branch*, or raises.

    Honors skip-window TTL, hash-validated revalidation, single-flight per
    branch via that branch's cache lock (:func:`_branch_lock`), per-branch
    probe throttling after a failure (warm or cold), circuit-break
    thresholds, and branch-gone evicts.

    *client* does every upstream call and is the client whose SDK cache is
    primed with the entry served. It is a parameter rather than a
    ``get_client(ctx)`` call here on purpose: the public helpers resolve one
    client per request — the caller's when it passes one — and hand it down,
    so the client that gets primed is the one the tool goes on to use.

    ``force_revalidate`` replaces the skip-window with the forced-revalidation
    debounce (see :data:`_FORCED_REVALIDATE_DEBOUNCE_SECONDS`) and leaves
    every other rule in place. The re-check under the lock makes forced reads
    single-flight too: the first miss to take the lock probes, and the misses
    queued behind it are served by that probe's attempt.

    In the passthrough modes a *client* not yet primed for the branch is a
    caller whose credential Infrahub has not seen this request
    (:func:`_caller_is_validated`). The hot path never serves it, so it
    probes ``/summary`` with its own credential. With a warm, unbroken entry
    that probe runs in :func:`_validate_caller_outside_lock`, *before* the
    lock, so callers on one branch probe concurrently instead of queueing:
    a rejected credential raises ``AuthenticationError`` there with the entry
    untouched, a hash match serves and primes the caller without the lock
    being taken at all, and a transient failure is counted and fails that
    caller closed. Everything else — a cold branch, a broken entry, a hash
    difference — falls through to the lock, which still single-flights the
    shared work. Under the lock the probe repeats through
    :func:`_revalidate_under_lock`, with the same caller-scoped auth rule. A
    transient failure of that probe fails closed here with ``ToolError``
    rather than installing the stale entry —
    the caller was never validated, and priming it would let its next read
    in this request pass as validated — while :func:`_note_failure` has
    already counted the failure, so a passthrough outage still trips and
    heals the breaker. An unvalidated caller that queued on the lock while
    another caller's attempt failed fails fast instead of repeating the
    probe and refetch (:func:`_raise_if_failed_while_queued`), so a refetch
    outage costs queued callers one upstream timeout, not one each. On a
    cold branch there is no entry to serve stale and
    nothing to probe: :func:`_cold_fetch_under_lock` runs the full fetch
    with the caller's client, and its failure propagates unchanged, as in
    every mode.
    """
    app_ctx = get_app_ctx(ctx)
    resolved_branch = await _resolve_branch(ctx, branch)
    config = app_ctx.config
    metrics = _get_metrics()

    hot_entry = _try_serve_from_cache(
        app_ctx=app_ctx,
        client=client,
        resolved_branch=resolved_branch,
        force_revalidate=force_revalidate,
        metrics=metrics,
    )
    if hot_entry is not None:
        return hot_entry

    validated_entry = await _validate_caller_outside_lock(
        app_ctx=app_ctx,
        client=client,
        resolved_branch=resolved_branch,
        metrics=metrics,
    )
    if validated_entry is not None:
        return validated_entry

    attempt_before_lock = _attempt_state(app_ctx.schema_cache.get(resolved_branch))
    async with _branch_lock(app_ctx, resolved_branch):
        # Re-read after acquiring the branch lock — another waiter may have populated.
        hot_entry = _try_serve_from_cache(
            app_ctx=app_ctx,
            client=client,
            resolved_branch=resolved_branch,
            force_revalidate=force_revalidate,
            metrics=metrics,
        )
        if hot_entry is not None:
            return hot_entry

        entry = app_ctx.schema_cache.get(resolved_branch)
        _raise_if_failed_while_queued(
            app_ctx, client, resolved_branch, entry=entry, attempt_before_lock=attempt_before_lock
        )
        if entry is None:
            if metrics is not None:
                metrics.record_schema_cache_event("miss")
            new_entry = await _cold_fetch_under_lock(
                app_ctx=app_ctx,
                client=client,
                branch=resolved_branch,
            )
        else:
            new_entry = await _revalidate_under_lock(
                app_ctx=app_ctx,
                client=client,
                entry=entry,
                metrics=metrics,
            )

    _check_circuit_break(
        new_entry,
        config=config,
        branch=resolved_branch,
        now=_now(),
        msg_suffix="circuit-break threshold reached after revalidation failure.",
    )
    if new_entry.consecutive_failures and not _caller_is_validated(app_ctx, client, resolved_branch):
        # A success zeroes the counter, so a non-zero one means *this*
        # attempt failed transiently — and it was this passthrough caller's
        # own probe, so its credential is still unchecked. It is not handed
        # the stale entry, and its client stays unprimed, so a further read
        # in this request probes again with its own credential.
        _raise_schema_unavailable(
            resolved_branch,
            f"schema revalidation failed and this caller's credential could not be checked. {_UNREACHABLE_HINT}",
        )
    _install_into_client(client, new_entry)
    return new_entry


def _get_metrics() -> Any:
    """Return the metrics middleware instance, or None if not configured.

    Imported lazily rather than at module scope so that importing this module
    does not drag in ``middleware.py`` and the fastmcp middleware classes it
    pulls with it. There is no import cycle to break here — the dependency is
    one-way — but keeping the schema cache importable without the middleware
    stack is the layering this module is written to, and what its tests rely
    on.
    """
    from infrahub_mcp.middleware import get_metrics  # noqa: PLC0415  # pylint: disable=import-outside-toplevel

    return get_metrics()


def _sdk_branch(client: InfrahubClient, branch: str | None) -> str:
    """Resolve *branch* the way the SDK does: ``None`` or empty means ``client.default_branch``.

    The ``schema_cache_enabled=False`` path keys the SDK's per-client cache
    with this name. The SDK's own reads (``client.filters(branch=None)`` and
    the rest) look the cache up under ``client.default_branch``, so a name
    resolved any other way — for example the server's default branch from a
    ``branch.all()`` query — would miss and fetch the schema again.
    """
    return branch or client.default_branch


async def _sdk_cached_branch_schema(client: InfrahubClient, branch: str) -> BranchSchema:
    """Serve *branch* from the SDK's per-client cache, fetching and priming it on a miss.

    This is the ``schema_cache_enabled=False`` path, and it must reproduce
    the pre-feature baseline exactly: the SDK's ``client.schema.all()`` /
    ``get()`` populate ``client.schema.cache[branch]`` once and serve every
    later call from it. ``client.schema._fetch`` alone neither reads nor
    writes that cache, so calling it bare would refetch ``/api/schema`` on
    every request even on the shared lifespan client. ``set_cache`` always
    stores a ``BranchSchema`` (it normalises the other accepted shapes on
    write), so a hit can be returned as-is.
    """
    cached = client.schema.cache.get(branch)
    if cached is not None:
        return cached
    branch_schema = await client.schema._fetch(branch=branch)  # noqa: SLF001  # pylint: disable=protected-access
    client.schema.set_cache(schema=branch_schema, branch=branch)
    return branch_schema


async def get_cached_branch_schema(
    ctx: Context,
    branch: str | None = None,
    *,
    client: InfrahubClient | None = None,
) -> BranchSchema:
    """Return the cached ``BranchSchema`` for *branch* (default branch when None).

    Side effect: *client* has its per-client SDK schema cache populated for
    *branch* via ``client.schema.set_cache(...)``, so its subsequent
    ``client.schema.all(branch=...)`` and ``client.schema.get(kind=...,
    branch=...)`` calls — and the ``client.filters`` / ``all`` / ``get`` /
    ``create`` calls that go through them — are served from the SDK's
    in-memory cache within this request.

    *client* must be the client the caller goes on to use, which is why it
    is a parameter. In passthrough modes :func:`infrahub_mcp.utils.get_client`
    builds a fresh ``InfrahubClient`` on every call, so a client resolved
    here would be primed and dropped on return while the tool's own client,
    built a moment earlier, kept its empty SDK cache and refetched
    ``/api/schema`` on its first data call — the full fetch this cache
    exists to avoid. A caller that never touches the SDK client afterwards
    (``schema.py``, the resources) may omit it; the helper then resolves
    one client itself, exactly once, and every upstream call in this read
    goes through that one. In the shared-client auth modes both spellings
    name the same lifespan client.

    In the passthrough modes the client also carries the caller's
    credential, which :func:`infrahub_mcp.utils.get_client` only checks is
    present. A hot entry is therefore served without an upstream call only
    to a client already primed for *branch* — validated by an earlier
    upstream call in this same request; an unprimed one probes ``/summary``
    with its own credential first (one probe per request, run outside the
    branch's cache lock so concurrent callers probe at the same time), so a
    rejected token raises ``AuthenticationError`` to that caller alone. An
    unvalidated passthrough caller is never served
    stale: when its probe fails transiently, the read fails closed with
    ``ToolError`` as it did before this cache existed. The shared-credential modes serve a hot entry to every
    caller and keep serving stale within the breaker thresholds.

    When ``schema_cache_enabled`` is False, the process-wide cache is
    bypassed and only the SDK's per-client cache is used (the pre-feature
    baseline): a client that already holds *branch* is served from
    ``client.schema.cache`` without an upstream call, otherwise the schema
    is fetched once and stored there. Shared-client auth modes therefore
    fetch once per process and never revalidate; passthrough modes, whose
    client is rebuilt per request, fetch once per request.
    """
    app_ctx = get_app_ctx(ctx)
    client = resolve_client(ctx, client)
    if not app_ctx.config.schema_cache_enabled:
        return await _sdk_cached_branch_schema(client, _sdk_branch(client, branch))

    entry = await _ensure_entry(ctx=ctx, client=client, branch=branch, force_revalidate=False)
    return entry.schema


def _raise_if_sdl_fill_throttled(entry: CachedSchemaEntry, *, config: ServerConfig, now: float) -> None:
    """Fail fast when *entry*'s last lazy SDL fill failed inside the probe-throttle window.

    The SDL counterpart of :func:`_raise_if_cold_fetch_throttled`: with no
    SDL to serve, the only alternative to failing fast is taking the lock
    and fetching again — the one-timeout-per-request serialization the
    throttle exists to prevent. ``schema_cache_ttl = 0`` disables it, as it
    does every other throttle in this module.
    """
    _raise_if_attempt_throttled(
        entry.branch,
        entry.graphql_sdl_last_failure_monotonic,
        config=config,
        now=now,
        what="the GraphQL SDL fetch",
    )


async def _fill_graphql_sdl(*, app_ctx: AppContext, client: InfrahubClient, branch: str) -> str:
    """Fetch and store the SDL for an entry whose ``graphql_sdl`` is ``None``.

    Runs under the branch's SDL lock (``AppContext._schema_sdl_locks``), not
    its structured-schema lock, so a slow ``/schema.graphql`` never holds up
    the structured reads that every node and schema tool depends on. The SDL
    lock makes a burst of ``infrahub://graphql-schema`` reads cost one
    upstream fetch: the entry is re-read under it because a waiter ahead in
    the queue may have filled it.

    The entry can change while the fetch runs (a hash-match refresh, a
    refetch, an eviction). The result is stored on the current entry only if
    it still carries the ``BranchSchema`` snapshot that was current when the
    fetch started (:func:`_same_snapshot`), so nothing is resurrected or
    paired with a schema replaced meanwhile. The SDL can be newer than that
    snapshot when the schema changed inside the skip-window; the next probe
    then detects the hash change and the refetch clears the SDL again.

    A failure propagates to the caller — the SDL resource fails on its own —
    and is not counted toward ``consecutive_failures`` or the breaker: the
    structured schema was just served, so the failure says nothing about its
    freshness. It is stamped on the entry
    (``graphql_sdl_last_failure_monotonic``) instead, so for the next
    ``min(schema_cache_ttl, 30 s)`` further SDL reads fail fast without
    contacting upstream. The stamp is checked before taking the lock and
    again under it, so readers queued behind a failing fill observe its
    outcome instead of repeating it. A rejected credential
    (:func:`_is_auth_error`) is raised to that caller through
    :func:`_raise_auth_error` and stamps nothing, so one caller's bad
    credential does not fail everyone's SDL reads.
    """
    config = app_ctx.config
    entry = app_ctx.schema_cache.get(branch)
    if entry is not None:
        _raise_if_sdl_fill_throttled(entry, config=config, now=_now())
    async with app_ctx._schema_sdl_locks.hold(branch):  # noqa: SLF001
        entry = app_ctx.schema_cache.get(branch)
        if entry is not None:
            if entry.graphql_sdl is not None:
                return entry.graphql_sdl
            _raise_if_sdl_fill_throttled(entry, config=config, now=_now())
        try:
            sdl = await _fetch_graphql_sdl(client, branch)
        except Exception as exc:
            if _is_auth_error(exc):
                _raise_auth_error(exc, branch=branch)
            current = _same_snapshot(app_ctx, branch, entry)
            if current is not None:
                _store_entry(app_ctx, replace(current, graphql_sdl_last_failure_monotonic=_now()))
            logger.warning("schema_cache_sdl_fill_failure branch=%s exception=%r", branch, exc)
            raise
        current = _same_snapshot(app_ctx, branch, entry)
        if current is not None:
            _store_entry(app_ctx, replace(current, graphql_sdl=sdl))
        return sdl


def _same_snapshot(app_ctx: AppContext, branch: str, entry: CachedSchemaEntry | None) -> CachedSchemaEntry | None:
    """Return *branch*'s current entry if it still holds *entry*'s ``BranchSchema`` snapshot, else ``None``.

    A hash-match refresh replaces the entry object but keeps its ``schema``;
    a hash-diff refetch, a cold re-fetch or an eviction does not.
    """
    if entry is None:
        return None
    current = app_ctx.schema_cache.get(branch)
    if current is None or current.schema is not entry.schema:
        return None
    return current


async def get_cached_graphql_sdl(
    ctx: Context,
    branch: str | None = None,
    *,
    client: InfrahubClient | None = None,
) -> str:
    """Return the cached GraphQL SDL for *branch* (default branch when None).

    Shares the same hash gate as :func:`get_cached_branch_schema`; the
    SDL is invalidated together with the structured schema. The SDL is not
    fetched with the structured schema; the first read after each fetch or
    refetch fills it here, under the branch's SDL lock. A failure of that
    fill raises for this resource only and throttles further fills for
    ``min(schema_cache_ttl, 30 s)``, during which reads of this resource
    fail fast without contacting upstream — unless the fill failed on the
    caller's credential, which raises ``AuthenticationError`` to that caller
    and arms nothing. When ``schema_cache_enabled`` is False, fetches fresh
    every call.

    *client* is the client every upstream call in this read goes through —
    the hash probe or full fetch behind the entry and the lazy SDL fill
    alike — and the one primed with the structured schema on the way; see
    :func:`get_cached_branch_schema` for why it is the caller's to pass.
    When omitted it is resolved once, here, and shared by both steps: the
    fill used to resolve its own, which in ``basic-passthrough`` meant a
    second ``InfrahubClient`` and a second ``POST /api/auth/login`` for a
    single resource read.
    """
    app_ctx = get_app_ctx(ctx)
    client = resolve_client(ctx, client)
    if not app_ctx.config.schema_cache_enabled:
        sdk_branch = _sdk_branch(client, branch)
        try:
            return await _fetch_graphql_sdl(client, sdk_branch)
        except Exception as exc:
            if _is_auth_error(exc):
                _raise_auth_error(exc, branch=sdk_branch)
            raise

    entry = await _ensure_entry(ctx=ctx, client=client, branch=branch, force_revalidate=False)
    if entry.graphql_sdl is not None:
        return entry.graphql_sdl
    # The fill fetches the SDL as it is upstream now, and an entry inside its
    # skip-window may predate a schema change. The read therefore attempts a
    # forced revalidation of the structured snapshot first. That attempt can
    # be debounced (an entry fetched moments ago, the usual case, is not
    # probed again) or fail (a validated caller is then served stale), so
    # the SDL can be newer than the cached schema until the next successful
    # probe. A throttled fill fails first, so it costs no probe either.
    _raise_if_sdl_fill_throttled(entry, config=app_ctx.config, now=_now())
    entry = await _ensure_entry(ctx=ctx, client=client, branch=entry.branch, force_revalidate=True)
    if entry.graphql_sdl is not None:
        return entry.graphql_sdl
    return await _fill_graphql_sdl(app_ctx=app_ctx, client=client, branch=entry.branch)


async def get_cached_kind(
    ctx: Context,
    kind: str,
    branch: str | None = None,
    *,
    client: InfrahubClient | None = None,
) -> MainSchemaTypesAPI:
    """Return the schema for *kind* on *branch* with lazy refresh on miss.

    If the kind is missing from the cached BranchSchema, force one
    revalidation (bypassing the skip-window) before propagating
    :class:`SchemaNotFoundError`. This catches the case where the kind
    was added upstream after the cache was populated but before the
    skip-window elapsed.

    The forced revalidation is debounced: when any upstream attempt for the
    branch landed less than :data:`_FORCED_REVALIDATE_DEBOUNCE_SECONDS` ago,
    or its last attempt failed inside the probe-throttle window, the cached
    entry is used as-is and the miss raises without going upstream. A tool
    call that resolves several unknown kinds — ``schema.py`` gathers this
    over a kind's relationship peers, ``tools/nodes.py`` loops over them —
    therefore costs at most one ``/summary`` round-trip, as does a burst of
    misses for a mistyped kind.

    *client* is threaded through the first read, the forced revalidation and
    the disabled-cache fallback alike, so one client serves the whole call
    and the one primed with the branch schema is the one the tool then
    hands to ``client.filters`` / ``get`` / ``create``; see
    :func:`get_cached_branch_schema` for why the node and write tools pass
    their own. When omitted it is resolved once, here.
    """
    client = resolve_client(ctx, client)
    schema = await get_cached_branch_schema(ctx, branch=branch, client=client)
    nodes = schema.nodes
    if kind in nodes:
        return nodes[kind]

    # Lazy revalidation: kind absent, the cache may be stale. Debounced per
    # branch — see _FORCED_REVALIDATE_DEBOUNCE_SECONDS.
    app_ctx = get_app_ctx(ctx)
    if not app_ctx.config.schema_cache_enabled:
        # Caching off — defer to the SDK, which resolves the branch itself.
        return await client.schema.get(kind=kind, branch=branch or None)

    entry = await _ensure_entry(ctx=ctx, client=client, branch=branch, force_revalidate=True)
    if kind in entry.schema.nodes:
        return entry.schema.nodes[kind]
    raise SchemaNotFoundError(identifier=kind)
