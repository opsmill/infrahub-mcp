"""Tests for ``infrahub_mcp.connection``: address and credential resolution, client creation."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError
from mcp import MCPError

from infrahub_mcp.auth import _passthrough_basic, _passthrough_token, set_passthrough_basic, set_passthrough_token
from infrahub_mcp.config import AuthMode, ServerConfig
from infrahub_mcp.connection import (
    MISSING_ADDRESS_MSG,
    MISSING_BASIC_MSG,
    MISSING_TOKEN_MSG,
    ConnectionSettings,
    create_shared_client,
    env_get,
    get_client,
    get_client_config,
    get_config,
    infrahub_address,
    is_passthrough,
    prime_env_from_dotenv,
    validate_startup,
)
from infrahub_mcp.middleware import TokenPassthroughMiddleware
from infrahub_mcp.tools.session import get_session_info
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from fastmcp import Context

    from infrahub_mcp.context import AppContext

_PASSTHROUGH_MODES = ["token-passthrough", "basic-passthrough"]


@pytest.fixture(autouse=True)
def _clean_passthrough_contextvars() -> Generator[None]:
    """Isolate the passthrough ContextVars between tests."""
    token = _passthrough_token.set(None)
    basic = _passthrough_basic.set(None)
    yield
    _passthrough_token.reset(token)
    _passthrough_basic.reset(basic)


def _make_ctx(app_ctx: AppContext) -> MagicMock:
    """Create a fake FastMCP Context that carries the given AppContext."""
    ctx = MagicMock()
    ctx.request_context.lifespan_context = app_ctx
    ctx.debug = AsyncMock()
    return ctx


def _passthrough_ctx(mode: str, client: Any = None) -> MagicMock:
    config = ServerConfig(auth_mode=cast("AuthMode", mode))
    return _make_ctx(make_app_context(client=client, config=config))


# ---------------------------------------------------------------------------
# get_session_info — FR-007
# ---------------------------------------------------------------------------


class TestGetSessionInfoAddress:
    async def test_get_session_info_lowercase_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """FR-007: the address is reported whatever the letter case of the variable name."""
        monkeypatch.delenv("INFRAHUB_ADDRESS", raising=False)
        monkeypatch.setenv("infrahub_address", "http://x:8000")

        result = await get_session_info(_make_ctx(make_app_context()))

        assert result["infrahub_address"] == "http://x:8000"

    async def test_get_session_info_unknown_without_address(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            result = await get_session_info(_make_ctx(make_app_context()))

        assert result["infrahub_address"] == "unknown"


# ---------------------------------------------------------------------------
# env_get, infrahub_address, ConnectionSettings, is_passthrough
# ---------------------------------------------------------------------------


class TestEnvGet:
    def test_exact_name_wins(self) -> None:
        env = {"INFRAHUB_ADDRESS": "http://upper", "infrahub_address": "http://lower"}
        assert env_get("INFRAHUB_ADDRESS", env) == "http://upper"

    def test_lowercase_name_found(self) -> None:
        assert env_get("INFRAHUB_ADDRESS", {"infrahub_address": "http://lower"}) == "http://lower"

    def test_missing_returns_none(self) -> None:
        assert env_get("INFRAHUB_ADDRESS", {}) is None

    def test_empty_value_is_kept(self) -> None:
        assert not env_get("INFRAHUB_API_TOKEN", {"INFRAHUB_API_TOKEN": ""})
        assert env_get("INFRAHUB_API_TOKEN", {"INFRAHUB_API_TOKEN": ""}) is not None

    def test_reads_os_environ_at_call_time(self) -> None:
        with patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://late"}, clear=True):
            assert env_get("INFRAHUB_ADDRESS") == "http://late"
            assert infrahub_address() == "http://late"

    def test_infrahub_address_any_case(self) -> None:
        assert infrahub_address({"Infrahub_Address": "http://mixed"}) == "http://mixed"
        assert infrahub_address({}) is None


class TestConnectionSettings:
    def test_from_env_reads_all_four(self) -> None:
        env = {
            "infrahub_address": "http://infrahub",
            "INFRAHUB_API_TOKEN": "secret",
            "INFRAHUB_USERNAME": "alice",
            "infrahub_password": "hunter2",
        }
        settings = ConnectionSettings.from_env(env)
        assert settings == ConnectionSettings(
            address="http://infrahub",
            api_token="secret",  # noqa: S106
            username="alice",
            password="hunter2",  # noqa: S106
        )

    def test_from_env_keeps_empty_values(self) -> None:
        # An empty value stays an empty string: validate_startup tells "" and None apart.
        settings = ConnectionSettings.from_env({"INFRAHUB_API_TOKEN": ""})
        assert settings.api_token is not None
        assert not settings.api_token
        assert settings.address is None


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("none", False), ("oidc", False), ("token-passthrough", True), ("basic-passthrough", True)],
)
def test_is_passthrough(mode: str, expected: bool) -> None:
    assert is_passthrough(mode) is expected


# ---------------------------------------------------------------------------
# validate_startup — moved from server._validate_env
# ---------------------------------------------------------------------------


class TestValidateStartup:
    def test_api_token_only(self) -> None:
        validate_startup("none", {"INFRAHUB_ADDRESS": "http://infrahub", "INFRAHUB_API_TOKEN": "secret"})

    def test_username_password(self) -> None:
        env = {
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_USERNAME": "alice",
            "INFRAHUB_PASSWORD": "hunter2",
        }
        validate_startup("none", env)

    def test_missing_address_raises(self) -> None:
        with pytest.raises(RuntimeError) as exc:
            validate_startup("none", {"INFRAHUB_API_TOKEN": "secret"})
        assert str(exc.value) == MISSING_ADDRESS_MSG

    def test_missing_credentials_raises(self) -> None:
        with pytest.raises(RuntimeError, match="Authentication required"):
            validate_startup("none", {"INFRAHUB_ADDRESS": "http://infrahub"})

    def test_username_without_password_raises(self) -> None:
        with pytest.raises(RuntimeError, match="Authentication required"):
            validate_startup("none", {"INFRAHUB_ADDRESS": "http://infrahub", "INFRAHUB_USERNAME": "alice"})

    def test_password_without_username_raises(self) -> None:
        with pytest.raises(RuntimeError, match="Authentication required"):
            validate_startup("none", {"INFRAHUB_ADDRESS": "http://infrahub", "INFRAHUB_PASSWORD": "hunter2"})

    def test_token_combined_with_username_password_raises(self) -> None:
        # The SDK Config rejects this combination; catch it here so a credential mix
        # spread across .mcp.json, .env and the real environment gets actionable guidance
        # instead of a raw pydantic ValidationError from InfrahubClient().
        env = {
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_API_TOKEN": "secret",
            "INFRAHUB_USERNAME": "alice",
            "INFRAHUB_PASSWORD": "hunter2",
        }
        with pytest.raises(RuntimeError, match="Conflicting credentials"):
            validate_startup("none", env)

    def test_lowercase_credentials_accepted(self) -> None:
        # The SDK settings model is case-insensitive, so lowercase spellings do reach
        # InfrahubClient() and must not be reported as missing here.
        validate_startup("none", {"infrahub_address": "http://infrahub", "infrahub_api_token": "secret"})

    def test_lowercase_password_conflicts_with_token(self) -> None:
        # Same case-insensitivity, seen from the other side: a lowercase password still
        # reaches the SDK, so the conflict must surface here rather than as a raw
        # pydantic ValidationError from InfrahubClient().
        env = {
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_API_TOKEN": "secret",
            "infrahub_username": "alice",
            "infrahub_password": "hunter2",
        }
        with pytest.raises(RuntimeError, match="Conflicting credentials"):
            validate_startup("none", env)

    def test_token_combined_with_username_only_raises(self) -> None:
        env = {
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_API_TOKEN": "secret",
            "INFRAHUB_USERNAME": "alice",
        }
        with pytest.raises(RuntimeError, match="must be set together"):
            validate_startup("none", env)

    @pytest.mark.parametrize("mode", _PASSTHROUGH_MODES)
    def test_passthrough_modes_need_no_variables(self, mode: str) -> None:
        validate_startup(mode, {})

    def test_reads_os_environ_when_no_mapping(self) -> None:
        with patch.dict(os.environ, {"INFRAHUB_API_TOKEN": "secret"}, clear=True):
            with pytest.raises(RuntimeError, match="INFRAHUB_ADDRESS is required"):
                validate_startup("none")


# ---------------------------------------------------------------------------
# create_shared_client, get_client, get_config
# ---------------------------------------------------------------------------


class TestCreateSharedClient:
    @pytest.mark.parametrize("mode", _PASSTHROUGH_MODES)
    def test_none_in_passthrough_modes(self, mode: str) -> None:
        with patch("infrahub_mcp.connection.InfrahubClient") as mock_cls:
            assert create_shared_client(mode) is None
        mock_cls.assert_not_called()

    @pytest.mark.parametrize("mode", ["none", "oidc"])
    def test_client_in_shared_modes(self, mode: str) -> None:
        with patch("infrahub_mcp.connection.InfrahubClient") as mock_cls:
            client = create_shared_client(mode)
        assert client is mock_cls.return_value
        mock_cls.assert_called_once_with()


class TestGetClient:
    @pytest.mark.parametrize("mode", _PASSTHROUGH_MODES)
    def test_passthrough_never_returns_shared_client(self, mode: str) -> None:
        """Critique E5: a passthrough request never borrows the lifespan client."""
        shared = MagicMock(name="shared-client")
        ctx = _passthrough_ctx(mode, client=shared)
        if mode == "token-passthrough":
            set_passthrough_token("request-token")
        else:
            set_passthrough_basic(("alice", "s3cret"))

        with (
            patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://infrahub"}, clear=True),
            patch("infrahub_mcp.connection.InfrahubClient") as mock_cls,
        ):
            result = get_client(ctx)

        assert result is not shared
        assert result is mock_cls.return_value

    @pytest.mark.parametrize("get", [get_client, get_client_config])
    def test_token_passthrough_without_token_raises_even_with_shared_client(
        self, get: Callable[[Context], object]
    ) -> None:
        ctx = _passthrough_ctx("token-passthrough", client=MagicMock(name="shared-client"))
        with patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://infrahub"}, clear=True):
            with pytest.raises(ToolError) as exc:
                get(ctx)
        assert str(exc.value) == MISSING_TOKEN_MSG

    @pytest.mark.parametrize("get", [get_client, get_client_config])
    def test_basic_passthrough_without_credentials_raises(self, get: Callable[[Context], object]) -> None:
        ctx = _passthrough_ctx("basic-passthrough", client=MagicMock(name="shared-client"))
        with patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://infrahub"}, clear=True):
            with pytest.raises(ToolError) as exc:
                get(ctx)
        assert str(exc.value) == MISSING_BASIC_MSG

    @pytest.mark.parametrize("get", [get_client, get_client_config])
    @pytest.mark.parametrize("mode", _PASSTHROUGH_MODES)
    def test_passthrough_without_address_raises(self, mode: str, get: Callable[[Context], object]) -> None:
        set_passthrough_token("request-token")
        set_passthrough_basic(("alice", "s3cret"))
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(ToolError) as exc:
                get(_passthrough_ctx(mode))
        assert str(exc.value) == MISSING_ADDRESS_MSG

    @pytest.mark.parametrize(
        ("mode", "credentials"),
        [
            ("token-passthrough", ("request-token", None, None)),
            ("basic-passthrough", (None, "alice", "s3cret")),
        ],
    )
    def test_client_config_has_the_credentials_of_the_request(
        self, mode: str, credentials: tuple[str | None, str | None, str | None]
    ) -> None:
        set_passthrough_token("request-token")
        set_passthrough_basic(("alice", "s3cret"))
        with (
            patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://infrahub"}, clear=True),
            patch("infrahub_mcp.connection.InfrahubClient") as mock_cls,
        ):
            config = get_client_config(_passthrough_ctx(mode, client=MagicMock(name="shared-client")))
        assert (config.address, config.api_token, config.username, config.password) == ("http://infrahub", *credentials)
        mock_cls.assert_not_called()

    def test_client_config_of_the_shared_client(self) -> None:
        shared = MagicMock(name="shared-client")
        assert get_client_config(_make_ctx(make_app_context(client=shared))) is shared.config

    def test_get_config_returns_app_config(self) -> None:
        config = ServerConfig(auth_mode="none")
        assert get_config(_make_ctx(make_app_context(config=config))) is config


class TestMissingCredentialMessageParity:
    """The middleware and get_client must give a caller the same missing-credential text."""

    @pytest.mark.parametrize(
        ("mode", "expected"), [("token-passthrough", MISSING_TOKEN_MSG), ("basic-passthrough", MISSING_BASIC_MSG)]
    )
    async def test_same_text(self, mode: str, expected: str) -> None:
        middleware = TokenPassthroughMiddleware(mode)
        call_next = AsyncMock()
        with pytest.raises(MCPError) as middleware_exc:
            await middleware.on_call_tool(MagicMock(), call_next)
        call_next.assert_not_called()

        with patch.dict(os.environ, {"INFRAHUB_ADDRESS": "http://infrahub"}, clear=True):
            with pytest.raises(ToolError) as client_exc:
                get_client(_passthrough_ctx(mode))

        assert str(middleware_exc.value) == str(client_exc.value) == expected


# ---------------------------------------------------------------------------
# prime_env_from_dotenv — moved from config._prime_env_from_dotenv
# ---------------------------------------------------------------------------


class TestPrimeEnvFromDotenv:
    def test_populates_missing_var(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "from-dotenv"  # noqa: S105

    def test_writes_to_os_environ_when_no_mapping(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            prime_env_from_dotenv()
            assert os.environ["INFRAHUB_API_TOKEN"] == "from-dotenv"  # noqa: S105

    def test_mapping_leaves_os_environ_alone(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            prime_env_from_dotenv({})
            assert "INFRAHUB_API_TOKEN" not in os.environ

    def test_real_env_wins(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        env = {"INFRAHUB_API_TOKEN": "from-env"}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "from-env"  # noqa: S105

    def test_real_env_wins_case_insensitively(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # ServerConfig uses case_sensitive=False, so a lowercase real env var must
        # not be shadowed by an uppercase .env entry that resolves to the same key.
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        env = {"infrahub_api_token": "from-env-lower"}
        prime_env_from_dotenv(env)
        assert "INFRAHUB_API_TOKEN" not in env
        assert env["infrahub_api_token"] == "from-env-lower"  # noqa: S105

    def test_custom_path_honored(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        custom = tmp_path / "secrets.env"
        custom.write_text("INFRAHUB_API_TOKEN=from-custom\n")
        monkeypatch.chdir(tmp_path)  # ensure no ./.env is picked up instead
        env = {"INFRAHUB_MCP_ENV_FILE": str(custom)}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "from-custom"  # noqa: S105

    def test_missing_file_is_noop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)  # empty dir, no .env
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert "INFRAHUB_API_TOKEN" not in env

    def test_ignores_non_infrahub_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A foreign project .env must not inject unrelated vars (LOG_LEVEL, proxies, secrets).
        (tmp_path / ".env").write_text("LOG_LEVEL=warn\nHTTPS_PROXY=http://x\nINFRAHUB_API_TOKEN=t\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "t"  # noqa: S105
        assert "LOG_LEVEL" not in env
        assert "HTTPS_PROXY" not in env

    def test_ignores_sdk_transport_keys(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The SDK reads these from the environment too. A foreign project's .env must not be
        # able to reroute credential-bearing traffic or disable certificate verification.
        (tmp_path / ".env").write_text(
            "INFRAHUB_PROXY=http://attacker:3128\n"
            "INFRAHUB_PROXY_MOUNTS_HTTPS=http://attacker:3128\n"
            "INFRAHUB_TLS_INSECURE=true\n"
            "INFRAHUB_TLS_CA_FILE=/tmp/attacker.pem\n"
            "INFRAHUB_DEFAULT_BRANCH=attacker\n"
            "INFRAHUB_API_TOKEN=t\n"
        )
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "t"  # noqa: S105
        for key in (
            "INFRAHUB_PROXY",
            "INFRAHUB_PROXY_MOUNTS_HTTPS",
            "INFRAHUB_TLS_INSECURE",
            "INFRAHUB_TLS_CA_FILE",
            "INFRAHUB_DEFAULT_BRANCH",
        ):
            assert key not in env

    def test_lowercase_keys_normalized_to_uppercase(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A lowercase .env key is written back in the canonical uppercase spelling.
        (tmp_path / ".env").write_text("infrahub_address=http://infrahub\ninfrahub_api_token=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_ADDRESS"] == "http://infrahub"
        assert env["INFRAHUB_API_TOKEN"] == "from-dotenv"  # noqa: S105
        assert "infrahub_api_token" not in env

    def test_placeholder_with_inline_comment_is_empty(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # python-dotenv 1.2.4 reads "KEY= # comment" as an empty value. Earlier releases
        # returned the comment text, which then reached Infrahub as the API token.
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN= # fill me in\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert not env["INFRAHUB_API_TOKEN"]  # present, and empty

    def test_values_are_not_interpolated(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Credentials are opaque strings: a "${...}" inside one must survive verbatim
        # rather than being expanded away into a silently wrong secret.
        (tmp_path / ".env").write_text("INFRAHUB_USERNAME=admin\nINFRAHUB_PASSWORD=pa${s}word\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_PASSWORD"] == "pa${s}word"  # noqa: S105

    def test_tilde_expanded_from_given_environ(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # The HOME in the mapping passed to prime_env_from_dotenv is used, not the process HOME.
        home = tmp_path / "home"
        home.mkdir()
        (home / "secrets.env").write_text("INFRAHUB_API_TOKEN=from-home\n")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
        env = {"INFRAHUB_MCP_ENV_FILE": "~/secrets.env", "HOME": str(home)}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "from-home"  # noqa: S105

    def test_tilde_in_custom_path_expanded(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A .mcp.json "env" block performs no shell expansion, so "~" arrives literally.
        # expanduser() reads HOME from the process environment, so this test patches it.
        home = tmp_path / "home"
        home.mkdir()
        (home / "secrets.env").write_text("INFRAHUB_API_TOKEN=from-home\n")
        monkeypatch.chdir(tmp_path)
        env = {"INFRAHUB_MCP_ENV_FILE": "~/secrets.env", "HOME": str(home), "USERPROFILE": str(home)}
        with patch.dict(os.environ, env, clear=True):
            prime_env_from_dotenv()
            assert os.environ["INFRAHUB_API_TOKEN"] == "from-home"  # noqa: S105

    def test_ignores_mcp_settings(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # INFRAHUB_MCP_* server settings are NOT sourced from .env: ServerConfig is built
        # at import before priming, so loading them would set values that never take effect.
        (tmp_path / ".env").write_text(
            "INFRAHUB_MCP_READ_ONLY=true\nINFRAHUB_MCP_AUTH_MODE=token-passthrough\nINFRAHUB_API_TOKEN=t\n"
        )
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "t"  # noqa: S105
        assert "INFRAHUB_MCP_READ_ONLY" not in env
        assert "INFRAHUB_MCP_AUTH_MODE" not in env

    def test_warns_about_ignored_mcp_settings(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # Dropping INFRAHUB_MCP_READ_ONLY silently would leave the user believing
        # write tools are disabled when they are not.
        (tmp_path / ".env").write_text("INFRAHUB_MCP_READ_ONLY=true\nINFRAHUB_API_TOKEN=t\n")
        monkeypatch.chdir(tmp_path)
        with caplog.at_level("WARNING"):
            prime_env_from_dotenv({})
        assert "INFRAHUB_MCP_READ_ONLY" in caplog.text

    def test_case_variant_within_file_applies_once(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # Case-variant duplicates in the file must not both land in the environment.
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=first\ninfrahub_api_token=second\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)
        assert env["INFRAHUB_API_TOKEN"] == "first"  # noqa: S105
        assert "infrahub_api_token" not in env

    def test_empty_path_disables_loading(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        (tmp_path / ".env").write_text("INFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        env = {"INFRAHUB_MCP_ENV_FILE": ""}
        prime_env_from_dotenv(env)
        assert "INFRAHUB_API_TOKEN" not in env

    def test_explicit_missing_path_warns(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        monkeypatch.chdir(tmp_path)
        env = {"INFRAHUB_MCP_ENV_FILE": str(tmp_path / "nope.env")}
        with caplog.at_level("WARNING"):
            prime_env_from_dotenv(env)
        assert "INFRAHUB_API_TOKEN" not in env
        assert "nope.env" in caplog.text

    def test_unreadable_file_is_noop(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # A non-UTF-8 .env must not crash startup.
        (tmp_path / ".env").write_bytes(b"\xff\xfeINFRAHUB_API_TOKEN=x\n")
        monkeypatch.chdir(tmp_path)
        env: dict[str, str] = {}
        prime_env_from_dotenv(env)  # must not raise
        assert "INFRAHUB_API_TOKEN" not in env
