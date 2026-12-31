"""Server configuration loaded from environment variables via pydantic-settings."""

from __future__ import annotations

import string
from typing import Literal

from pydantic import AliasChoices, AnyHttpUrl, Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from infrahub_mcp.constants import (
    _ALLOWED_PLACEHOLDERS,
    AUTH_MODE_OIDC,
)

AuthMode = Literal["none", "oidc", "token-passthrough", "basic-passthrough"]

_VALID_LOG_LEVELS = {"debug", "info", "warning", "error"}
_BRANCH_PATTERN_HELP = "Allowed placeholders are {date}, {hex}, {user}."


class ServerConfig(BaseSettings):
    """Immutable server configuration loaded from ``INFRAHUB_MCP_*`` environment variables.

    Each field is validated at construction time — instantiation fails fast
    with a clear message when an environment variable is malformed or a
    required combination is missing (e.g., OIDC mode without a config URL).

    Attributes:
        read_only: When True, write tools are hidden and GraphQL mutations are blocked.
        branch_pattern: Naming pattern for session branches. Supports ``{date}``, ``{hex}``,
            and ``{user}`` placeholders. If no placeholders are present it is treated as a
            fixed branch name. Defaults to ``mcp/session-{date}-{hex}``.
        max_branch_retries: Max collision retries for branch name generation (1-20).
        log_level: Logging verbosity (``debug``, ``info``, ``warning``, ``error``). ``debug`` adds
            tracebacks to the logged errors, and the content of each anonymous usage report to
            stderr, also with ``telemetry_optout``. At every level, the server writes a line to
            stderr at startup when usage reporting is on.
        rate_limit_rps: Max sustained requests per second (0 disables).
        rate_limit_burst: Token-bucket burst capacity (0 = auto, 2x ``rate_limit_rps``).
        retry_max_attempts: Max retry attempts for transient failures (0 disables).
        retry_base_delay: Initial delay between retries, in seconds.
        cache_enabled: Enable response caching for schema/list operations.
        cache_list_ttl: TTL in seconds for list operations (tools, resources, prompts).
        cache_read_ttl: TTL in seconds for read-resource and cacheable tool calls.
        otel_enabled: Enable OpenTelemetry tracing spans.
        prometheus_enabled: Expose Prometheus-format metrics at ``/metrics``.
        dereference_schemas: Dereference ``$ref`` in JSON schemas for client compatibility.
        schema_expand_peers: When True, schema detail responses inline one level of related
            peer schemas; when False, relationships are returned as flat peer references.
        ping_interval_ms: Ping interval in milliseconds for HTTP sessions (0 disables,
            max 300 000).
        auth_scopes_write: OAuth scopes required for write operations (comma-separated).
            Defaults to ``write``.
        auth_mode: Authentication mode (``none``, ``oidc``, ``token-passthrough``, or
            ``basic-passthrough``).
        oidc_config_url: OIDC discovery URL (required when ``auth_mode=oidc``).
        oidc_client_id: OAuth client ID (required when ``auth_mode=oidc``).
        oidc_client_secret: OAuth client secret for a confidential client. Leave empty
            for a public client and set ``oidc_jwt_signing_key`` instead.
        oidc_jwt_signing_key: Key that signs the tokens the server issues to MCP clients
            and encrypts its stored OAuth state. Required when ``oidc_client_secret`` is
            empty; when set, it replaces the key derived from the client secret. Must
            stay the same across restarts, or issued tokens stop working.
        oidc_base_url: Public URL where the MCP server is reachable (required when
            ``auth_mode=oidc``).
        oidc_audience: Token audience claim (optional).
        oidc_user_claim: JWT claim used for user identity (defaults to ``email``).
        token_passthrough_header: HTTP header carrying the per-request credential
            (Bearer token or Basic user:pass) when ``auth_mode`` is ``token-passthrough``
            or ``basic-passthrough``.
        schema_cache_enabled: Enable the process-wide hash-validated schema cache.
            Applies in every auth mode; passthrough modes benefit most, because their
            per-request client discards the SDK cache entirely. When False, the server
            falls back to the SDK's per-client cache only (the pre-feature baseline:
            refetched every request in passthrough modes, cached without revalidation
            for the process lifetime in the shared-client modes).
        schema_cache_ttl: Skip-window in seconds; while a cache entry's age is below
            this value, reads serve from cache without contacting Infrahub. Past this
            window, ``GET /api/schema/summary`` is consulted to validate the hash.
            In the passthrough modes the window applies within a request only: the
            first schema read of each request probes ``/api/schema/summary`` with the
            caller's own credential before anything is served from cache, so a
            rejected token fails that caller even when the entry is fresh, and a
            caller whose credential could not be checked is never served stale.
        schema_cache_max_consecutive_failures: After this many consecutive revalidation
            failures for a branch, the cache entry is marked unsafe and reads fail
            closed for that branch. Set to 0 to disable this circuit-break.
        schema_cache_max_staleness_seconds: Once revalidation for a branch has been
            failing for this many seconds, the cache entry is marked unsafe and
            reads fail closed for that branch. The clock runs from the first failed
            probe of the current failure streak, not from the last success, so
            idle time with no failed probe never counts: it bounds how long a
            branch is served stale during an outage, and a branch nobody read
            for a while is not failed closed by its first transient blip. Set to
            0 to disable.
        schema_cache_max_branches: Maximum number of branches held in the process-wide
            schema cache. Past this many, the least recently used entry is evicted;
            a later read of an evicted branch pays a cold fetch. Each entry holds one
            full ``BranchSchema`` plus that branch's GraphQL SDL, so this bounds the
            cache's worst-case memory. The default suits the session-branch pattern,
            where ``branch_pattern`` mints a fresh branch per session and every one of
            them would otherwise leave a schema behind for the life of the process.
            Set to 0 to disable the bound.
        task_timeout: Longest time in seconds that a tool call running as an MCP task
            waits for Infrahub. Past it, the tool returns what it knows and the agent
            can call it again. A finished result stays available for one more hour, unless
            10,000 newer tasks have started in a passthrough mode.
        telemetry_optout: When True, the server sends no anonymous usage reports. The server
            reads only its own setting: ``INFRAHUB_TELEMETRY_OPTOUT``, which turns off the
            usage reports of Infrahub itself, has no effect here.
        telemetry_endpoint: URL that receives the anonymous usage reports. Must be an
            ``http://`` or ``https://`` URL.
    """

    model_config = SettingsConfigDict(
        env_prefix="INFRAHUB_MCP_",
        case_sensitive=False,
        frozen=True,
        extra="ignore",
        populate_by_name=True,
    )

    read_only: bool = False
    branch_pattern: str = "mcp/session-{date}-{hex}"
    max_branch_retries: int = Field(default=5, ge=1, le=20)
    log_level: str = Field(
        default="info",
        validation_alias=AliasChoices("log_level", "INFRAHUB_MCP_LOG_LEVEL"),
    )
    rate_limit_rps: float = Field(default=0.0, ge=0.0, le=10_000.0, allow_inf_nan=False)
    rate_limit_burst: int = Field(default=0, ge=0)
    retry_max_attempts: int = Field(default=0, ge=0)
    retry_base_delay: float = Field(default=1.0, gt=0.0, allow_inf_nan=False)
    cache_enabled: bool = False
    cache_list_ttl: int = Field(default=300, ge=1)
    cache_read_ttl: int = Field(default=3600, ge=1)
    otel_enabled: bool = False
    prometheus_enabled: bool = False
    dereference_schemas: bool = False
    schema_expand_peers: bool = True
    ping_interval_ms: int = Field(default=0, ge=0, le=300_000)
    auth_scopes_write: str = "write"
    auth_mode: AuthMode = "none"
    oidc_config_url: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = Field(default="", repr=False)
    oidc_jwt_signing_key: str = Field(default="", repr=False)
    oidc_base_url: str = ""
    oidc_audience: str = ""
    oidc_user_claim: str = "email"
    token_passthrough_header: str = "Authorization"  # noqa: S105
    schema_cache_enabled: bool = True
    schema_cache_ttl: int = Field(default=30, ge=0)
    schema_cache_max_consecutive_failures: int = Field(default=10, ge=0)
    schema_cache_max_staleness_seconds: int = Field(default=900, ge=0)
    schema_cache_max_branches: int = Field(default=64, ge=0)
    task_timeout: int = Field(default=3600, ge=60, le=86_400)
    telemetry_optout: bool = False
    telemetry_endpoint: str = "https://telemetry.opsmill.cloud/infrahub-mcp"

    @property
    def log_level_debug(self) -> bool:
        """True when ``INFRAHUB_MCP_LOG_LEVEL=debug``."""
        return self.log_level.lower() == "debug"  # pylint: disable=no-member

    @field_validator("log_level", mode="before")
    @classmethod
    def _validate_log_level(cls, raw: object) -> str:
        value = str(raw).strip().lower()
        if value not in _VALID_LOG_LEVELS:
            msg = f"INFRAHUB_MCP_LOG_LEVEL must be one of {sorted(_VALID_LOG_LEVELS)}, got {value!r}."
            raise ValueError(msg)
        return value

    @field_validator("auth_mode", mode="before")
    @classmethod
    def _normalize_auth_mode(cls, raw: object) -> str:
        """Strip + lowercase the raw env value; Literal validation handles unknown values."""
        return str(raw).strip().lower()

    @field_validator("branch_pattern")
    @classmethod
    def _validate_branch_pattern(cls, pattern: str) -> str:
        try:
            parsed = list(string.Formatter().parse(pattern))
        except (ValueError, IndexError) as exc:
            msg = f"INFRAHUB_MCP_BRANCH_PATTERN has invalid syntax: {pattern!r}. {_BRANCH_PATTERN_HELP} Error: {exc}"
            raise ValueError(msg) from exc

        fields: list[str] = []
        for _, field_name, format_spec, conversion in parsed:
            if field_name is None:
                continue
            if format_spec or conversion is not None:
                msg = (
                    f"INFRAHUB_MCP_BRANCH_PATTERN must not use format specifiers or conversions: "
                    f"{pattern!r}. {_BRANCH_PATTERN_HELP} (no :spec, !conversion)"
                )
                raise ValueError(msg)
            fields.append(field_name)

        bad = sorted(set(fields) - _ALLOWED_PLACEHOLDERS)
        if bad:
            msg = (
                f"INFRAHUB_MCP_BRANCH_PATTERN contains unsupported placeholders: {pattern!r}. "
                f"Unknown: {bad}. {_BRANCH_PATTERN_HELP}"
            )
            raise ValueError(msg)
        return pattern

    @field_validator("telemetry_endpoint")
    @classmethod
    def _validate_telemetry_endpoint(cls, endpoint: str) -> str:
        try:
            return str(AnyHttpUrl(endpoint))
        except ValidationError as exc:
            msg = (
                f"INFRAHUB_MCP_TELEMETRY_ENDPOINT must be an http:// or https:// URL, got {endpoint!r}. "
                "To turn off usage reporting, set INFRAHUB_MCP_TELEMETRY_OPTOUT=true instead."
            )
            raise ValueError(msg) from exc


