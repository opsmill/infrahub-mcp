"""Infrahub connection settings: address and credential resolution, client creation.

This module is the one place that reads the Infrahub connection variables
(``INFRAHUB_ADDRESS``, ``INFRAHUB_API_TOKEN``, ``INFRAHUB_USERNAME``,
``INFRAHUB_PASSWORD``) from the environment. Every function that reads the
environment takes an optional ``environ`` mapping; when it is ``None``, the
function reads ``os.environ`` at call time.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
from fastmcp.exceptions import ToolError
from infrahub_sdk import Config
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import ServerNotReachableError

from infrahub_mcp.auth import get_passthrough_basic, get_passthrough_token
from infrahub_mcp.constants import AUTH_MODE_TOKEN_PASSTHROUGH, PASSTHROUGH_AUTH_MODES
from infrahub_mcp.context import get_app_context
from infrahub_mcp.errors import explain_errors

if TYPE_CHECKING:
    from collections.abc import Mapping, MutableMapping

    from fastmcp import Context

    from infrahub_mcp.config import ServerConfig

logger = logging.getLogger(__name__)

_FALLBACK_DEFAULT_BRANCH = "main"
READ_BRANCHES_HINT = "Check that your account can read the branches."

MISSING_ADDRESS_MSG = (
    "INFRAHUB_ADDRESS is required. Set it to the URL of your Infrahub instance (e.g. http://localhost:8000)."
)
MISSING_TOKEN_MSG = "Authentication required: no Infrahub API token in request header."  # noqa: S105
MISSING_BASIC_MSG = (
    "Authentication required: no Basic credentials in request header. Send Authorization: Basic <base64(user:pass)>."
)

# A .env file supplies only these four Infrahub SDK connection variables. The
# allowlist is explicit rather than an INFRAHUB_ prefix match because the SDK also
# reads INFRAHUB_PROXY, INFRAHUB_TLS_INSECURE and friends from the environment: a
# foreign project's .env must not be able to reroute credential-bearing traffic
# through a proxy or disable certificate verification. INFRAHUB_MCP_* server
# settings are excluded for a different reason — ServerConfig is read once at
# import, before priming runs, so they would never take effect; they must come
# from the real environment or the .mcp.json "env" block.
_DOTENV_ALLOWED_KEYS = frozenset(
    {
        "INFRAHUB_ADDRESS",
        "INFRAHUB_API_TOKEN",
        "INFRAHUB_USERNAME",
        "INFRAHUB_PASSWORD",
    }
)
_DOTENV_IGNORED_PREFIX = "INFRAHUB_MCP_"


def env_get(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Read an environment variable the way the Infrahub SDK does — case-insensitively.

    The SDK's settings model resolves ``infrahub_api_token`` and ``INFRAHUB_API_TOKEN``
    alike, so a lowercase spelling reaches ``InfrahubClient()`` even though nothing here
    reads it. Every guard and client factory in this package must see the same
    credentials the SDK will, so they all go through this helper.
    """
    env = os.environ if environ is None else environ
    value = env.get(name)
    if value is not None:
        return value
    lowered = name.lower()
    return next((item for key, item in env.items() if key.lower() == lowered), None)


def _expand_home(raw: str, env: Mapping[str, str]) -> Path:
    """Expand a leading ``~`` with ``HOME`` from ``env``, else as ``Path.expanduser`` does."""
    home = env.get("HOME")
    if home and (raw == "~" or raw.startswith(("~/", "~\\"))):
        return Path(home) / raw[2:]
    return Path(raw).expanduser()


