"""Agent skills: which caller can obtain which skill, and whether the skill texts match the server (#262).

``server.py`` reads its configuration once at import time, so each case imports the server
in a fresh interpreter, as in ``test_read_only_prompts.py``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess  # noqa: S404 - runs the server in a child process to test startup config
import sys
from pathlib import Path
from typing import Any, Literal

import pytest
from fastmcp import FastMCP
from fastmcp.skills import Skill
from fastmcp.skills.provider import SkillCatalogProvider

import infrahub_mcp
from infrahub_mcp.errors import check_graphql_document
from infrahub_mcp.server import mcp
from infrahub_mcp.skills.skills import WriteTag, write_mcp

_READ_SKILL = "answer-infra-question"
_WRITE_SKILL = "make-infra-change"

# Lists, for each token in argv, the skills that each route gives to the caller. The requests go
# through the HTTP app of the server. In OIDC mode, local tokens replace the login at the
# identity provider; the authorization middleware is the one that the server configures.
_LIST_SKILLS = """
import asyncio, json, sys
import fastmcp.server.auth
from fastmcp.server.auth.providers.jwt import StaticTokenVerifier
from fastmcp.skills.client import SkillsClientExtension
from fastmcp.utilities.tests import asgi_client
from mcp.shared.exceptions import MCPError

fastmcp.server.auth.OIDCProxy = lambda **_: StaticTokenVerifier({
    "reader": {"client_id": "reader", "scopes": ["read"]},
    "writer": {"client_id": "writer", "scopes": ["read", "write"]},
})
from infrahub_mcp.server import mcp

async def obtained(call, uri):
    try:
        await call(uri)
        return True
    except MCPError:
        return False

async def routes(token):
    async with asgi_client(mcp, auth=token, extensions=[SkillsClientExtension()]) as client:
        assert "io.modelcontextprotocol/tasks" in client.server_capabilities.extensions
        names = ["answer-infra-question", "make-infra-change"]
        found = {
            "resources/list": {r.uri.split("/")[2] for r in await client.list_resources() if r.uri.startswith("skill:")},
            "SKILL.md": [n for n in names if await obtained(client.read_resource, f"skill://{n}/SKILL.md")],
            "_manifest": [n for n in names if await obtained(client.read_resource, f"skill://{n}/_manifest")],
        }
        if "io.modelcontextprotocol/skills" in client.server_capabilities.extensions:
            found["skills/list"] = [skill.frontmatter.name for skill in await client.list_skills()]
            found["skills/get"] = [n for n in names if await obtained(client.get_skill, f"skill://{n}/SKILL.md")]
        return {route: sorted(skills) for route, skills in found.items()}

async def main():
    print(json.dumps({token: await routes(token or None) for token in sys.argv[1:]}))