def _validate_auth_requirements(config: ServerConfig) -> None:
    """Enforce cross-field auth requirements that depend on external env vars.

    Not a pydantic model validator so that unit tests can construct
    ``ServerConfig(auth_mode="oidc")`` without having to stub every
    required OIDC field — the env-driven requirement lives at the
    :func:`load_config` boundary, not inside the model.
    """
    if config.auth_mode == AUTH_MODE_OIDC:
        missing = [
            name
            for name, value in (
                ("INFRAHUB_MCP_OIDC_CONFIG_URL", config.oidc_config_url),
                ("INFRAHUB_MCP_OIDC_CLIENT_ID", config.oidc_client_id),
                ("INFRAHUB_MCP_OIDC_BASE_URL", config.oidc_base_url),
            )
            if not value.strip()
        ]
        # FastMCP's OIDCProxy signs its own tokens with a key derived from the client
        # secret, so a public client (no secret) must supply that key explicitly.
        if not config.oidc_client_secret.strip() and not config.oidc_jwt_signing_key.strip():
            missing.append("INFRAHUB_MCP_OIDC_CLIENT_SECRET (or INFRAHUB_MCP_OIDC_JWT_SIGNING_KEY for a public client)")
        if missing:
            msg = (
                f"OIDC auth mode requires these environment variables: {', '.join(missing)}. "
                "See https://docs.opsmill.com for configuration details."
            )
            raise ValueError(msg)


def load_config() -> ServerConfig:
    """Load and validate server configuration from environment variables."""
    config = ServerConfig()
    _validate_auth_requirements(config)
    return config
