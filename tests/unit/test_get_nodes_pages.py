"""Check which nodes get_nodes returns for each limit and offset.

The tests use the real SDK client, with a requester that stands in for Infrahub, because the SDK
decides how many requests it sends, and the limit and the offset of each one.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

import httpx
import pytest
import toon
from infrahub_sdk import Config, InfrahubClient

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.tools.nodes import get_nodes
from tests.unit.conftest import make_app_context, make_request_context

if TYPE_CHECKING:
    from infrahub_sdk.types import HTTPMethod

_DEVICE = "DcimDevice"
_SCHEMA = {
    "main": "hash-1",
    "nodes": [
        {"namespace": "Dcim", "name": "Device", "attributes": [{"name": "name", "kind": "Text"}], "relationships": []}
    ],
    "generics": [],
    "profiles": [],
    "templates": [],
    "namespaces": [],
}


class FakeInfrahub:
    """Has ``total`` devices, and records the offset and the limit of each page that the SDK reads."""

    def __init__(self, total: int) -> None:
        self.names = [f"leaf-{number}" for number in range(total)]
        self.pages: list[tuple[int, int]] = []
        self.open_requests = 0
        self.most_open_requests = 0

    async def __call__(
        self,
        url: str,
        method: HTTPMethod,
        headers: dict[str, Any],
        timeout: int,  # noqa: ASYNC109
        payload: dict[str, Any] | None = None,
    ) -> httpx.Response:
        request = httpx.Request("POST", url)
        if payload is None:
            return httpx.Response(200, json=_SCHEMA, request=request)
        answer: dict[str, Any] = {"count": len(self.names)}
        if "edges" in payload["query"]:
            offset, limit = payload["variables"]["offset"], payload["variables"]["limit"]
            self.pages.append((offset, limit))
            self.open_requests += 1
            self.most_open_requests = max(self.most_open_requests, self.open_requests)
            await asyncio.sleep(0)
            self.open_requests -= 1
            answer["edges"] = [
                {"node": {"id": f"id-{name}", "display_label": name, "__typename": _DEVICE, "name": {"value": name}}}
                for name in self.names[offset : offset + limit]
            ]
        return httpx.Response(200, json={"data": {_DEVICE: answer}}, request=request)


async def _get_nodes(infrahub: FakeInfrahub, **arguments: Any) -> dict[str, Any]:
    client = InfrahubClient(config=Config(address="http://infrahub.invalid", requester=infrahub))
    ctx = make_request_context(make_app_context(client=client, config=ServerConfig(auth_mode="none")))
    return await get_nodes(ctx=ctx, kind=_DEVICE, branch="main", **arguments)


@pytest.mark.parametrize(
    ("total", "arguments", "expected", "has_more"),
    [
        pytest.param(120, {}, range(50), True, id="default-limit"),
        pytest.param(60, {"offset": 50}, range(50, 60), False, id="last-page"),
        pytest.param(500, {"limit": 2, "offset": 490}, range(490, 492), True, id="small-limit-far-offset"),
        pytest.param(120, {"limit": 100}, range(100), True, id="limit-above-the-page-size-of-the-sdk"),
        pytest.param(120, {"limit": 0}, range(0), True, id="limit-0"),
        pytest.param(120, {"offset": 120}, range(0), False, id="offset-after-the-last-node"),
    ],
)
async def test_returns_at_most_limit_nodes_from_offset(
    total: int, arguments: dict[str, int], expected: range, has_more: bool
) -> None:
    result = await _get_nodes(FakeInfrahub(total), **arguments)

    assert result == {
        "nodes": [f"leaf-{number}" for number in expected],
        "count": len(expected),
        "total_count": total,
        "has_more": has_more,
        "offset": arguments.get("offset", 0),
        "limit": arguments.get("limit", 50),
    }


@pytest.mark.parametrize("offset", [0, 10, 20, 50, 120])
async def test_limit_minus_1_returns_every_node_from_offset(offset: int) -> None:
    infrahub = FakeInfrahub(120)

    result = await _get_nodes(infrahub, limit=-1, offset=offset)

    assert sorted(result["nodes"]) == sorted(infrahub.names[offset:])
    assert result["count"] == 120 - offset
    assert result["has_more"] is False


async def test_reads_all_nodes_with_parallel_requests() -> None:
    infrahub = FakeInfrahub(120)

    await _get_nodes(infrahub, limit=-1)

    assert sorted(infrahub.pages) == [(0, 50), (50, 50), (100, 50)]
    assert infrahub.most_open_requests == 3


@pytest.mark.parametrize("filters", [None, {"name__value": "leaf"}], ids=["all", "filters"])
@pytest.mark.parametrize("limit", [7, 50, 60])
async def test_the_pages_contain_each_node_once(limit: int, filters: dict[str, str] | None) -> None:
    infrahub = FakeInfrahub(120)
    nodes: list[str] = []
    has_more = True

    while has_more:
        result = await _get_nodes(infrahub, limit=limit, offset=len(nodes), filters=filters, partial_match=True)
        nodes += result["nodes"]
        has_more = result["has_more"]

    assert nodes == infrahub.names


@pytest.mark.parametrize(
    ("limit", "expected"), [(50, range(50, 100)), (-1, range(50, 120))], ids=["one-page", "every-node"]
)
async def test_returns_the_same_nodes_with_their_attributes(limit: int, expected: range) -> None:
    result = await _get_nodes(FakeInfrahub(120), limit=limit, offset=50, include_attributes=True)

    assert toon.decode(result["nodes"]) == [
        {"index": f"id-leaf-{number}", "name": f"leaf-{number}"} for number in expected
    ]
    assert result["count"] == len(expected)
