"""Tests for the server lifespan: ``.env`` priming, startup validation and the shared client."""

from __future__ import annotations

import os
import shutil
import subprocess  # noqa: S404 - native Git only creates isolated test repositories
from typing import TYPE_CHECKING
from unittest.mock import patch

if TYPE_CHECKING:
    from collections.abc import Generator
    from pathlib import Path

import pytest

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.server import app_lifespan, mcp


@pytest.fixture(autouse=True)
def _force_none_auth_mode() -> Generator[None]:
    """Ensure the lifespan tests run with auth_mode='none' regardless of env."""
    with patch("infrahub_mcp.server._config", ServerConfig(auth_mode="none")):
        yield


class TestLifespanEnvPriming:
    async def test_dotenv_credentials_satisfy_validation(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A .env supplying both connection variables must get the server started.

        Covers the wiring — priming has to run inside ``app_lifespan`` *before*
        ``validate_startup()``, which is the whole point of the feature.
        """
        (tmp_path / ".env").write_text("INFRAHUB_ADDRESS=http://infrahub\nINFRAHUB_API_TOKEN=from-dotenv\n")
        monkeypatch.chdir(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            async with app_lifespan(mcp) as context:
                assert os.environ["INFRAHUB_ADDRESS"] == "http://infrahub"
                assert context.client is not None

    async def test_commented_token_placeholder_fails_startup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An unfilled ``INFRAHUB_API_TOKEN= # ...`` line must stop startup, not be sent as a token."""
        (tmp_path / ".env").write_text("INFRAHUB_ADDRESS=http://infrahub\nINFRAHUB_API_TOKEN= # fill me in\n")
        monkeypatch.chdir(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            with pytest.raises(RuntimeError, match="Authentication required"):
                async with app_lifespan(mcp):
                    pass

    async def test_commented_token_placeholder_allows_password_login(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A blank token placeholder next to a username and password must not count as a token."""
        (tmp_path / ".env").write_text(
            "INFRAHUB_ADDRESS=http://infrahub\n"
            "INFRAHUB_API_TOKEN= # fill me in\n"
            "INFRAHUB_USERNAME=alice\n"
            "INFRAHUB_PASSWORD=hunter2\n"
        )
        monkeypatch.chdir(tmp_path)
        with patch.dict(os.environ, {}, clear=True):
            async with app_lifespan(mcp) as context:
                assert context.client is not None
                assert context.client.config.password_authentication
                assert "X-INFRAHUB-KEY" not in context.client.headers


def _git(directory: Path, *args: str) -> None:
    """Create test fixtures with native Git, independent of the SDK's Dulwich reader."""
    executable = shutil.which("git")
    assert executable is not None
    subprocess.run(  # noqa: S603 - fixed executable and test-controlled arguments
        [executable, "-C", str(directory), *args],
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull},
    )


class TestLifespanGitBranch:
    @pytest.mark.parametrize("linked_worktree", [False, True], ids=["repository", "linked-worktree"])
    async def test_git_branch_reaches_real_sdk_client(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked_worktree: bool
    ) -> None:
        """The SDK's Git branch lookup must work when launched from either checkout layout."""
        _git(tmp_path, "init", "--initial-branch=sdk-branch")
        checkout = tmp_path
        expected_branch = "sdk-branch"
        if linked_worktree:
            _git(
                tmp_path,
                "-c",
                "user.name=Test",
                "-c",
                "user.email=test@example.invalid",
                "-c",
                f"core.hooksPath={os.devnull}",
                "commit",
                "--allow-empty",
                "--no-gpg-sign",
                "-m",
                "Test fixture",
            )
            checkout = tmp_path / "linked"
            expected_branch = "sdk-worktree"
            _git(tmp_path, "worktree", "add", "-b", expected_branch, str(checkout))
        monkeypatch.chdir(checkout)
        env = {
            "INFRAHUB_MCP_ENV_FILE": "",
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_API_TOKEN": "test-token",
            "INFRAHUB_DEFAULT_BRANCH": "fallback",
            "INFRAHUB_DEFAULT_BRANCH_FROM_GIT": "true",
        }

        with patch.dict(os.environ, env, clear=True):
            async with app_lifespan(mcp) as context:
                assert context.client is not None
                assert context.client.default_branch == expected_branch

    async def test_explicit_branch_does_not_require_or_create_git_repository(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        env = {
            "INFRAHUB_MCP_ENV_FILE": "",
            "INFRAHUB_ADDRESS": "http://infrahub",
            "INFRAHUB_API_TOKEN": "test-token",
            "INFRAHUB_DEFAULT_BRANCH": "configured-branch",
            "INFRAHUB_DEFAULT_BRANCH_FROM_GIT": "false",
        }

        with patch.dict(os.environ, env, clear=True):
            async with app_lifespan(mcp) as context:
                assert context.client is not None
                assert context.client.default_branch == "configured-branch"

        assert not (tmp_path / ".git").exists()