def prime_env_from_dotenv(environ: MutableMapping[str, str] | None = None) -> None:
    """Copy the four ``_DOTENV_ALLOWED_KEYS`` connection variables from a ``.env`` file.

    Called once at server startup (from the lifespan), never at import time, so
    importing the package neither reads the filesystem nor mutates the process
    environment. Real environment variables always win over the file; keys are
    matched case-insensitively (mirroring ``case_sensitive=False`` on the settings
    models) and always written back uppercase, the canonical spelling that
    :func:`env_get` tries first.

    Path resolution via ``INFRAHUB_MCP_ENV_FILE`` (``~`` is expanded):

    - unset: default to ``./.env``; a missing file is a silent no-op.
    - empty string: loading is disabled.
    - set to a path: that file is loaded, with a warning when it does not exist.
    """
    from dotenv import dotenv_values  # noqa: PLC0415

    env = os.environ if environ is None else environ
    configured = env.get("INFRAHUB_MCP_ENV_FILE")
    if configured is not None and not configured:
        return  # explicitly disabled via an empty value
    path = _expand_home(configured or ".env", env)
    if configured is not None and not path.is_file():
        logger.warning("INFRAHUB_MCP_ENV_FILE=%r is not a readable file; no .env values loaded.", str(path))
        return

    try:
        # interpolate=False: credentials are opaque strings, so a "${" inside a
        # password must be taken literally rather than expanded to nothing.
        values = dotenv_values(path, interpolate=False)
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Could not read .env file %r: %s", str(path), exc)
        return

    existing = {key.lower() for key in env}
    ignored_mcp_keys: list[str] = []
    for key, value in values.items():
        key_upper = key.upper()
        if key_upper.startswith(_DOTENV_IGNORED_PREFIX):
            ignored_mcp_keys.append(key_upper)
            continue
        if value is None or key_upper not in _DOTENV_ALLOWED_KEYS:
            continue
        if key.lower() in existing:
            continue
        env[key_upper] = value
        existing.add(key.lower())

    if ignored_mcp_keys:
        logger.warning(
            "Ignoring %s in %r: INFRAHUB_MCP_* server settings are not loaded from .env. "
            'Set them in the real environment or the .mcp.json "env" block.',
            ", ".join(sorted(set(ignored_mcp_keys))),
            str(path),
        )


