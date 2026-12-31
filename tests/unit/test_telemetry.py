"""Tests for the anonymous usage reports.

Reports go to a real HTTP server on 127.0.0.1, and the deployment ID of Infrahub is read from
such a server through the SDK. The reporting intervals are shortened, never the code paths.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import hashlib
import json
import logging
import os
import signal
import socket
import subprocess  # noqa: S404 - process exit and simultaneous starts need real processes
import sys
import time
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4

import anyio
import pytest
from fastmcp import Client, FastMCP
from infrahub_sdk import Config, InfrahubClient
from infrahub_sdk.recorder import JSONRecorder

from infrahub_mcp import telemetry
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.context import AppContext
from infrahub_mcp.middleware import UsageTelemetryMiddleware
from infrahub_mcp.server import _config as server_config
from infrahub_mcp.server import mcp
from infrahub_mcp.session_branch import SessionBranches
from infrahub_mcp.telemetry import (
    DeploymentId,
    TelemetryReporter,
    TelemetryTimings,
    ToolUsage,
    Transport,
    Usage,
    UsageCounter,
    UsageReport,
    build_body,
    is_telemetry_active,
    load_deployment_id,
    usage_reporting,
)
from tests.utils import INFRAHUB_ID, eventually, infrahub_information

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Iterator

    from tests.utils import LocalServer

CALLER_TOKEN = "caller-token-17f0a3c2"  # noqa: S105
# Far longer than any test: a step that is not triggered explicitly never happens.
NEVER = 3600.0

REPORT_FIELDS = [
    "mcp_deployment_id",
    "mcp_deployment_id_stored",
    "mcp_version",
    "infrahub_deployment_id",
    "infrahub_version",
    "transport",
    "auth_mode",
    "read_only",
    "uptime_seconds",
    "usage",
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def endpoint(start_server: Callable[..., LocalServer]) -> LocalServer:
    """The server that receives the usage reports."""
    return start_server()


@pytest.fixture
def infrahub(start_server: Callable[..., LocalServer]) -> LocalServer:
    """A server that answers the version and deployment ID query of the SDK."""
    return start_server(content=infrahub_information())


@pytest.fixture(autouse=True)
def data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Keep the identifier file of the developer out of the tests, on every operating system."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / "data"))
    monkeypatch.setattr(sys, "platform", "linux")
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return home / "data"


@pytest.fixture
def identifier_file(data_home: Path) -> Path:
    return data_home / "infrahub-mcp" / "deployment_id"


def _settings(infrahub: LocalServer, token: str = "server-token") -> Config:  # noqa: S107
    return Config(address=infrahub.url, api_token=token)


def _client(infrahub: LocalServer) -> InfrahubClient:
    return InfrahubClient(config=_settings(infrahub))


def _reporter(
    endpoint: str,
    *,
    client: InfrahubClient | None = None,
    transport: Transport = "stdio",
    timings: dict[str, float] | None = None,
    **settings: Any,
) -> TelemetryReporter:
    """Create a reporter that sends to ``endpoint``.

    By default it sends no periodic report, and a slow test machine cannot exceed the time it has to stop.
    """
    values: dict[str, Any] = {"telemetry_optout": False, "telemetry_endpoint": endpoint, **settings}
    durations = {"report_interval": NEVER, "stop_budget": 30.0, **(timings or {})}
    return TelemetryReporter(ServerConfig(**values), transport, client, TelemetryTimings(**durations))


def _unused_port() -> int:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))
        return unused.getsockname()[1]


def _report(**changes: Any) -> UsageReport:
    values: dict[str, Any] = {
        "mcp_deployment_id": str(uuid4()),
        "mcp_deployment_id_stored": True,
        "mcp_version": "1.3.0",
        "infrahub_deployment_id": INFRAHUB_ID,
        "infrahub_version": "1.12.7",
        "transport": "stdio",
        "auth_mode": "none",
        "read_only": False,
        "uptime_seconds": 86400,
        "usage": Usage(sessions_opened=1, tools={"get_nodes": ToolUsage(calls=3, failed_calls=1)}),
    }
    return UsageReport(**{**values, **changes})


# ---------------------------------------------------------------------------
# The test run itself
# ---------------------------------------------------------------------------


def test_reporting_is_off_for_the_server_under_test() -> None:
    """``tests/conftest.py`` must take effect before ``infrahub_mcp.server`` loads its configuration."""
    assert server_config.telemetry_optout is True
    assert "opsmill.cloud" not in server_config.telemetry_endpoint


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


class TestReport:
    def test_fields_are_exactly_the_published_ones(self) -> None:
        """The field list is public: adding a field requires announcing it to the users first."""
        body = json.loads(build_body(_report()))

        assert list(body) == ["kind", "payload_format", "data", "checksum"]
        assert list(body["data"]) == REPORT_FIELDS
        assert list(body["data"]["usage"]) == ["sessions_opened", "tools"]
        assert body["data"]["usage"]["tools"] == {"get_nodes": {"calls": 3, "failed_calls": 1}}

    def test_envelope(self) -> None:
        body = json.loads(build_body(_report()))
        assert body["kind"] == "infrahub-mcp"
        assert body["payload_format"] == "20261230"

    @pytest.mark.parametrize("version", ["1.3.0", '1.3.0-"é-東京'])
    def test_checksum_matches_the_parsed_data(self, version: str) -> None:
        """The receiver parses the body, writes ``data`` as JSON again and compares the checksums."""
        body = json.loads(build_body(_report(mcp_version=version)))
        assert body["checksum"] == hashlib.sha256(json.dumps(body["data"]).encode()).hexdigest()

    def test_data_contains_no_float(self) -> None:
        def values(item: Any) -> Iterator[Any]:
            if isinstance(item, dict):
                for nested in item.values():
                    yield from values(nested)
            else:
                yield item

        data = json.loads(build_body(_report()))["data"]
        assert not [value for value in values(data) if isinstance(value, float)]

    def test_startup_report_has_no_usage(self) -> None:
        assert json.loads(build_body(_report(usage=None)))["data"]["usage"] is None

    @pytest.mark.parametrize(
        ("value", "reported"),
        [
            (INFRAHUB_ID, INFRAHUB_ID),
            ("6BA7B810-9DAD-11D1-80B4-00C04FD430C8", "6ba7b810-9dad-11d1-80b4-00c04fd430c8"),
            ("18f60ed4-7fb7-3895-e34b-28a76f1d78fb", "18f60ed4-7fb7-3895-e34b-28a76f1d78fb"),
            ("http://infrahub.example.com:8000/", None),
            (f"{INFRAHUB_ID} admin@example.com", None),
            ("", None),
            (None, None),
        ],
        ids=["uuid4", "uuid1-upper-case", "uuid-of-infrahub", "address", "uuid-and-text", "empty", "unknown"],
    )
    def test_infrahub_deployment_id_is_a_uuid_or_null(self, value: str | None, reported: str | None) -> None:
        body = json.loads(build_body(_report(infrahub_deployment_id=value)))
        assert body["data"]["infrahub_deployment_id"] == reported

    @pytest.mark.parametrize(
        ("value", "reported"),
        [
            ("1.12.7", "1.12.7"),
            ("1.13.0rc1", "1.13.0rc1"),
            ("1.7.0b0", "1.7.0b0"),
            ("1.13.0.dev2", "1.13.0.dev2"),
            ("1.12.7.post1", "1.12.7.post1"),
            ("1.13.0b2.post1.dev3", "1.13.0b2.post1.dev3"),
            ("1.12.7+example.dc1 admin@example.com", "1.12.7"),
            ("1.12.7 admin@example.com", None),
            ("1.12.7\n", None),
            ("infrahub.example.com", None),
            ("10.1.2.3", None),
            ("10.1.2.3+x", None),
            ("1.12.\u0667", None),
            ("1" * 33, None),
            ("", None),
            (None, None),
        ],
        ids=[
            "release",
            "release-candidate",
            "beta",
            "development",
            "post-release",
            "all-parts",
            "local-part",
            "text",
            "line-end",
            "host-name",
            "ipv4-address",
            "ipv4-address-and-local-part",
            "other-digits",
            "too-long",
            "empty",
            "unknown",
        ],
    )
    def test_infrahub_version_is_a_public_version_or_null(self, value: str | None, reported: str | None) -> None:
        body = json.loads(build_body(_report(infrahub_version=value)))
        assert body["data"]["infrahub_version"] == reported


# ---------------------------------------------------------------------------
# Usage counter
# ---------------------------------------------------------------------------


class TestUsageCounter:
    def test_counts_calls_and_failed_calls_per_tool(self) -> None:
        counter = UsageCounter("streamable-http")
        counter.record_tool_call("get_schema", failed=False)
        counter.record_tool_call("get_nodes", failed=False)
        counter.record_tool_call("get_nodes", failed=True)

        tools = counter.take().tools

        assert tools == {
            "get_nodes": ToolUsage(calls=2, failed_calls=1),
            "get_schema": ToolUsage(calls=1, failed_calls=0),
        }
        assert list(tools) == ["get_nodes", "get_schema"], "the order must not show which tool was called first"

    def test_take_resets_the_counts(self) -> None:
        counter = UsageCounter("streamable-http")
        counter.record_tool_call("get_nodes", failed=True)
        counter.record_session_opened()
        counter.take()
        assert counter.take() == Usage(sessions_opened=0, tools={})

        counter.record_tool_call("get_nodes", failed=False)
        assert counter.take().tools == {"get_nodes": ToolUsage(calls=1, failed_calls=0)}

    def test_stdio_is_one_session_in_the_first_period(self) -> None:
        counter = UsageCounter("stdio")
        counter.record_session_opened()
        counter.record_call_without_session_id()
        assert counter.take().sessions_opened == 1
        counter.record_session_opened()
        counter.record_call_without_session_id()
        assert counter.take().sessions_opened == 0

    def test_http_counts_opened_sessions(self) -> None:
        counter = UsageCounter("streamable-http")
        counter.record_session_opened()
        counter.record_session_opened()
        assert counter.take().sessions_opened == 2

    def test_http_sessions_are_unknown_after_a_call_without_session(self) -> None:
        counter = UsageCounter("streamable-http")
        counter.record_session_opened()
        counter.record_call_without_session_id()
        assert counter.take().sessions_opened is None
        counter.record_session_opened()
        assert counter.take().sessions_opened == 1, "the next period counts sessions again"


# ---------------------------------------------------------------------------
# Identifier file
# ---------------------------------------------------------------------------

_SIMULTANEOUS_LOADS = """
import json, multiprocessing, sys
from pathlib import Path
from infrahub_mcp.telemetry import load_deployment_id

