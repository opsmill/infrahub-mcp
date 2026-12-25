"""Authentication provider factory and user identity helpers."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import secrets
from contextlib import contextmanager
from contextvars import ContextVar, Token
from typing import TYPE_CHECKING, Any

from infrahub_mcp.constants import AUTH_MODE_OIDC

if TYPE_CHECKING:
    from collections.abc import Generator

    from fastmcp.server.auth import OIDCProxy

    from infrahub_mcp.config import ServerConfig

logger = logging.getLogger(__name__)


def create_auth_provider(config: ServerConfig) -> OIDCProxy | None:
    """Build an OIDCProxy from config, or return None for mode=none.

    The OIDCProxy handles the full OAuth 2.0 / OIDC authorization code flow:
    token exchange, JWT verification, and scope extraction. It is passed to
    ``FastMCP(auth=...)`` at construction time.

    The OIDC token is for MCP-level access control only — Infrahub API calls
    still use the shared env var credentials.

    Returns:
        OIDCProxy when auth_mode is ``oidc``, otherwise ``None``.
    """
    if config.auth_mode != AUTH_MODE_OIDC:
        return None

    from fastmcp.server.auth import OIDCProxy  # noqa: PLC0415

    kwargs: dict[str, Any] = {
        "config_url": config.oidc_config_url,
        "client_id": config.oidc_client_id,
        "base_url": config.oidc_base_url,
    }
    # Stripped to match _validate_auth_requirements, so a blank value counts as unset.
    client_secret = config.oidc_client_secret.strip()
    jwt_signing_key = config.oidc_jwt_signing_key.strip()
    if client_secret:
        kwargs["client_secret"] = client_secret
    else:
        # Public client: send only the client ID to the upstream token endpoint.
        # FastMCP before 4.1.3 defaults to client_secret_basic even without a secret
        # (PrefectHQ/fastmcp#5879), and pyproject.toml allows fastmcp>=4.1.0.
        kwargs["token_endpoint_auth_method"] = "none"  # noqa: S105
    if jwt_signing_key:
        kwargs["jwt_signing_key"] = jwt_signing_key
    if config.oidc_audience:
        kwargs["audience"] = config.oidc_audience

    logger.info(
        "oidc_auth enabled=true config_url=%s client_id=%s public_client=%s",
        config.oidc_config_url,
        config.oidc_client_id,
        str(not client_secret).lower(),
    )
    return OIDCProxy(**kwargs)


# ---------------------------------------------------------------------------
# Token passthrough — per-request ContextVar
# ---------------------------------------------------------------------------

_passthrough_token: ContextVar[str | None] = ContextVar("_passthrough_token", default=None)
_passthrough_basic: ContextVar[tuple[str, str] | None] = ContextVar("_passthrough_basic", default=None)


def set_passthrough_token(token: str) -> Token[str | None]:
    """Store the passthrough token for the current async task.

    Returns a :class:`contextvars.Token` that **must** be passed to
    :func:`reset_passthrough_token` when the request is done so that
    the value does not leak to subsequent requests sharing the same
    async context.
    """
    return _passthrough_token.set(token)


def reset_passthrough_token(token: Token[str | None]) -> None:
    """Restore the passthrough ContextVar to its previous value."""
    _passthrough_token.reset(token)


def get_passthrough_token() -> str | None:
    """Read the passthrough token for the current async task."""
    return _passthrough_token.get()


def set_passthrough_basic(credentials: tuple[str, str]) -> Token[tuple[str, str] | None]:
    """Store the passthrough (username, password) pair for the current async task."""
    return _passthrough_basic.set(credentials)


def reset_passthrough_basic(token: Token[tuple[str, str] | None]) -> None:
    """Restore the basic-passthrough ContextVar to its previous value."""
    _passthrough_basic.reset(token)


def get_passthrough_basic() -> tuple[str, str] | None:
    """Read the passthrough (username, password) pair for the current async task."""
    return _passthrough_basic.get()


_BEARER_PREFIX = "bearer "
_BASIC_PREFIX = "basic "


@contextmanager
def passthrough_credentials(header_value: str) -> Generator[None]:
    """Expose the credentials of a passthrough header until the block ends.

    Recognised header shapes:

    - ``Bearer <token>`` or raw token → stored in the token ContextVar.
    - ``Basic <base64(user:pass)>`` → decoded into a ``(user, pass)`` tuple
      and stored in the basic-auth ContextVar.

    Both ContextVars are reset at the end of the block, so values cannot leak
    between requests or tasks that share an async context.
    """
    token_reset = None
    basic_reset = None
    raw = header_value.strip()
    if raw[: len(_BASIC_PREFIX)].lower() == _BASIC_PREFIX:
        credentials = decode_basic(raw[len(_BASIC_PREFIX) :].strip())
        if credentials is not None:
            basic_reset = set_passthrough_basic(credentials)
    else:
        token = raw[len(_BEARER_PREFIX) :].strip() if raw[: len(_BEARER_PREFIX)].lower() == _BEARER_PREFIX else raw
        if token:
            token_reset = set_passthrough_token(token)
    try:
        yield
    finally:
        if token_reset is not None:
            reset_passthrough_token(token_reset)
        if basic_reset is not None:
            reset_passthrough_basic(basic_reset)


def decode_basic(encoded: str) -> tuple[str, str] | None:
    """Decode a Base64 ``Basic`` credential into ``(username, password)``.

    Returns ``None`` when the value is not valid Base64 or does not contain
    a ``:`` separator; the caller treats that as "no credential present".
    """
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (ValueError, binascii.Error, UnicodeDecodeError):
        return None
    user, sep, password = decoded.partition(":")
    if not sep:
        return None
    return user, password


# ---------------------------------------------------------------------------
# User identity from OIDC token
# ---------------------------------------------------------------------------

# Branch names: allow alphanumeric, hyphens, underscores, dots, slashes
_BRANCH_UNSAFE = re.compile(r"[^a-zA-Z0-9._/-]")
_COLLAPSE_HYPHENS = re.compile(r"-{2,}")
_DOUBLE_DOT = re.compile(r"\.{2,}")
_DOUBLE_SLASH = re.compile(r"/{2,}")
_SLASH_DOT = re.compile(r"/\.")
_DOT_LOCK_END = re.compile(r"\.lock$")


def sanitize_user_for_branch(raw: str) -> str:
    """Sanitize a user identity string for use in git branch names.

    Applies the rules from ``git check-ref-format``:
    - Replace characters not in ``[a-zA-Z0-9._/-]`` with hyphens.
    - Replace ``..`` sequences (forbidden in refs) with a single dot.
    - Replace ``/.`` sequences with ``/`` (refs cannot have components starting with ``.``).
    - Replace ``//`` sequences with a single slash (runs after ``/.`` removal
      so collapsed slashes can't be reintroduced).
    - Strip a trailing ``.lock`` suffix.
    - Strip leading/trailing dots, slashes, and hyphens.
    - Collapse runs of hyphens.

    Returns:
        Sanitized string safe for branch names, or ``"anonymous"`` if empty.
    """
    cleaned = _BRANCH_UNSAFE.sub("-", raw)
    cleaned = _DOUBLE_DOT.sub(".", cleaned)
    cleaned = _SLASH_DOT.sub("/", cleaned)
    cleaned = _DOUBLE_SLASH.sub("/", cleaned)
    cleaned = _DOT_LOCK_END.sub("", cleaned)
    cleaned = _COLLAPSE_HYPHENS.sub("-", cleaned)
    return cleaned.strip("-./") or "anonymous"


def get_user_from_token(claim: str = "email") -> str:
    """Extract user identity from the current OIDC access token.

    Uses FastMCP's ``get_access_token()`` to read the token from the
    request context. Returns ``"anonymous"`` when no token is available
    (e.g., stdio transport or mode=none).

    Args:
        claim: JWT claim to use for identity (default: ``email``).

    Returns:
        Sanitized user identity string, or ``"anonymous"`` when unavailable.
    """
    try:
        from fastmcp.server.middleware.authorization import get_access_token  # noqa: PLC0415

        token = get_access_token()
        if token is not None and token.claims:
            value = token.claims.get(claim) or token.claims.get("sub")
            if value:
                return sanitize_user_for_branch(str(value))
    except (ImportError, AttributeError, KeyError, TypeError):
        logger.debug("Failed to extract user from OIDC token", exc_info=True)
    return "anonymous"


# Claims that identify one user of the OIDC application when the token has no subject.
_OIDC_USER_CLAIMS = ("oid", "preferred_username", "email")
# The caller identities live only in this process's memory, so a per-process key is enough.
_CALLER_IDENTITY_KEY = secrets.token_bytes(32)


def get_caller_identity() -> str | None:
    """Return a stable, hashed identity for the authenticated caller, or ``None``.

    Used to keep per-caller state between tool calls when the MCP protocol has no
    session (2026-07-28 and later). Checked in order: the OIDC principal
    (client id, issuer, subject, as the MCP SDK's ``principal_components`` reads
    it for session ownership), the passthrough API token, then the passthrough
    Basic credentials. An OIDC token without a subject uses the first of
    ``oid``, ``preferred_username`` or ``email`` that it carries. With none of
    them it falls back to the token itself, because client id and issuer alone
    are the same for every user of the application; that identity changes when
    the token is refreshed, so the caller then gets a new branch. The value is an
    HMAC-SHA-256 digest under a key generated for this process, so neither
    secrets nor digests that could be brute-forced offline are held as dictionary
    keys. Returns ``None`` when the request carries no credentials (stdio
    transport or ``auth_mode=none``).
    """
    material: str | None = None
    try:
        from fastmcp.server.dependencies import get_access_token  # noqa: PLC0415
        from mcp.server.auth.provider import principal_components  # noqa: PLC0415

        token = get_access_token()
    except (ImportError, RuntimeError):
        token = None
    if token is not None:
        claims = token.claims or {}
        client_id, issuer, subject = principal_components(token)
        subject = subject or claims.get("sub")
        user_claim = next((name for name in _OIDC_USER_CLAIMS if claims.get(name)), None)
        if subject:
            material = "oidc:" + json.dumps([client_id, issuer, subject], default=str)
        elif user_claim is not None:
            material = "oidc:" + json.dumps([client_id, issuer, user_claim, claims[user_claim]], default=str)
        else:
            material = f"oidc-token:{token.token}"
    elif (passthrough_token := get_passthrough_token()) is not None:
        material = f"token:{passthrough_token}"
    elif (credentials := get_passthrough_basic()) is not None:
        material = "basic:" + json.dumps(list(credentials))
    if material is None:
        return None
    return hmac.new(_CALLER_IDENTITY_KEY, material.encode(), hashlib.sha256).hexdigest()