def infrahub_address(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Infrahub address, whatever the letter case of the variable name."""
    return env_get("INFRAHUB_ADDRESS", environ)


def is_passthrough(auth_mode: str) -> bool:
    """Return whether the auth mode takes Infrahub credentials from each request."""
    return auth_mode in PASSTHROUGH_AUTH_MODES


@dataclass(frozen=True)
class ConnectionSettings:
    """The Infrahub connection variables, read case-insensitively and kept as given."""

    address: str | None
    api_token: str | None = field(repr=False)
    username: str | None
    password: str | None = field(repr=False)

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> ConnectionSettings:
        """Read the four connection variables from ``environ`` (``os.environ`` when ``None``)."""
        return cls(
            address=env_get("INFRAHUB_ADDRESS", environ),
            api_token=env_get("INFRAHUB_API_TOKEN", environ),
            username=env_get("INFRAHUB_USERNAME", environ),
            password=env_get("INFRAHUB_PASSWORD", environ),
        )


def validate_startup(auth_mode: str, environ: Mapping[str, str] | None = None) -> None:
    """Validate the connection variables at startup and raise with clear guidance."""
    # Passthrough modes: credentials come from the client, not env vars.
    if is_passthrough(auth_mode):
        return

    settings = ConnectionSettings.from_env(environ)
    if not settings.address:
        raise RuntimeError(MISSING_ADDRESS_MSG)

    api_token, username, password = settings.api_token, settings.username, settings.password

    if not api_token and not (username and password):
        msg = "Authentication required. Set INFRAHUB_API_TOKEN  —or—  both INFRAHUB_USERNAME and INFRAHUB_PASSWORD."
        raise RuntimeError(msg)

    # Below: mirror the SDK Config validators so a credential mix collected from
    # several sources (.mcp.json "env" block, .env file, real environment) fails
    # with actionable guidance instead of a raw pydantic ValidationError.
    if api_token and password:
        msg = (
            "Conflicting credentials: INFRAHUB_API_TOKEN cannot be combined with "
            "INFRAHUB_USERNAME/INFRAHUB_PASSWORD. Keep exactly one of the two, and check every "
            "source in use (the .mcp.json 'env' block, the .env file, and the real environment)."
        )
        raise RuntimeError(msg)

    if (username is None) != (password is None):
        msg = "INFRAHUB_USERNAME and INFRAHUB_PASSWORD must be set together."
        raise RuntimeError(msg)


def create_shared_client(auth_mode: str) -> InfrahubClient | None:
    """Create the client shared by all requests, or ``None`` in the passthrough modes.

    The client reads its address and credentials from the environment, through the SDK.
    """
    if is_passthrough(auth_mode):
        return None
    return InfrahubClient()


def get_client_config(ctx: Context) -> Config:
    """Return the SDK settings of the client for the current request, without creating a client.

    In the passthrough modes, they contain the address and the credentials from the current
    request, and this function raises ``ToolError`` when no credentials are present. Unlike the
    creation of a client, which loads the TLS certificates, it reads no file.

    In other modes, returns the settings of the shared lifespan client.
    """
    auth_mode = get_app_context(ctx).config.auth_mode
    return _passthrough_config(auth_mode) if is_passthrough(auth_mode) else get_client(ctx).config


def _passthrough_config(auth_mode: str) -> Config:
    """Build the SDK settings from the credentials in the current request's ContextVar."""
    address = infrahub_address()
    if not address:
        raise ToolError(MISSING_ADDRESS_MSG)

    if auth_mode == AUTH_MODE_TOKEN_PASSTHROUGH:
        token = get_passthrough_token()
        if token is None:
            raise ToolError(MISSING_TOKEN_MSG)
        return Config(address=address, api_token=token)

    credentials = get_passthrough_basic()
    if credentials is None:
        raise ToolError(MISSING_BASIC_MSG)
    username, password = credentials
    return Config(address=address, username=username, password=password)


def get_client(ctx: Context) -> InfrahubClient:
    """Get the Infrahub client for the current request.

    In the passthrough modes, creates a **fresh** ``InfrahubClient`` for every call
    using the credentials from the current request's ContextVar (fail-closed — raises
    ``ToolError`` when no credentials are present). No caching: each request's
    credentials are used exactly once so that different callers never share them.

    In other modes, returns the shared lifespan client.
    """
    app_ctx = get_app_context(ctx)
    auth_mode = app_ctx.config.auth_mode

    if is_passthrough(auth_mode):
        return InfrahubClient(config=_passthrough_config(auth_mode))

    if app_ctx.client is None:
        msg = "No Infrahub client available."
        raise ToolError(msg)
    return app_ctx.client


async def get_default_branch(ctx: Context) -> str:
    """Return the Infrahub default branch name, lazily resolved via the SDK and cached.

    Queries ``client.branch.all()`` and picks the branch with ``is_default=True``.
    The name is cached on ``AppContext`` for the lifetime of the server process,
    so the round-trip happens once. When Infrahub reports no default branch, ``main``
    is returned and nothing is cached, so the next call looks it up again. When a
    lookup cannot connect to Infrahub, the callers that waited for it fail too, so
    they do not wait for their own connection timeouts one after the other. A
    connection that is lost after it was established fails only its own caller.
    """
    app_ctx = get_app_context(ctx)
    unreachable_before_lock = app_ctx.default_branch_unreachable
    async with app_ctx.default_branch_lock:
        if app_ctx.default_branch is None:
            if app_ctx.default_branch_unreachable is not unreachable_before_lock:
                msg = "The default branch is not known: another request could not connect to Infrahub."
                raise ToolError(msg) from app_ctx.default_branch_unreachable
            try:
                async with explain_errors(ctx, READ_BRANCHES_HINT):
                    branches = await get_client(ctx).branch.all()
            except ServerNotReachableError as exc:
                if isinstance(exc.__cause__, (httpx.ConnectError, httpx.ConnectTimeout)):
                    app_ctx.default_branch_unreachable = ServerNotReachableError(address=exc.address)
                raise
            app_ctx.default_branch = next((b.name for b in branches.values() if b.is_default), None)
        return app_ctx.default_branch or _FALLBACK_DEFAULT_BRANCH


def resolve_client(ctx: Context, client: InfrahubClient | None) -> InfrahubClient:
    """Reuse a caller's client or resolve one for this request.

    Passthrough modes create a fresh client on each ``get_client`` call, so
    schema reads must pass the same client through their cache and SDK calls.
    """
    return client if client is not None else get_client(ctx)


def get_config(ctx: Context) -> ServerConfig:
    """Return the server configuration for the current request."""
    return get_app_context(ctx).config