def load(barrier, results):
    barrier.wait()
    identifier = load_deployment_id(create=True)
    results.put((identifier.value, identifier.stored))

context = multiprocessing.get_context("fork")
path = Path(sys.argv[1])
rounds = []
for number in range(10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if number % 2:
        path.write_text("corrupt")
    barrier, results = context.Barrier(8), context.Queue()
    processes = [context.Process(target=load, args=(barrier, results)) for _ in range(8)]
    for process in processes:
        process.start()
    loaded = [results.get(timeout=30) for _ in processes]
    for process in processes:
        process.join()
    rounds.append({"loaded": loaded, "file": path.read_text(encoding="utf-8"), "files": [p.name for p in path.parent.iterdir()]})
print(json.dumps(rounds))
"""


class TestDeploymentId:
    def test_created_once_and_reused(self, identifier_file: Path) -> None:
        first = load_deployment_id(create=True)
        assert first.stored is True
        assert UUID(first.value).version == 4
        assert identifier_file.read_text(encoding="utf-8") == first.value
        assert load_deployment_id(create=True) == first
        assert [path.name for path in identifier_file.parent.iterdir()] == ["deployment_id"]

    @pytest.mark.parametrize(
        "content",
        [
            b"",
            b"not a uuid",
            b"\xff\xfe\x00",
            b"6ba7b810-9dad-11d1-80b4-00c04fd430c8",
            INFRAHUB_ID.encode() + b" " * 100,
        ],
        ids=["empty", "text", "binary", "uuid1", "too-long"],
    )
    def test_corrupt_file_is_replaced(self, identifier_file: Path, content: bytes) -> None:
        identifier_file.parent.mkdir(parents=True)
        identifier_file.write_bytes(content)
        loaded = load_deployment_id(create=True)
        assert loaded.stored is True
        assert identifier_file.read_text(encoding="utf-8") == loaded.value

    async def test_named_pipe_is_replaced(self, endpoint: LocalServer, identifier_file: Path) -> None:
        """Opening a named pipe waits for another process, so no report would ever be sent."""
        identifier_file.parent.mkdir(parents=True)
        os.mkfifo(identifier_file)
        reporter = _reporter(endpoint.url)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert endpoint.reports[0]["mcp_deployment_id_stored"] is True
        assert endpoint.reports[0]["mcp_deployment_id"] == load_deployment_id(create=False).value

    def test_file_written_by_an_operator_is_reported_in_canonical_form(self, identifier_file: Path) -> None:
        identifier = uuid4()
        identifier_file.parent.mkdir(parents=True)
        identifier_file.write_text(f"{str(identifier).upper()}\n", encoding="utf-8")
        assert load_deployment_id(create=True) == DeploymentId(value=str(identifier), stored=True)

    def test_identifier_of_an_interrupted_process_is_used(self, identifier_file: Path) -> None:
        identifier = str(uuid4())
        identifier_file.parent.mkdir(parents=True)
        identifier_file.with_name("deployment_id.new").write_text(identifier, encoding="utf-8")
        assert load_deployment_id(create=True) == DeploymentId(value=identifier, stored=True)
        assert [path.name for path in identifier_file.parent.iterdir()] == ["deployment_id"]

    def test_directory_that_cannot_be_written(self, data_home: Path) -> None:
        """A regular file in place of the directory fails for every user, root included."""
        data_home.parent.mkdir(parents=True)
        data_home.write_text("", encoding="utf-8")
        first, second = load_deployment_id(create=True), load_deployment_id(create=True)
        assert (first.stored, second.stored) == (False, False)
        assert first.value != second.value
        assert UUID(first.value).version == 4

    def test_no_home_directory(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_home() -> Path:
            msg = "Could not determine home directory."
            raise RuntimeError(msg)

        monkeypatch.delenv("XDG_DATA_HOME")
        monkeypatch.setattr(Path, "home", no_home)
        assert load_deployment_id(create=True).stored is False

    def test_file_system_without_hard_links(self, identifier_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def no_links(source: Path, target: Path) -> None:
            raise PermissionError

        monkeypatch.setattr(os, "link", no_links)
        assert load_deployment_id(create=True).stored is False
        assert not list(identifier_file.parent.iterdir())

    def test_not_created_when_opted_out(self, data_home: Path) -> None:
        assert load_deployment_id(create=False).stored is False
        assert not data_home.exists()

    def test_existing_one_is_read_when_opted_out(self) -> None:
        stored = load_deployment_id(create=True)
        assert load_deployment_id(create=False) == stored

    @pytest.mark.parametrize(
        ("platform", "xdg_data_home", "expected"),
        [
            ("linux", "{home}/xdg", "xdg"),
            ("linux", None, ".local/share"),
            ("linux", "relative/path", ".local/share"),
            ("darwin", "{home}/xdg", "Library/Application Support"),
            ("win32", None, "AppData/Local"),
        ],
    )
    def test_location(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        platform: str,
        xdg_data_home: str | None,
        expected: str,
    ) -> None:
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
        if xdg_data_home is None:
            monkeypatch.delenv("XDG_DATA_HOME")
        else:
            monkeypatch.setenv("XDG_DATA_HOME", xdg_data_home.format(home=tmp_path))
        loaded = load_deployment_id(create=True)
        assert (tmp_path / expected / "infrahub-mcp" / "deployment_id").read_text(encoding="utf-8") == loaded.value

    def test_processes_that_start_together_agree(self, identifier_file: Path) -> None:
        """Eight processes per round, alternating between a missing and a corrupt file."""
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", _SIMULTANEOUS_LOADS, str(identifier_file)],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        for number, outcome in enumerate(json.loads(result.stdout)):
            assert outcome["loaded"] == [[outcome["file"], True]] * 8, f"round {number}"
            assert outcome["files"] == ["deployment_id"], f"round {number}"


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


class TestSending:
    async def test_startup_and_last_report(self, endpoint: LocalServer) -> None:
        reporter = _reporter(f"{endpoint.url}/infrahub-mcp", read_only=True)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        reporter.usage.record_tool_call("get_nodes", failed=True)
        await reporter.stop()

        startup, last = endpoint.reports
        assert startup == {
            "mcp_deployment_id": load_deployment_id(create=False).value,
            "mcp_deployment_id_stored": True,
            "mcp_version": mcp.version,
            "infrahub_deployment_id": None,
            "infrahub_version": None,
            "transport": "stdio",
            "auth_mode": "none",
            "read_only": True,
            "uptime_seconds": 0,
            "usage": None,
        }
        assert last["mcp_deployment_id"] == startup["mcp_deployment_id"]
        assert last["usage"] == {"sessions_opened": 1, "tools": {"get_nodes": {"calls": 1, "failed_calls": 1}}}

    async def test_request(self, endpoint: LocalServer) -> None:
        """The receiver gets a JSON body that passes its checksum, and no header that identifies the operator."""
        reporter = _reporter(f"{endpoint.url}/infrahub-mcp")
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()

        request = endpoint.requests[0]
        body = json.loads(request.body)
        assert request.path == "/infrahub-mcp"
        assert request.headers["content-type"] == "application/json"
        assert request.headers["user-agent"] == "infrahub-mcp"
        assert set(request.headers) == {
            "host",
            "accept",
            "accept-encoding",
            "connection",
            "user-agent",
            "content-type",
            "content-length",
        }
        assert body["checksum"] == hashlib.sha256(json.dumps(body["data"]).encode()).hexdigest()

    async def test_report_after_each_interval(self, endpoint: LocalServer) -> None:
        reporter = _reporter(endpoint.url, timings={"report_interval": 0.05})
        reporter.usage.record_tool_call("get_nodes", failed=False)
        reporter.start()
        await eventually(lambda: len(endpoint.requests) >= 3)
        await reporter.stop()

        usage = [report["usage"] for report in endpoint.reports]
        assert usage[0] is None
        assert usage[1] == {"sessions_opened": 1, "tools": {"get_nodes": {"calls": 1, "failed_calls": 0}}}
        assert usage[2] == {"sessions_opened": 0, "tools": {}}

    async def test_proxy_from_the_environment_is_used(
        self, endpoint: LocalServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("HTTP_PROXY", endpoint.url)
        reporter = _reporter("http://telemetry.invalid/infrahub-mcp")
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert endpoint.requests[0].path == "http://telemetry.invalid/infrahub-mcp"

    async def test_refused_connection(self, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        reporter = _reporter(f"http://127.0.0.1:{_unused_port()}/")
        reporter.start()
        await eventually(lambda: "was not delivered: ConnectError" in caplog.text)
        await reporter.stop()

    async def test_error_status_is_not_retried(self, endpoint: LocalServer, caplog: pytest.LogCaptureFixture) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        endpoint.status = 500
        reporter = _reporter(endpoint.url)
        reporter.start()
        await eventually(lambda: "was not delivered: the endpoint answered with HTTP status 500" in caplog.text)
        await reporter.stop()
        assert len(endpoint.requests) == 2, "one startup report and one last report"

    async def test_redirect_is_not_followed(
        self, endpoint: LocalServer, start_server: Callable[..., LocalServer], caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        target = start_server()
        endpoint.status = 307
        endpoint.headers = {"Location": target.url}
        reporter = _reporter(endpoint.url)
        reporter.start()
        await eventually(lambda: "HTTP status 307" in caplog.text)
        await reporter.stop()
        assert not target.requests

    async def test_debug_log_contains_the_exact_body(
        self, endpoint: LocalServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        reporter = _reporter(endpoint.url)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert [f"Sending usage report: {request.body}" for request in endpoint.requests] == caplog.messages


# ---------------------------------------------------------------------------
# Start and stop
# ---------------------------------------------------------------------------

_EXIT_WITH_HANGING_LOOKUPS = """
import asyncio, socket, sys, threading, time

from infrahub_sdk import Config, InfrahubClient
from infrahub_mcp.config import ServerConfig
from infrahub_mcp.server import _config as server_config
from infrahub_mcp.server import mcp
from infrahub_mcp.telemetry import TelemetryReporter, TelemetryTimings

looked_up = []

def hang(host, *args, **kwargs):
    looked_up.append(host)
    threading.Event().wait(120)

socket.getaddrinfo = hang

async def main():
    config = ServerConfig(telemetry_optout=False, telemetry_endpoint="http://telemetry.invalid/")
    client = InfrahubClient(config=Config(address="http://infrahub.invalid", api_token="unused"))
    reporter = TelemetryReporter(config, "stdio", client, TelemetryTimings(infrahub_read_timeout=0.1))
    reporter.start()
    while len(looked_up) < 2:
        await asyncio.sleep(0.01)
    started = time.monotonic()
    await reporter.stop()
    print(sorted(set(looked_up)), time.monotonic() - started < 5)

asyncio.run(main())
print(time.time(), flush=True)
"""


class TestStartAndStop:
    def test_default_timings(self) -> None:
        assert TelemetryTimings() == TelemetryTimings(
            report_interval=86400, infrahub_read_timeout=10, infrahub_retry_delay=60, stop_budget=1.5
        )

    async def test_stop_without_start_does_nothing(self, endpoint: LocalServer) -> None:
        await _reporter(endpoint.url).stop()
        assert not endpoint.requests

    async def test_second_stop_does_nothing(self, endpoint: LocalServer) -> None:
        reporter = _reporter(endpoint.url)
        reporter.start()
        await reporter.stop()
        await reporter.stop()
        assert len(endpoint.requests) == 1

    async def test_stop_before_the_startup_report_sends_only_the_last_report(self, endpoint: LocalServer) -> None:
        reporter = _reporter(endpoint.url)
        reporter.start()
        await reporter.stop()
        (report,) = endpoint.reports
        assert report["usage"] == {"sessions_opened": 1, "tools": {}}

    async def test_stop_waits_for_a_report_that_is_being_sent(
        self, endpoint: LocalServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        endpoint.status = 500
        endpoint.answering.clear()
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        reporter = _reporter(endpoint.url)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        asyncio.get_running_loop().call_later(0.1, endpoint.answering.set)
        await reporter.stop()
        assert caplog.text.count("was not delivered: the endpoint answered with HTTP status 500") == 2

    async def test_stop_returns_when_the_endpoint_never_answers(
        self, endpoint: LocalServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        endpoint.answering.clear()
        reporter = _reporter(endpoint.url, timings={"stop_budget": 0.3})
        reporter.start()
        await eventually(lambda: endpoint.requests)
        started = time.monotonic()
        await reporter.stop()
        elapsed = time.monotonic() - started
        assert 0.25 < elapsed < 2
        assert endpoint.reports[-1]["usage"] is not None, "the last report was sent"
        assert "The server stopped before the last usage report was delivered." in caplog.text

    async def test_stop_in_a_cancelled_scope_sends_the_last_report(self, endpoint: LocalServer) -> None:
        reporter = _reporter(endpoint.url)
        with anyio.CancelScope() as scope:
            reporter.start()
            await eventually(lambda: endpoint.requests)
            scope.cancel()
            try:
                await anyio.sleep(NEVER)
            finally:
                await reporter.stop()
        assert scope.cancelled_caught
        assert [report["usage"] is None for report in endpoint.reports] == [True, False]

    async def test_stop_in_a_cancelled_scope_stays_within_the_budget(self, endpoint: LocalServer) -> None:
        endpoint.answering.clear()
        reporter = _reporter(endpoint.url, timings={"stop_budget": 0.3})
        with anyio.CancelScope() as scope:
            reporter.start()
            await eventually(lambda: endpoint.requests)
            scope.cancel()
            started = time.monotonic()
            await reporter.stop()
            assert time.monotonic() - started < 2

    async def test_cancelled_task_sends_the_last_report_and_stays_cancelled(self, endpoint: LocalServer) -> None:
        """Ctrl+C cancels the main task of the server while it runs the exit of the lifespan."""
        reporter = _reporter(endpoint.url)

        async def stop_when_cancelled() -> None:
            current = asyncio.current_task()
            assert current is not None
            current.cancel()
            await reporter.stop()

        reporter.start()
        await eventually(lambda: endpoint.requests)
        stopping = asyncio.create_task(stop_when_cancelled())
        await asyncio.wait({stopping})
        assert stopping.cancelled()
        assert [report["usage"] is None for report in endpoint.reports] == [True, False]

    async def test_cancelled_task_stays_within_the_budget(self, endpoint: LocalServer) -> None:
        endpoint.answering.clear()
        reporter = _reporter(endpoint.url, timings={"stop_budget": 0.3})
        reporter.start()
        await eventually(lambda: endpoint.requests)
        stopping = asyncio.create_task(reporter.stop())
        started = time.monotonic()
        asyncio.get_running_loop().call_later(0.1, stopping.cancel)
        await asyncio.wait({stopping})
        assert stopping.cancelled()
        assert 0.25 < time.monotonic() - started < 2

    async def test_stop_during_the_first_read_of_infrahub(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        infrahub.answering.clear()
        reporter = _reporter(endpoint.url, client=_client(infrahub))
        reporter.start()
        await eventually(lambda: infrahub.requests)
        await reporter.stop()
        (report,) = endpoint.reports
        assert report["infrahub_deployment_id"] is None
        assert report["usage"] is not None

    def test_hanging_host_name_lookups_do_not_delay_the_exit(self) -> None:
        """Both the endpoint and Infrahub have a host name whose lookup takes 120 seconds."""
        result = subprocess.run(  # noqa: S603
            [sys.executable, "-c", _EXIT_WITH_HANGING_LOOKUPS], capture_output=True, text=True, check=True, timeout=60
        )
        exited_at = time.time()
        stopped, finished_at = result.stdout.splitlines()
        assert stopped == "['infrahub.invalid', 'telemetry.invalid'] True"
        assert exited_at - float(finished_at) < 5
        assert not result.stderr


# ---------------------------------------------------------------------------
# Deployment ID and version of Infrahub
# ---------------------------------------------------------------------------


class TestInfrahubInformation:
    async def test_read_before_the_startup_report(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        reporter = _reporter(endpoint.url, client=_client(infrahub))
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert endpoint.reports[0]["infrahub_deployment_id"] == INFRAHUB_ID
        assert endpoint.reports[0]["infrahub_version"] == "1.12.7"

    async def test_startup_report_does_not_wait_longer_than_the_timeout(
        self, endpoint: LocalServer, infrahub: LocalServer
    ) -> None:
        infrahub.answering.clear()
        reporter = _reporter(endpoint.url, client=_client(infrahub), timings={"infrahub_read_timeout": 0.1})
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert endpoint.reports[0]["infrahub_deployment_id"] is None

    async def test_failed_at_start_then_found_after_a_call(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        infrahub.status = 401
        client = _client(infrahub)
        reporter = _reporter(endpoint.url, client=client, timings={"infrahub_retry_delay": 0})
        reporter.start()
        await eventually(lambda: endpoint.requests)

        infrahub.status = 200
        reporter.read_infrahub_if_due(lambda: client.config)
        await eventually(lambda: reporter.infrahub.known)
        await reporter.stop()

        startup, last = endpoint.reports
        assert startup["infrahub_deployment_id"] is None
        assert last["infrahub_deployment_id"] == INFRAHUB_ID

    @pytest.mark.parametrize(
        "answer",
        [
            infrahub_information(deployment_id="http://private.example.com/", version="1.12.7+private"),
            infrahub_information(deployment_id=""),
            {"data": None, "errors": [{"message": "private-error"}]},
        ],
        ids=["invalid-id", "no-id", "error"],
    )
    async def test_answer_without_a_valid_deployment_id_is_a_failed_read(
        self, endpoint: LocalServer, infrahub: LocalServer, caplog: pytest.LogCaptureFixture, answer: dict[str, Any]
    ) -> None:
        """The answer may not come from Infrahub, so nothing of it is reported or logged, and it is read again."""
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        infrahub.content = answer
        client = InfrahubClient(config=Config(address=f"{infrahub.url}/private-address", api_token="private-token"))  # noqa: S106
        reporter = _reporter(endpoint.url, client=client, timings={"infrahub_retry_delay": 0})
        reporter.start()
        await eventually(lambda: endpoint.requests)

        infrahub.content = infrahub_information()
        reporter.read_infrahub_if_due(lambda: client.config)
        await eventually(lambda: reporter.infrahub.known)
        await reporter.stop()

        startup, last = endpoint.reports
        assert (startup["infrahub_deployment_id"], startup["infrahub_version"]) == (None, None)
        assert (last["infrahub_deployment_id"], last["infrahub_version"]) == (INFRAHUB_ID, "1.12.7")
        assert "Could not read the deployment ID and version of Infrahub: " in caplog.text
        assert "private" not in caplog.text

    async def test_unreachable_infrahub_is_logged_without_its_address(
        self, endpoint: LocalServer, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        address = f"http://127.0.0.1:{_unused_port()}"
        reporter = _reporter(endpoint.url, client=InfrahubClient(config=Config(address=address)))
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert "Could not read the deployment ID and version of Infrahub: ServerNotReachableError" in caplog.messages
        assert address not in caplog.text

    async def test_failed_refresh_is_repeated_after_a_call(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        """The two reads are the ones that the schedule makes at startup and before the 24-hour report."""
        client = _client(infrahub)
        reporter = _reporter(endpoint.url, client=client, timings={"infrahub_retry_delay": 0})
        for status in (200, 401):
            infrahub.status = status
            reporter.infrahub.read(client.config)
            await reporter.infrahub.wait()
        assert reporter.infrahub.known is not None
        assert reporter.infrahub.known.version == "1.12.7"

        infrahub.status = 200
        infrahub.content = infrahub_information(version="1.13.0")
        reporter.read_infrahub_if_due(lambda: client.config)
        await reporter.infrahub.wait()
        assert reporter.infrahub.known.version == "1.13.0"
        reporter.read_infrahub_if_due(lambda: pytest.fail("read again after a successful read"))

    async def test_not_read_again_soon_after_a_failure(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        infrahub.status = 401
        client = _client(infrahub)
        reporter = _reporter(endpoint.url, client=client)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        assert len(infrahub.requests) == 1

        reporter.read_infrahub_if_due(lambda: pytest.fail("a read started within the retry delay"))
        await reporter.stop()

    async def test_one_read_at_a_time(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        infrahub.answering.clear()
        created: list[Config] = []

        def get_settings() -> Config:
            created.append(_settings(infrahub, token=CALLER_TOKEN))
            return created[-1]

        reporter = _reporter(endpoint.url, auth_mode="token-passthrough", transport="streamable-http")
        for _ in range(5):
            reporter.read_infrahub_if_due(get_settings)
        await eventually(lambda: infrahub.requests)
        reporter.read_infrahub_if_due(get_settings)
        assert len(created) == 1
        infrahub.answering.set()
        await eventually(lambda: reporter.infrahub.known)
        reporter.read_infrahub_if_due(get_settings)
        assert len(created) == 1, "not read again once it is known"
        assert len(infrahub.requests) == 1

    async def test_passthrough_reads_with_the_credentials_of_the_call(
        self, endpoint: LocalServer, infrahub: LocalServer
    ) -> None:
        reporter = _reporter(endpoint.url, auth_mode="token-passthrough", transport="streamable-http")
        reporter.start()
        await eventually(lambda: endpoint.requests)
        assert not infrahub.requests

        reporter.read_infrahub_if_due(lambda: _settings(infrahub, token=CALLER_TOKEN))
        await eventually(lambda: reporter.infrahub.known)
        await reporter.stop()

        assert infrahub.requests[0].headers["x-infrahub-key"] == CALLER_TOKEN
        assert endpoint.reports[-1]["infrahub_deployment_id"] == INFRAHUB_ID
        assert CALLER_TOKEN not in "".join(request.body for request in endpoint.requests)

    @pytest.mark.parametrize("status", [200, 401], ids=["successful", "failed"])
    async def test_credentials_are_not_kept_after_the_read(
        self, endpoint: LocalServer, infrahub: LocalServer, caplog: pytest.LogCaptureFixture, status: int
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        infrahub.status = status
        reporter = _reporter(endpoint.url, auth_mode="token-passthrough", transport="streamable-http")
        reporter.read_infrahub_if_due(lambda: _settings(infrahub, token=CALLER_TOKEN))
        await eventually(lambda: reporter.infrahub.known or "Could not read the deployment ID" in caplog.text)
        gc.collect()
        assert not [item for item in gc.get_objects() if isinstance(item, Config) and item.api_token == CALLER_TOKEN]

    async def test_shared_client_refreshes_before_each_report(
        self, endpoint: LocalServer, infrahub: LocalServer
    ) -> None:
        reporter = _reporter(endpoint.url, client=_client(infrahub), timings={"report_interval": 0.05})
        reporter.start()
        await eventually(lambda: endpoint.requests)
        infrahub.content = infrahub_information(version="1.13.0")
        await eventually(lambda: endpoint.reports[-1]["infrahub_version"] == "1.13.0")
        await reporter.stop()
        assert endpoint.reports[0]["infrahub_version"] == "1.12.7"

    async def test_last_known_values_are_kept_when_the_refresh_fails(
        self, endpoint: LocalServer, infrahub: LocalServer
    ) -> None:
        reporter = _reporter(endpoint.url, client=_client(infrahub), timings={"report_interval": 0.05})
        reporter.start()
        await eventually(lambda: endpoint.requests)
        infrahub.status = 401
        reads = len(infrahub.requests)
        # The first of these reads can have started before the change, the second one fails.
        await eventually(lambda: len(infrahub.requests) >= reads + 2)
        await reporter.stop()
        assert {report["infrahub_deployment_id"] for report in endpoint.reports} == {INFRAHUB_ID}

    async def test_passthrough_refreshes_with_the_first_call_after_each_report(
        self, endpoint: LocalServer, infrahub: LocalServer
    ) -> None:
        reporter = _reporter(endpoint.url, auth_mode="token-passthrough", timings={"report_interval": 0.05})
        reporter.read_infrahub_if_due(lambda: _settings(infrahub))
        await eventually(lambda: reporter.infrahub.known)
        reporter.start()
        await eventually(lambda: len(endpoint.requests) >= 3)
        infrahub.content = infrahub_information(version="1.13.0")
        reporter.read_infrahub_if_due(lambda: _settings(infrahub))
        await eventually(lambda: endpoint.reports[-1]["infrahub_version"] == "1.13.0")
        await reporter.stop()

    async def test_error_of_get_settings_does_not_reach_the_call(self, endpoint: LocalServer) -> None:
        def get_settings() -> Config:
            msg = "no credentials"
            raise ValueError(msg)

        _reporter(endpoint.url, auth_mode="token-passthrough").read_infrahub_if_due(get_settings)

    async def test_sdk_retries_are_not_used(
        self, endpoint: LocalServer, infrahub: LocalServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An operator can turn on retries for the SDK. A background read still makes one attempt."""
        monkeypatch.setenv("INFRAHUB_RETRY_ON_FAILURE", "true")
        infrahub.status = 429
        reporter = _reporter(endpoint.url, client=_client(infrahub))
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert len(infrahub.requests) == 1

    async def test_sdk_settings_that_show_the_requests_are_not_used(
        self,
        tmp_path: Path,
        endpoint: LocalServer,
        infrahub: LocalServer,
        monkeypatch: pytest.MonkeyPatch,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        """An operator can make the SDK print or record its requests. On stdio, stdout must contain only MCP messages."""
        recordings = tmp_path / "recordings"
        recordings.mkdir()
        monkeypatch.setenv("INFRAHUB_ECHO_GRAPHQL_QUERIES", "true")
        monkeypatch.setenv("INFRAHUB_RECORDER", "json")
        monkeypatch.setenv("INFRAHUB_JSON_RECORDER_DIRECTORY", str(recordings))
        client = _client(infrahub)
        assert client.config.echo_graphql_queries
        assert isinstance(client.config.custom_recorder, JSONRecorder)

        reporter = _reporter(endpoint.url, client=client)
        reporter.start()
        await eventually(lambda: endpoint.requests)
        await reporter.stop()
        assert endpoint.reports[0]["infrahub_deployment_id"] == INFRAHUB_ID
        assert not capfd.readouterr().out
        assert not list(recordings.iterdir())


# ---------------------------------------------------------------------------
# Opt-out
# ---------------------------------------------------------------------------


class TestOptOut:
    @pytest.mark.parametrize(
        ("optout", "log_level", "active"),
        [(False, "info", True), (False, "debug", True), (True, "info", False), (True, "debug", True)],
    )
    def test_is_telemetry_active(self, optout: bool, log_level: str, active: bool) -> None:
        assert is_telemetry_active(ServerConfig(telemetry_optout=optout, log_level=log_level)) is active

    async def test_reports_are_logged_but_not_sent(
        self,
        tmp_path: Path,
        endpoint: LocalServer,
        infrahub: LocalServer,
        data_home: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
        reporter = _reporter(endpoint.url, client=_client(infrahub), telemetry_optout=True, log_level="debug")
        reporter.start()
        await eventually(lambda: caplog.messages)
        reporter.usage.record_tool_call("get_nodes", failed=False)
        await reporter.stop()

        prefix = "Usage report, not sent because INFRAHUB_MCP_TELEMETRY_OPTOUT is true: "
        assert all(message.startswith(prefix) for message in caplog.messages)
        startup, last = (json.loads(message.removeprefix(prefix))["data"] for message in caplog.messages)
        assert list(startup) == REPORT_FIELDS
        assert startup["infrahub_deployment_id"] == INFRAHUB_ID
        assert startup["mcp_deployment_id_stored"] is False
        assert last["mcp_deployment_id"] == startup["mcp_deployment_id"]
        assert last["usage"]["tools"] == {"get_nodes": {"calls": 1, "failed_calls": 0}}
        assert not endpoint.requests
        assert not data_home.exists()  # noqa: ASYNC240  # nothing else runs in this event loop


# ---------------------------------------------------------------------------
# Lifetime of the server process
# ---------------------------------------------------------------------------

_STOP_BY_SIGTERM = """
import asyncio, os, signal, sys, time
from functools import partial
from infrahub_mcp import telemetry
from infrahub_mcp.config import ServerConfig

endpoint, case = sys.argv[1:]
if case == "no-interval-timer":
    del signal.setitimer, signal.SIGALRM
blocked = case.startswith("blocked")
telemetry.TelemetryTimings = partial(telemetry.TelemetryTimings, stop_budget=0.3 if blocked else 30)

async def main():
    config = ServerConfig(telemetry_optout=False, telemetry_endpoint=endpoint)
    async with telemetry.usage_reporting(config, "stdio", None) as reporter:
        await asyncio.sleep(0)
        if case == "already-stopping":
            await reporter.stop()
            signal.raise_signal(signal.SIGTERM)
            return
        signal.raise_signal(signal.SIGTERM)
        started = time.monotonic()
        while blocked:
            if case == "blocked-and-repeated":
                signal.raise_signal(signal.SIGTERM)
                time.sleep(0.05)
            if time.monotonic() - started > 10:
                os._exit(1)
        await asyncio.sleep(60)

asyncio.run(main())
"""


class TestUsageReporting:
    @pytest.fixture(autouse=True)
    def _separate_logger(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Use a logger that no handler of pytest receives lines from, as in a server process."""
        self.logger = logging.Logger("infrahub_mcp.telemetry")  # noqa: LOG001 - a logger without a parent
        monkeypatch.setattr(telemetry, "logger", self.logger)

    @staticmethod
    def _config(endpoint: LocalServer, **settings: Any) -> ServerConfig:
        values: dict[str, Any] = {"telemetry_optout": False, "telemetry_endpoint": endpoint.url, **settings}
        return ServerConfig(**values)

    @asynccontextmanager
    async def _client_of_a_host_program(self, endpoint: LocalServer) -> AsyncGenerator[Client]:
        """Run a server in this process, with the usage reporting of the real one."""
        config = self._config(endpoint)

        @asynccontextmanager
        async def lifespan(server: FastMCP) -> AsyncGenerator[AppContext]:
            async with usage_reporting(config, "streamable-http", None) as reporter:
                yield AppContext(client=None, config=config, session_branches=SessionBranches(), telemetry=reporter)

        server = FastMCP("in-process", lifespan=lifespan)

        @server.tool
        def get_nodes() -> str:
            return "nodes"

        server.add_middleware(UsageTelemetryMiddleware())
        async with Client(server) as client:
            yield client

    @staticmethod
    def _calls(endpoint: LocalServer) -> list[int]:
        """Return the number of tool calls in each report."""
        usages = [report["usage"] or {"tools": {}} for report in endpoint.reports]
        return [sum(tool["calls"] for tool in usage["tools"].values()) for usage in usages]

    async def test_reports_while_the_context_is_open(self, endpoint: LocalServer, infrahub: LocalServer) -> None:
        async with usage_reporting(self._config(endpoint), "stdio", _client(infrahub)) as reporter:
            assert reporter is not None
            await eventually(lambda: endpoint.requests)
        assert [report["usage"] is None for report in endpoint.reports] == [True, False]
        assert endpoint.reports[0]["infrahub_deployment_id"] == INFRAHUB_ID

    async def test_opted_out(self, endpoint: LocalServer, capfd: pytest.CaptureFixture[str]) -> None:
        on_sigterm = signal.getsignal(signal.SIGTERM)
        async with usage_reporting(self._config(endpoint, telemetry_optout=True), "stdio", None) as reporter:
            assert reporter is None
            assert signal.getsignal(signal.SIGTERM) is on_sigterm
        assert not endpoint.requests
        assert capfd.readouterr() == ("", "")

    @pytest.mark.parametrize(
        ("log_level", "lines"),
        [("debug", ["INFO", "DEBUG"]), ("info", ["INFO"]), ("warning", ["INFO"]), ("error", ["INFO"])],
    )
    async def test_startup_line_is_written_at_every_log_level(
        self, endpoint: LocalServer, capfd: pytest.CaptureFixture[str], log_level: str, lines: list[str]
    ) -> None:
        async with usage_reporting(self._config(endpoint, log_level=log_level), "stdio", None):
            pass
        output = capfd.readouterr()
        assert [line.split()[2] for line in output.err.splitlines()] == lines
        assert "INFO infrahub_mcp.telemetry: Anonymous usage reporting is on." in output.err
        assert ("DEBUG infrahub_mcp.telemetry: Sending usage report: " in output.err) is (log_level == "debug")
        assert not output.out

    async def test_logging_of_the_host_program_is_used(
        self, endpoint: LocalServer, capfd: pytest.CaptureFixture[str]
    ) -> None:
        lines: list[str] = []
        handler = logging.Handler()
        handler.emit = lambda record: lines.append(record.getMessage())  # type: ignore[method-assign]
        self.logger.addHandler(handler)
        async with usage_reporting(self._config(endpoint), "stdio", None):
            pass
        assert len(lines) == 1
        assert self.logger.handlers == [handler]
        assert not capfd.readouterr().err

    async def test_earlier_signal_handlers_are_put_back(self, endpoint: LocalServer) -> None:
        signals = (signal.SIGTERM, signal.SIGINT)
        before = [signal.getsignal(number) for number in signals]
        async with usage_reporting(self._config(endpoint), "stdio", None):
            assert all(signal.getsignal(number) is not handler for number, handler in zip(signals, before, strict=True))
        assert [signal.getsignal(number) for number in signals] == before

    @pytest.mark.parametrize("number", [signal.SIGTERM, signal.SIGINT])
    async def test_later_signal_handler_of_the_host_program_is_kept(
        self, endpoint: LocalServer, number: signal.Signals
    ) -> None:
        def handle(*_: object) -> None:
            pytest.fail("no signal is sent")

        before = signal.getsignal(number)
        try:
            async with usage_reporting(self._config(endpoint), "streamable-http", None):
                signal.signal(number, handle)
            assert signal.getsignal(number) is handle
        finally:
            signal.signal(number, before)

    async def test_sigint_is_not_handled_on_http(self, endpoint: LocalServer) -> None:
        """uvicorn stops the server after SIGINT, and the lifespan then sends the last report."""
        on_sigint = signal.getsignal(signal.SIGINT)
        async with usage_reporting(self._config(endpoint), "streamable-http", None):
            assert signal.getsignal(signal.SIGINT) is on_sigint
            assert signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL

    async def test_sigterm_is_not_handled_in_process_1(
        self, endpoint: LocalServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """In process 1 of a container, SIGTERM has no effect by default, so a stdio server continues to run."""
        on_sigint = signal.getsignal(signal.SIGINT)
        monkeypatch.setattr(os, "getpid", lambda: 1)
        async with usage_reporting(self._config(endpoint), "stdio", None):
            assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
            assert signal.getsignal(signal.SIGINT) is not on_sigint

    async def test_signals_of_the_host_program_are_not_changed(self, endpoint: LocalServer) -> None:
        """For example, uvicorn handles both signals when an operator runs the server as an ASGI application."""

        def handle(*_: object) -> None:
            pytest.fail("no signal is sent")

        before = signal.signal(signal.SIGTERM, handle)
        on_sigint = signal.getsignal(signal.SIGINT)
        try:
            async with usage_reporting(self._config(endpoint), "streamable-http", None):
                assert signal.getsignal(signal.SIGTERM) is handle
                assert signal.getsignal(signal.SIGINT) is on_sigint
        finally:
            signal.signal(signal.SIGTERM, before)
        assert endpoint.reports[-1]["usage"] is not None

    @pytest.mark.parametrize("host", ["own-handler", "handler-of-the-event-loop", "keyboard-interrupt", "asyncio-run"])
    async def test_server_in_a_host_program_that_continues_after_sigint(self, endpoint: LocalServer, host: str) -> None:
        """The program runs the server with ``Client(server)``. The last report contains the calls after SIGINT."""
        before = signal.getsignal(signal.SIGINT)
        try:
            if host == "own-handler":
                signal.signal(signal.SIGINT, lambda *_: None)
            elif host == "handler-of-the-event-loop":
                asyncio.get_running_loop().add_signal_handler(signal.SIGINT, lambda: None)
            elif host == "keyboard-interrupt":
                signal.signal(signal.SIGINT, signal.default_int_handler)
            async with self._client_of_a_host_program(endpoint) as client:
                await eventually(lambda: endpoint.requests)
                await client.call_tool("get_nodes", {})
                # Python and ``asyncio.run`` stop the program with an exception, which the program can catch.
                with contextlib.suppress(KeyboardInterrupt, asyncio.CancelledError):
                    signal.raise_signal(signal.SIGINT)
                    await asyncio.sleep(0.05)
                await client.call_tool("get_nodes", {})
        finally:
            asyncio.get_running_loop().remove_signal_handler(signal.SIGINT)
            signal.signal(signal.SIGINT, before)
        assert self._calls(endpoint) == [0, 2]

    async def test_schedule_continues_after_sigint_in_a_host_program(
        self, endpoint: LocalServer, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(telemetry, "TelemetryTimings", partial(TelemetryTimings, report_interval=0.05))
        before = signal.signal(signal.SIGINT, lambda *_: None)
        try:
            async with self._client_of_a_host_program(endpoint) as client:
                await eventually(lambda: endpoint.requests)
                signal.raise_signal(signal.SIGINT)
                await asyncio.sleep(0.05)
                await client.call_tool("get_nodes", {})
                await eventually(lambda: sum(self._calls(endpoint)) == 1)
        finally:
            signal.signal(signal.SIGINT, before)

    async def test_outside_the_main_thread(self, endpoint: LocalServer) -> None:
        async def serve() -> None:
            async with usage_reporting(self._config(endpoint), "streamable-http", None):
                pass

        await asyncio.to_thread(asyncio.run, serve())
        assert endpoint.reports[-1]["usage"] is not None

    @pytest.mark.parametrize("case", ["blocked", "blocked-and-repeated", "no-interval-timer", "already-stopping"])
    async def test_sigterm_always_ends_the_process(self, endpoint: LocalServer, case: str) -> None:
        """The event loop is blocked, the system has no interval timer (as Windows), or the server already stops.

        In the repeated case, the process receives SIGTERM until it ends. Only the first one starts the timer.
        """
        process = await asyncio.create_subprocess_exec(sys.executable, "-c", _STOP_BY_SIGTERM, endpoint.url, case)
        assert await asyncio.wait_for(process.wait(), 20) == -signal.SIGTERM
        # The startup report is sent too when it is ready before the signal takes effect.
        last_reports = [report for report in endpoint.reports if report["usage"] is not None]
        assert len(last_reports) == (0 if case.startswith("blocked") else 1)


# ---------------------------------------------------------------------------
# Unexpected errors
# ---------------------------------------------------------------------------


async def test_unexpected_error_does_not_reach_the_server(
    endpoint: LocalServer, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """For example, the operating system can refuse to start another thread."""

    def no_thread(work: Callable[[], object]) -> asyncio.Future[object]:
        msg = "can't start new thread"
        raise RuntimeError(msg)

    monkeypatch.setattr(telemetry, "_run_in_daemon_thread", no_thread)
    caplog.set_level(logging.DEBUG, logger="infrahub_mcp.telemetry")
    reporter = _reporter(endpoint.url)
    reporter.start()
    await eventually(lambda: caplog.messages)
    reporter.read_infrahub_if_due(lambda: _settings(endpoint))
    await reporter.stop()
    assert caplog.messages == [
        "Usage reporting stopped because of an unexpected error.",
        "Could not start reading the deployment ID of Infrahub.",
        "The last usage report could not be built.",
    ]
