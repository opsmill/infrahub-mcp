"""Tests for single-level schema peer expansion."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from infrahub_sdk.exceptions import SchemaNotFoundError

from infrahub_mcp.schema import build_filter_list, fetch_peer_schemas, get_schema_detail
from infrahub_mcp.tools.nodes import _validate_filters


def _make_attribute(name: str, kind: str = "Text", optional: bool = False) -> MagicMock:
    attr = MagicMock()
    attr.name = name
    attr.kind = kind
    attr.optional = optional
    return attr


def _make_relationship(name: str, peer: str, cardinality: str = "many", optional: bool = False) -> MagicMock:
    rel = MagicMock()
    rel.name = name
    rel.peer = peer
    rel.cardinality = cardinality
    rel.optional = optional
    return rel


def _make_schema_node(
    kind: str, label: str, namespace: str, attributes: list[Any], relationships: list[Any]
) -> MagicMock:
    node = MagicMock()
    node.kind = kind
    node.label = label
    node.namespace = namespace
    node.attributes = attributes
    node.relationships = relationships
    return node


def _make_client(schemas: dict[str, MagicMock]) -> AsyncMock:
    client = AsyncMock()

    def _get_schema(kind: str, branch: str | None = None) -> MagicMock:
        if kind not in schemas:
            raise SchemaNotFoundError(kind)
        return schemas[kind]

    client.schema.get = AsyncMock(side_effect=_get_schema)
    return client


def _schemas_a_b() -> dict[str, MagicMock]:
    schema_a = _make_schema_node(
        kind="KindA",
        label="Kind A",
        namespace="Test",
        attributes=[_make_attribute("name")],
        relationships=[_make_relationship("children", "KindB")],
    )
    schema_b = _make_schema_node(
        kind="KindB",
        label="Kind B",
        namespace="Test",
        attributes=[_make_attribute("label")],
        relationships=[_make_relationship("parent", "KindA")],
    )
    return {"KindA": schema_a, "KindB": schema_b}


async def test_no_peer_schema_when_disabled() -> None:
    result = await get_schema_detail(_make_client(_schemas_a_b()), kind="KindA", expand_peers=False)
    assert result["kind"] == "KindA"
    assert "filters" in result
    for rel in result["relationships"]:
        assert "peer_schema" not in rel


async def test_peer_schema_present_when_enabled() -> None:
    result = await get_schema_detail(_make_client(_schemas_a_b()), kind="KindA", expand_peers=True)
    children = next(r for r in result["relationships"] if r["name"] == "children")
    assert children["peer_schema"]["kind"] == "KindB"
    assert "attributes" in children["peer_schema"]
    assert "relationships" in children["peer_schema"]
    assert "filters" not in children["peer_schema"]


async def test_peer_schema_relationships_not_expanded() -> None:
    result = await get_schema_detail(_make_client(_schemas_a_b()), kind="KindA", expand_peers=True)
    children = next(r for r in result["relationships"] if r["name"] == "children")
    for rel in children["peer_schema"]["relationships"]:
        assert "peer_schema" not in rel


async def test_self_referential_kind_expands_one_level() -> None:
    schema_a = _make_schema_node(
        kind="KindA",
        label="Kind A",
        namespace="Test",
        attributes=[_make_attribute("name")],
        relationships=[_make_relationship("parent", "KindA")],
    )
    result = await get_schema_detail(_make_client({"KindA": schema_a}), kind="KindA", expand_peers=True)
    parent = next(r for r in result["relationships"] if r["name"] == "parent")
    assert parent["peer_schema"]["kind"] == "KindA"
    for rel in parent["peer_schema"]["relationships"]:
        assert "peer_schema" not in rel


async def test_missing_peer_kind_skipped() -> None:
    schema_a = _make_schema_node(
        kind="KindA",
        label="Kind A",
        namespace="Test",
        attributes=[_make_attribute("name")],
        relationships=[_make_relationship("broken", "NonExistent")],
    )
    result = await get_schema_detail(_make_client({"KindA": schema_a}), kind="KindA", expand_peers=True)
    broken = next(r for r in result["relationships"] if r["name"] == "broken")
    assert broken["peer"] == "NonExistent"
    assert broken["cardinality"] == "many"
    assert broken["optional"] is False
    assert "peer_schema" not in broken


async def test_filters_include_peer_attributes() -> None:
    result = await get_schema_detail(_make_client(_schemas_a_b()), kind="KindA", expand_peers=True)
    filters = {f["filter"] for f in result["filters"]}
    assert "name__value" in filters
    assert "children__label__value" in filters


def test_build_filter_list_without_peers() -> None:
    schema = _make_schema_node(
        kind="KindA",
        label="Kind A",
        namespace="Test",
        attributes=[_make_attribute("name"), _make_attribute("count", kind="Number")],
        relationships=[_make_relationship("children", "KindB")],
    )
    assert build_filter_list(schema, {}) == [
        {"filter": "name__value", "type": "String"},
        {"filter": "count__value", "type": "Integer"},
    ]


def test_build_filter_list_skips_missing_peer() -> None:
    schemas = _schemas_a_b()
    schema_a = schemas["KindA"]
    schema_a.relationships = [
        _make_relationship("children", "KindB"),
        _make_relationship("broken", "NonExistent"),
    ]
    filters = build_filter_list(schema_a, {"KindB": schemas["KindB"]})
    assert [f["filter"] for f in filters] == ["name__value", "children__label__value"]


async def test_fetch_peer_schemas_fetches_each_unique_peer_once() -> None:
    schemas = _schemas_a_b()
    schema_a = schemas["KindA"]
    schema_a.relationships = [
        _make_relationship("children", "KindB"),
        _make_relationship("siblings", "KindB"),
        _make_relationship("broken", "NonExistent"),
    ]
    client = _make_client(schemas)
    peers = await fetch_peer_schemas(client, schema_a, branch="main")
    assert peers == {"KindB": schemas["KindB"]}
    fetched = [call.kwargs["kind"] for call in client.schema.get.await_args_list]
    assert sorted(fetched) == ["KindB", "NonExistent"]


async def test_schema_detail_filters_match_validate_filters() -> None:
    schemas = _schemas_a_b()
    schemas["KindA"].relationships = [
        _make_relationship("children", "KindB"),
        _make_relationship("broken", "NonExistent"),
    ]
    client = _make_client(schemas)
    ctx = AsyncMock()
    detail = await get_schema_detail(client, kind="KindA")
    detail_filters = {f["filter"] for f in detail["filters"]}
    assert detail_filters == {"name__value", "children__label__value"}

    # Every filter that get_schema_detail lists is accepted.
    await _validate_filters(
        ctx=ctx,
        client=client,
        schema=schemas["KindA"],
        kind="KindA",
        branch=None,
        filters=dict.fromkeys(detail_filters, "x"),
    )

    # A filter that get_schema_detail does not list is rejected, and the error names the same set.
    with pytest.raises(ToolError) as exc_info:
        await _validate_filters(
            ctx=ctx,
            client=client,
            schema=schemas["KindA"],
            kind="KindA",
            branch=None,
            filters={"broken__name__value": "x"},
        )
    assert "Valid filters for KindA: children__label__value, name__value" in str(exc_info.value)
