"""Launch the production CLI with a deterministic Infrahub SDK test double."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from infrahub_sdk.exceptions import SchemaNotFoundError
from opentelemetry import trace

from infrahub_mcp import _cli

_EVENTS = Path(os.environ["MCP_TEST_EVENTS"])


def _record(event: str) -> None:
    with _EVENTS.open("a", encoding="utf-8") as stream:
        stream.write(f"{event}\n")


_DEFAULT_BRANCH = "main"
_DEFAULT_LABEL = "Widget — 東京"


def _widget(label: str) -> SimpleNamespace:
    return SimpleNamespace(
        kind="TestWidget",
        namespace="Test",
        label=label,
        attributes=[SimpleNamespace(name="name", kind="Text", optional=False)],
        relationships=[],
    )


class _Response:
    def __init__(self, *, payload: dict[str, object] | None = None, text: str = "") -> None:
        self.status_code = 200
        self._payload = payload or {}
        self.text = text

    def json(self) -> dict[str, object]:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class _Schema:
    """Model the SDK schema surface the server reads, including the internals the schema cache uses."""

    def __init__(self) -> None:
        self.cache: dict[str, SimpleNamespace] = {}

    def set_cache(self, schema: SimpleNamespace, branch: str) -> None:
        self.cache[branch] = schema

    async def get(self, kind: str, branch: str | None = None) -> SimpleNamespace:
        nodes = await self.all(branch=branch)
        if kind not in nodes:
            raise SchemaNotFoundError(kind)
        return nodes[kind]

    async def _fetch(self, branch: str) -> SimpleNamespace:
        return SimpleNamespace(hash=f"hash-{branch}", nodes=await self.all(branch=branch))

    async def all(self, branch: str | None = None) -> dict[str, SimpleNamespace]:
        if branch == "slow":
            _record("slow-started")
            try:
                await asyncio.Event().wait()
            finally:
                _record("slow-cleaned")
        # Yield so simultaneous requests can overlap at the SDK boundary.
        await asyncio.sleep(0)
        label = _DEFAULT_LABEL if branch in {None, _DEFAULT_BRANCH} else branch
        if branch and branch.startswith("trace-"):
            span_context = trace.get_current_span().get_span_context()
            label = json.dumps(
                {
                    "trace_id": format(span_context.trace_id, "032x"),
                    "span_id": format(span_context.span_id, "016x"),
                    "tracestate": span_context.trace_state.to_header(),
                }
            )
        return {"TestWidget": _widget(label)}


class _Branches:
    async def all(self) -> dict[str, SimpleNamespace]:
        return {_DEFAULT_BRANCH: SimpleNamespace(name=_DEFAULT_BRANCH, is_default=True)}


async def _infrahub_task(task_id: str, *, with_logs: bool) -> dict[str, object]:
    """Return a task that runs until a file named after its ID exists next to the events file.

    With a file named ``<ID>-unanswered``, the query never gets an answer.
    """
    if _EVENTS.with_name(f"{task_id}-unanswered").exists():
        _record("infrahub-task-read")
        await asyncio.Event().wait()
    node: dict[str, object] = {"id": task_id}
    if with_logs:
        line = {"message": "Finished in state Completed('Ran on 3 nodes')", "severity": "info"}
        node["logs"] = {"edges": [{"node": line}]}
    else:
        _record("infrahub-task-read")
        node |= {
            "title": "Run generator widgets",
            "workflow": "request-generator-definition-run",
            "state": "COMPLETED" if _EVENTS.with_name(task_id).exists() else "RUNNING",
            "branch": "session-branch",
        }
    return {"InfrahubTask": {"edges": [{"node": node}]}}


def _infrahub_events(variables: dict[str, Any]) -> dict[str, object]:
    """Return the events of Infrahub that a test wrote to a file next to the events file, one on each line.

    The file stays when the server stops, as the events of Infrahub do.
    """
    stored = _EVENTS.with_name("infrahub-events.jsonl")
    since, until = (datetime.fromisoformat(variables[name]) for name in ("since", "until"))
    nodes = [json.loads(line) for line in stored.read_text(encoding="utf-8").splitlines()] if stored.exists() else []
    edges = [
        {"node": node}
        for node in nodes
        if node["event"] in variables["event_type"] and since <= datetime.fromisoformat(node["occurred_at"]) <= until
    ]
    return {"InfrahubEvent": {"count": len(edges), "edges": edges}}


class _SDK:
    address = "http://infrahub.test"

    def __init__(self) -> None:
        self.schema = _Schema()
        self.branch = _Branches()

    async def _get(self, url: str) -> _Response:
        """Answer the schema cache's ``/api/schema/summary`` and ``/schema.graphql`` reads."""
        await asyncio.sleep(0)
        parsed = urlsplit(url)
        branch = parse_qs(parsed.query).get("branch", [_DEFAULT_BRANCH])[0]
        if parsed.path == "/api/schema/summary":
            return _Response(payload={"main": f"hash-{branch}"})
        return _Response(text="type Query { TestWidget: String }")

    async def get_version(self) -> str:
        return "test-version"

    async def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, branch_name: str | None = None
    ) -> dict[str, object]:
        await asyncio.sleep(0)
        if "InfrahubTask" in query and variables is not None:
            return await _infrahub_task(variables["ids"][0], with_logs="logs" in query)
        if "InfrahubEvent" in query and variables is not None:
            return _infrahub_events(variables)
        _record("graphql-executed")
        return {}


def main() -> None:
    """Keep CLI, lifespan, middleware and transport real; replace only the SDK and the times to wait for Infrahub."""
    _record(f"pid:{os.getpid()}")
    try:
        with (
            patch("infrahub_mcp.connection.InfrahubClient", return_value=_SDK()),
            patch("infrahub_mcp.infrahub_tasks._FIRST_POLL_SECONDS", 0.05),
            patch("infrahub_mcp.infrahub_events.SETTLE_TIME", timedelta(0)),
        ):
            _cli.main()
    except KeyboardInterrupt:
        # Uvicorn re-raises SIGINT after completing its graceful shutdown.
        pass
    _record("server-exited")


if __name__ == "__main__":
    main()
