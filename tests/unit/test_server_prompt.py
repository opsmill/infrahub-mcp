import re
from unittest.mock import patch

import pytest
from mcp.types import TextContent

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.mcp_events import _EVENT_TYPES
from infrahub_mcp.middleware import WRITE_TAG
from infrahub_mcp.server import infrahub_agent, mcp


def test_infrahub_agent_prompt_returns_content() -> None:
    result = infrahub_agent()
    assert isinstance(result, str)
    assert len(result) > 100
    assert "infrahub://schema" in result
    assert "get_nodes" in result
    assert "node_upsert" in result
    assert "session branch" in result


@pytest.mark.parametrize("read_only", [False, True])
async def test_infrahub_agent_prompt_names_exactly_the_tools_of_the_server(read_only: bool) -> None:
    tools = {tool.name: WRITE_TAG in tool.tags for tool in await mcp.list_tools()}
    offered = {name for name, writes in tools.items() if not (read_only and writes)}

    with patch("infrahub_mcp.server._config", ServerConfig(read_only=read_only)):
        prompt = infrahub_agent()

    assert tools.keys() & set(re.findall(r"\w+", prompt)) == offered


@pytest.mark.parametrize("read_only", [False, True])
def test_infrahub_agent_prompt_names_an_event_of_the_server_for_its_proposed_change(read_only: bool) -> None:
    """An agent that cannot write has no proposed change whose merge it waits for."""
    with patch("infrahub_mcp.server._config", ServerConfig(read_only=read_only)):
        named = set(re.findall(r"infrahub\.\w+\.\w+", infrahub_agent()))

    assert named == (set() if read_only else {"infrahub.proposed_change.merged"})
    assert named <= _EVENT_TYPES.keys()


@pytest.mark.parametrize(
    ("prompt", "arguments"), [("infrahub_agent", {}), ("make_infra_change", {"description": "Add a site"})]
)
async def test_prompt_subscribes_to_the_merge_before_it_waits_for_the_checks(
    prompt: str, arguments: dict[str, str]
) -> None:
    """The subscription does not report a merge that happens before it, for example during the wait."""
    content = (await mcp.render_prompt(prompt, arguments)).messages[0].content
    assert isinstance(content, TextContent)
    steps = (
        "Call `propose_changes",
        "infrahub.proposed_change.merged",
        "read the `state`",
        "Call `wait_for_proposed_change_checks",
    )

    positions = [content.text.index(step) for step in steps]
    assert positions == sorted(positions)
