"""Agent skills that the server serves through the MCP Skills extension (SEP-2640).

Each folder in ``read/`` or ``write/`` is one skill, with a ``SKILL.md`` file. A skill
that names a write tool belongs in ``write/``: ``server.py`` does not mount ``write_mcp``
in read-only mode, and its ``"write"`` tag hides it from OIDC callers without the write
scopes.
"""

from collections.abc import Sequence
from pathlib import Path
from typing import override

from fastmcp import FastMCP
from fastmcp.resources.base import Resource
from fastmcp.server.transforms import GetResourceNext, Transform
from fastmcp.skills.provider import SkillsDirectoryProvider
from fastmcp.utilities.versions import VersionSpec

_SKILLS_DIRECTORY = Path(__file__).parent


def _tag_write(resource: Resource) -> Resource:
    return resource.model_copy(update={"tags": {*resource.tags, "write"}})


class WriteTag(Transform):
    """Add the ``"write"`` tag to every resource, because ``SkillsDirectoryProvider`` cannot set tags."""

    @override
    async def list_resources(self, resources: Sequence[Resource]) -> Sequence[Resource]:
        return [_tag_write(resource) for resource in resources]

    @override
    async def get_resource(
        self, uri: str, call_next: GetResourceNext, *, version: VersionSpec | None = None
    ) -> Resource | None:
        resource = await call_next(uri, version=version)
        return None if resource is None else _tag_write(resource)


read_mcp: FastMCP = FastMCP(
    name="Infrahub Read Skills", providers=[SkillsDirectoryProvider(_SKILLS_DIRECTORY / "read")]
)

write_mcp: FastMCP = FastMCP(
    name="Infrahub Write Skills",
    providers=[SkillsDirectoryProvider(_SKILLS_DIRECTORY / "write")],
    transforms=[WriteTag()],
)