asyncio.run(main())
"""


def _skills_by_route(*tokens: str, **config: str) -> dict[str, dict[str, list[str]]]:
    # Drop inherited Infrahub settings so a developer's exported environment cannot
    # change how the child server starts.
    env = {
        **{key: value for key, value in os.environ.items() if not key.startswith("INFRAHUB_")},
        "INFRAHUB_ADDRESS": "http://infrahub.invalid",
        "INFRAHUB_API_TOKEN": "unused",
        "INFRAHUB_MCP_ENV_FILE": "",
        **{f"INFRAHUB_MCP_{key}": value for key, value in config.items()},
    }
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", _LIST_SKILLS, *tokens], env=env, capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def _every_route(*skills: str) -> dict[str, list[str]]:
    routes = ("resources/list", "SKILL.md", "_manifest", "skills/list", "skills/get")
    return {route: list(skills) for route in routes}


def test_no_skill_and_no_extension_by_default() -> None:
    # Without the extension in the server capabilities, the two skills/* routes are absent.
    assert _skills_by_route("") == {"": {"resources/list": [], "SKILL.md": [], "_manifest": []}}


@pytest.mark.parametrize(
    ("read_only", "skills"),
    [("false", (_READ_SKILL, _WRITE_SKILL)), ("true", (_READ_SKILL,))],
    ids=["write-mode", "read-only"],
)
def test_write_skill_offered_only_with_write_tools(read_only: str, skills: tuple[str, ...]) -> None:
    assert _skills_by_route("", SKILLS_ENABLED="true", READ_ONLY=read_only) == {"": _every_route(*skills)}


def test_oidc_caller_needs_the_write_scope_for_the_write_skill() -> None:
    # The writer goes first and the cache is on, so a cached answer must not reach the reader.
    routes = _skills_by_route(
        "writer",
        "reader",
        SKILLS_ENABLED="true",
        CACHE_ENABLED="true",
        AUTH_MODE="oidc",
        OIDC_CONFIG_URL="https://idp.invalid/.well-known/openid-configuration",
        OIDC_CLIENT_ID="client",
        OIDC_CLIENT_SECRET="secret",  # noqa: S106
        OIDC_BASE_URL="https://mcp.invalid",
    )
    assert routes == {"writer": _every_route(_READ_SKILL, _WRITE_SKILL), "reader": _every_route(_READ_SKILL)}


async def test_write_tag_does_not_depend_on_the_skill_name() -> None:
    skill = Skill(name="any-name", description="Any skill.", instructions="Any text.")
    other = FastMCP("test", providers=[SkillCatalogProvider([skill])], transforms=[WriteTag()])

    for server in (other, write_mcp):
        listed = await server.list_resources()
        read = [await server.get_resource(str(resource.uri)) for resource in listed]
        assert listed
        assert all(resource is not None and "write" in resource.tags for resource in (*listed, *read))


# ---------------------------------------------------------------------------
# The skill texts name only what the server has
# ---------------------------------------------------------------------------

_PACKAGE = Path(infrahub_mcp.__file__).parent


def _texts(folder: str) -> dict[str, str]:
    files = (_PACKAGE / "skills" / folder).rglob("SKILL.md")
    return {path.parent.name: path.read_text(encoding="utf-8") for path in files}


_READ_TEXTS = _texts("read")
_WRITE_TEXTS = _texts("write")
# Fields of tool results that the skills name. The server does not publish them in a schema.
_RESULT_FIELDS = {
    "cardinality",
    "count",
    "created",
    "finished",
    "has_more",
    "index",
    "message",
    "next_offset",
    "optional",
    "result",
    "run_id",
    "session_branch",
    "skipped_attributes",
    "state",
    "total_count",
}


async def _tools() -> dict[str, Any]:
    return {tool.name: tool for tool in await mcp.list_tools()}


@pytest.mark.parametrize("skill", [*_READ_TEXTS, *_WRITE_TEXTS])
async def test_skill_names_only_what_the_server_has(skill: str) -> None:
    # The code blocks hold GraphQL, whose names come from the schema of the Infrahub instance.
    text = re.sub(r"```.*?```", "", (_READ_TEXTS | _WRITE_TEXTS)[skill], flags=re.DOTALL)
    parameters = {name: set(tool.parameters["properties"]) for name, tool in (await _tools()).items()}

    calls = re.findall(r"`([a-z_]+)\((.*?)\)`", text)
    assert calls
    for tool, arguments in calls:
        assert tool in parameters
        assert set(re.findall(r"(\w+)=", arguments)) <= parameters[tool], tool

    # Every name with an underscore, and every other single word in backticks.
    names = set(re.findall(r"\b[a-z]+(?:_[a-z]+)+\b|(?<=`)[a-z]+(?=`)", text))
    assert names <= set(parameters).union(_RESULT_FIELDS, *parameters.values())

    uris = {str(resource.uri) for resource in await mcp.list_resources()}
    assert set(re.findall(r"infrahub://[\w/-]+", text)) <= uris


@pytest.mark.parametrize(("operation", "texts"), [("query", _READ_TEXTS), ("mutation", _WRITE_TEXTS)])
def test_server_accepts_the_graphql_examples(operation: Literal["query", "mutation"], texts: dict[str, str]) -> None:
    examples = re.findall(r"```graphql\n(.*?)```", "".join(texts.values()), flags=re.DOTALL)
    assert examples
    for example in examples:
        check_graphql_document(example, allow=operation)


def test_result_fields_exist_in_the_code() -> None:
    code = "".join(path.read_text(encoding="utf-8") for path in _PACKAGE.rglob("*.py"))
    assert not {field for field in _RESULT_FIELDS if f'"{field}"' not in code}


async def test_read_skills_name_no_write_tool() -> None:
    write_tools = {name for name, tool in (await _tools()).items() if "write" in tool.tags}
    assert write_tools
    assert write_tools.isdisjoint(re.findall(r"\w+", "".join(_READ_TEXTS.values())))
