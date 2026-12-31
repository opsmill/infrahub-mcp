"""Anonymous usage reports about this MCP server, sent to OpsMill.

The server sends one report when it starts, one every 24 hours and one when it stops.
``UsageReport`` lists every field of a report. The list is public, so a new field needs a
public announcement first. A report never contains an address, an account, a credential,
an argument or a result of a tool call, or any data stored in Infrahub.

``INFRAHUB_MCP_TELEMETRY_OPTOUT=true`` turns the reports off. With the log level ``debug``,
the server then still builds the reports and logs them, so an operator can read what would
be sent, but it sends nothing and stores no identifier.

Reporting must not delay a tool call, the start or the exit of the server. For that reason all
blocking work runs in daemon threads. The event loop resolves host names in worker threads
that the interpreter waits for at exit, so with an async HTTP client a host name lookup
that hangs would keep the process alive.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import stat
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from functools import partial
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID, uuid4

import anyio
import httpx
from infrahub_sdk import InfrahubClientSync
from infrahub_sdk.recorder import NoRecorder
from pydantic import AfterValidator, BaseModel, ConfigDict

from infrahub_mcp.config import AuthMode  # noqa: TC001  # pydantic reads the annotation at run time

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Callable, Generator
    from types import FrameType

    from infrahub_sdk import Config, InfrahubClient
    from infrahub_sdk.data import ServerInfo

    from infrahub_mcp.config import ServerConfig

logger = logging.getLogger(__name__)

Transport = Literal["stdio", "streamable-http"]
type _Handler = Callable[[int, FrameType | None], object] | int | None

_DOCUMENTATION_URL = "https://docs.infrahub.app/mcp/references/telemetry"
_REPORT_KIND = "infrahub-mcp"
_PAYLOAD_FORMAT = "20261230"
_MCP_VERSION = version("infrahub-mcp")
_SEND_TIMEOUT_SECONDS = 10.0
_STORE_ATTEMPTS = 5
_MAX_IDENTIFIER_FILE_BYTES = 100
_MAX_VERSION_LENGTH = 32
# The normalized form of PEP 440 without the local part, for example ``1.13.0rc1`` or ``1.13.0.dev2``. The
# release has at most three numeric parts, as in Infrahub, so that an IPv4 address is not a version.
_PUBLIC_VERSION = re.compile(r"[0-9]+(\.[0-9]+){0,2}((a|b|rc)[0-9]+)?(\.post[0-9]+)?(\.dev[0-9]+)?")


def is_telemetry_active(config: ServerConfig) -> bool:
    """Return whether the server builds usage reports: to send them, or only to log them at debug level."""
    return not config.telemetry_optout or config.log_level_debug


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


class ToolUsage(BaseModel):
    """Number of calls of one tool that have ended or that run as an MCP task."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    calls: int
    failed_calls: int


class Usage(BaseModel):
    """Usage since the previous report.

    ``sessions_opened`` is ``None`` when the sessions could not be counted. ``tools`` contains
    only the tools that were called.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    sessions_opened: int | None
    tools: dict[str, ToolUsage]


def _uuid_or_none(value: str | None) -> str | None:
    """Return the UUID in its canonical form, or ``None`` when ``value`` is not a UUID."""
    try:
        return str(UUID(value)) if value else None
    except ValueError:
        return None


def _public_version_or_none(value: str | None) -> str | None:
    """Return the version without its local part (after ``+``), or ``None`` when ``value`` is not a version."""
    public = (value or "").partition("+")[0]
    return public if len(public) <= _MAX_VERSION_LENGTH and _PUBLIC_VERSION.fullmatch(public) else None


class UsageReport(BaseModel):
    """The ``data`` of a report: the complete list of what the server sends.

    ``mcp_deployment_id_stored`` is ``False`` when the identifier could not be stored and is
    valid for this process only. ``usage`` is ``None`` in the report sent at startup. No field
    may be a float: the receiver computes the checksum from the parsed JSON, and other languages
    write floats differently.

    The two ``infrahub_`` fields are ``None`` when they were not known yet. Their values come from
    whatever answers at the address of Infrahub, so the model replaces a value that is not a UUID or
    not a version with ``None``: no other text can get into a report.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    mcp_deployment_id: str
    mcp_deployment_id_stored: bool
    mcp_version: str
    infrahub_deployment_id: Annotated[str | None, AfterValidator(_uuid_or_none)]
    infrahub_version: Annotated[str | None, AfterValidator(_public_version_or_none)]
    transport: Transport
    auth_mode: AuthMode
    read_only: bool
    uptime_seconds: int
    usage: Usage | None


def build_body(report: UsageReport) -> str:
    """Return the JSON body of a report, with the envelope and checksum that Infrahub uses for its own reports."""
    data = report.model_dump(mode="json")
    return json.dumps(
        {
            "kind": _REPORT_KIND,
            "payload_format": _PAYLOAD_FORMAT,
            "data": data,
            "checksum": hashlib.sha256(json.dumps(data).encode()).hexdigest(),
        }
    )


# ---------------------------------------------------------------------------
# Usage counter
# ---------------------------------------------------------------------------


class UsageCounter:
    """Count the tool calls and the opened sessions since the previous report.

    On stdio, one process is one session. The counter then reports one session the first time
    and none later, and ignores what the caller records about sessions.
    """

    def __init__(self, transport: Transport) -> None:
        self._is_stdio = transport == "stdio"
        self._calls: Counter[str] = Counter()
        self._failed_calls: Counter[str] = Counter()
        self._sessions_opened = 1 if self._is_stdio else 0
        self._sessions_countable = True

    def record_tool_call(self, tool: str, *, failed: bool) -> None:
        """Count one call. ``tool`` must be the name of a tool that is registered on this server."""
        self._calls[tool] += 1
        if failed:
            self._failed_calls[tool] += 1

    def record_session_opened(self) -> None:
        """Count one session that an ``initialize`` request opened."""
        if not self._is_stdio:
            self._sessions_opened += 1

    def record_call_without_session_id(self) -> None:
        """Record a tool call that had no session id issued by the transport.

        The number of sessions is then unknown until the next report.
        """
        if not self._is_stdio:
            self._sessions_countable = False

    def take(self) -> Usage:
        """Return the counts and start again from zero."""
        usage = Usage(
            sessions_opened=self._sessions_opened if self._sessions_countable else None,
            # Sorted, so that a report does not show in which order the tools were called.
            tools={
                tool: ToolUsage(calls=calls, failed_calls=self._failed_calls[tool])
                for tool, calls in sorted(self._calls.items())
            },
        )
        self._calls.clear()
        self._failed_calls.clear()
        self._sessions_opened = 0
        self._sessions_countable = True
        return usage


# ---------------------------------------------------------------------------
# Identifier of this MCP deployment
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeploymentId:
    """Random identifier of this MCP deployment, and whether it comes from the identifier file."""

    value: str
    stored: bool


def load_deployment_id(*, create: bool) -> DeploymentId:
    """Return the identifier from the identifier file. Never raises.

    With ``create``, a missing or corrupt file is written first. When there is no identifier
    to read and none can be stored, the result is a new one for this process only.
    """
    identifier: str | None = None
    try:
        path = _data_directory() / "infrahub-mcp" / "deployment_id"
        identifier = _read_identifier(path)
        if identifier is None and create:
            identifier = _store_new_identifier(path)
    except Exception:
        logger.debug("The identifier for usage reports could not be read or stored.", exc_info=True)
    if identifier is None:
        return DeploymentId(value=str(uuid4()), stored=False)
    return DeploymentId(value=identifier, stored=True)


def _data_directory() -> Path:
    """Return the directory in which the operating system keeps the application data of the current user."""
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"])
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support"
    # The XDG Base Directory Specification says to ignore a value that is not an absolute path.
    configured = Path(os.environ.get("XDG_DATA_HOME", ""))
    return configured if configured.is_absolute() else Path.home() / ".local" / "share"


def _read_identifier(path: Path) -> str | None:
    """Return the identifier in the file, or ``None`` when the file is missing or contains no version 4 UUID.

    Only a regular file is opened, because opening a named pipe waits until another process writes to it.
    """
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
        with path.open("rb", buffering=0) as stream:
            content = stream.read(_MAX_IDENTIFIER_FILE_BYTES + 1)
        if len(content) > _MAX_IDENTIFIER_FILE_BYTES:
            return None
        identifier = UUID(content.decode().strip())
    except (FileNotFoundError, ValueError):
        return None
    return str(identifier) if identifier.version == 4 else None  # noqa: PLR2004


def _store_new_identifier(path: Path) -> str | None:
    """Store a new identifier and return the stored one, which another process may have chosen.

    An MCP client can start several servers at the same moment, and they must all end up with one
    identifier. The first process that links its identifier to the ``.new`` file decides. Every
    process then writes that identifier to ``path``, so the order of the writes does not matter,
    and a process that stops halfway leaves an identifier that the next one uses.

    ``path`` must be read after the ``.new`` file. The ``.new`` file only changes once ``path`` is
    valid, so an identifier that was read while ``path`` was still invalid is the first one.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    chosen_path = path.with_name(f"{path.name}.new")
    for _ in range(_STORE_ATTEMPTS):
        with _temporary_file(path.parent, str(uuid4())) as candidate, contextlib.suppress(FileExistsError):
            os.link(candidate, chosen_path)
        chosen = _read_identifier(chosen_path)
        stored = _read_identifier(path)
        if stored is None and chosen is not None:
            with _temporary_file(path.parent, chosen) as copy:
                copy.replace(path)
            stored = chosen
        chosen_path.unlink(missing_ok=True)
        if stored is not None:
            return stored
    return None


@contextmanager
def _temporary_file(directory: Path, content: str) -> Generator[Path]:
    """Write ``content`` to a new file, which is removed at the end unless the caller moved it."""
    descriptor, name = tempfile.mkstemp(prefix=".deployment_id-", dir=directory)
    path = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(content)
        yield path
    finally:
        path.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Blocking work in daemon threads
# ---------------------------------------------------------------------------


def _run_in_daemon_thread[T](work: Callable[[], T]) -> asyncio.Future[T]:
    """Run ``work`` in a daemon thread and return a future for its result. ``work`` must not raise.

    The interpreter does not wait for a daemon thread at exit, unlike the threads of
    ``asyncio.to_thread``. Wait for the future with ``asyncio.wait`` or ``asyncio.shield``, so
    that a cancelled waiter does not cancel it.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()

    def run() -> None:
        result = work()
        # The event loop is closed when the process exits before the work is done.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(future.set_result, result)

    threading.Thread(target=run, name="infrahub-mcp-telemetry", daemon=True).start()
    return future


class ReportSender:
    """Log each report at debug level and send it once.

    Without an endpoint, the reports are logged and never sent.
    """

    def __init__(self, endpoint: str | None) -> None:
        self._endpoint = endpoint
        self._pending: set[asyncio.Future[str | None]] = set()

    def send(self, report: UsageReport) -> None:
        """Start sending a report and return immediately. A report that is not delivered is dropped."""
        body = build_body(report)
        if self._endpoint is None:
            logger.debug("Usage report, not sent because INFRAHUB_MCP_TELEMETRY_OPTOUT is true: %s", body)
            return
        logger.debug("Sending usage report: %s", body)
        sending = _run_in_daemon_thread(partial(_post, self._endpoint, body))
        self._pending.add(sending)
        sending.add_done_callback(self._finish)

    async def wait(self) -> None:
        """Wait until every report is delivered or dropped."""
        if self._pending:
            await asyncio.wait(self._pending)

    def _finish(self, sending: asyncio.Future[str | None]) -> None:
        self._pending.discard(sending)
        failure = sending.result()
        if failure is not None:
            logger.debug("The usage report was not delivered: %s", failure)


def _post(endpoint: str, body: str) -> str | None:
    """Send one report. Return the reason when the endpoint did not accept it, else ``None``. Never raises."""
    try:
        # Streamed, because the content of the response is not needed.
        with httpx.stream(
            "POST",
            endpoint,
            content=body,
            headers={"Content-Type": "application/json", "User-Agent": "infrahub-mcp"},
            timeout=_SEND_TIMEOUT_SECONDS,
            follow_redirects=False,
        ) as response:
            return None if response.is_success else f"the endpoint answered with HTTP status {response.status_code}"
    except Exception as exc:  # noqa: BLE001  # whatever goes wrong here must not reach the server
        return f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------------------
# Deployment ID and version of Infrahub
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TelemetryTimings:
    """Durations of the reporting schedule, in seconds."""

    report_interval: float = 24 * 60 * 60
    infrahub_read_timeout: float = 10
    infrahub_retry_delay: float = 60
    stop_budget: float = 1.5


class InfrahubInformation:
    """Read the deployment ID and version of Infrahub in the background, and keep the last known values.

    At most one read runs at a time.
    """

    def __init__(self, timings: TelemetryTimings) -> None:
        self.known: ServerInfo | None = None
        self._timings = timings
        self._due = True
        self._not_before = time.monotonic()
        self._reading: asyncio.Future[ServerInfo | str] | None = None

    def mark_due(self) -> None:
        """Make the next ``read_if_due`` read the values again."""
        self._due = True

    def read_if_due(self, get_settings: Callable[[], Config]) -> None:
        """Start a read when the values are unknown or marked as due, and return immediately.

        ``get_settings`` is called only when a read starts.
        """
        if self._due and self._reading is None and time.monotonic() >= self._not_before:
            self.read(get_settings())

    def read(self, settings: Config) -> None:
        """Start a read with the address and credentials in the SDK ``settings``, unless one is running."""
        if self._reading is None:
            self._reading = _run_in_daemon_thread(
                partial(_read_server_information, settings, self._timings.infrahub_read_timeout)
            )
            self._reading.add_done_callback(self._finish)

    async def wait(self) -> None:
        """Wait for the running read, if any, but not longer than the read timeout."""
        if self._reading is not None:
            await asyncio.wait({self._reading}, timeout=self._timings.infrahub_read_timeout)

    def _finish(self, reading: asyncio.Future[ServerInfo | str]) -> None:
        self._reading = None
        result = reading.result()
        if isinstance(result, str):
            self._due = True
            self._not_before = time.monotonic() + self._timings.infrahub_retry_delay
            logger.debug("Could not read the deployment ID and version of Infrahub: %s", result)
        else:
            self.known = result
            self._due = False


def _read_server_information(config: Config, request_timeout: float) -> ServerInfo | str:
    """Read the deployment ID and version of Infrahub, or return the reason for the failure. Never raises.

    Creates a synchronous SDK client, so that the TLS certificates are loaded and the host name is looked
    up in this thread. There is one attempt: a failed read is repeated later.
    An answer without a valid deployment ID is a failed read, because it may not come from Infrahub.

    The reason names only the type of an error. Its message can contain the address or the answer.
    """
    try:
        settings = config.model_copy(
            update={
                "timeout": request_timeout,
                "retry_on_failure": False,
                "rate_limit_retry_enabled": False,
                # An operator can turn these two on to debug the SDK. The first one prints each query to stdout,
                # which must contain only MCP messages on stdio. The second one writes each request to a file.
                "echo_graphql_queries": False,
                "custom_recorder": NoRecorder(),
            }
        )
        information = InfrahubClientSync(config=settings).get_server_information()
    except Exception as exc:  # noqa: BLE001  # whatever goes wrong here must not reach the server
        return type(exc).__name__
    return information if _uuid_or_none(information.deployment_id) else "the answer contains no valid deployment ID"


# ---------------------------------------------------------------------------
# Reporter
# ---------------------------------------------------------------------------


class TelemetryReporter:  # pylint: disable=too-many-instance-attributes  # joins the parts above
    """Build and send the usage reports during the lifetime of the server process.

    ``client`` is the client shared by all requests, or ``None`` in the passthrough modes. Create a
    reporter only when ``is_telemetry_active`` returns ``True``. Except for a cancellation of the
    caller, no method raises.
    """

    def __init__(
        self,
        config: ServerConfig,
        transport: Transport,
        client: InfrahubClient | None,
        timings: TelemetryTimings | None = None,
    ) -> None:
        self._config = config
        self._transport = transport
        self._client = client
        self._timings = timings or TelemetryTimings()
        self.usage = UsageCounter(transport)
        self.infrahub = InfrahubInformation(self._timings)
        self._sender = ReportSender(None if config.telemetry_optout else config.telemetry_endpoint)
        self._started_at = time.monotonic()
        self._deployment_id: asyncio.Future[DeploymentId] | None = None
        self._schedule: asyncio.Task[None] | None = None
        self._stopping: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Start the reporting schedule in the background and return immediately."""
        self._schedule = asyncio.create_task(self._run_schedule(), name="infrahub-mcp-telemetry")

    def read_infrahub_if_due(self, get_settings: Callable[[], Config]) -> None:
        """Start reading the deployment ID of Infrahub when it is unknown or due for a refresh.

        Call this after a successful tool call. ``get_settings`` returns the SDK settings for that request,
        with its credentials. It is called before this method returns, and only when a read starts, so it
        must not block. The credentials are not kept after the read.
        """
        try:
            self.infrahub.read_if_due(get_settings)
        except Exception:
            logger.debug("Could not start reading the deployment ID of Infrahub.", exc_info=True)

    async def stop(self) -> None:
        """Send the last report. Returns within the stop budget, also when the caller is cancelled.

        A second call waits for the first one. When the startup report is not built yet, only the
        last report is sent: it has the same fields and the usage.
        """
        if self._schedule is None:
            return
        if self._stopping is None:
            # A task of its own, so that a cancellation of the caller does not interrupt it.
            self._stopping = asyncio.create_task(self._stop(self._schedule))
        with anyio.CancelScope(shield=True):
            try:
                await asyncio.wait({self._stopping})
            except asyncio.CancelledError:
                # Ctrl+C cancels the main task of the server directly, which the scope does not prevent.
                await asyncio.wait({self._stopping})
                raise

    async def _stop(self, schedule: asyncio.Task[None]) -> None:
        schedule.cancel()
        sending = asyncio.create_task(self._send_last_report())
        await asyncio.wait({sending, schedule}, timeout=self._timings.stop_budget)
        if not sending.done():
            sending.cancel()
            logger.debug("The server stopped before the last usage report was delivered.")

    async def _send_last_report(self) -> None:
        try:
            await self._report(with_usage=True)
            await self._sender.wait()
        except Exception:
            logger.debug("The last usage report could not be built.", exc_info=True)

    async def _run_schedule(self) -> None:
        try:
            await self._send_scheduled_reports()
        except Exception:
            logger.debug("Usage reporting stopped because of an unexpected error.", exc_info=True)

    async def _send_scheduled_reports(self) -> None:
        """Send the startup report, then one report per interval."""
        self._load_deployment_id()
        await self._read_with_shared_client()
        await self._report(with_usage=False)
        while True:
            await asyncio.sleep(self._timings.report_interval)
            await self._read_with_shared_client()
            await self._report(with_usage=True)
            if self._client is None:
                self.infrahub.mark_due()

    async def _read_with_shared_client(self) -> None:
        """Read the deployment ID and version of Infrahub, unless every request has its own credentials."""
        if self._client is not None:
            self.infrahub.read(self._client.config)
            await self.infrahub.wait()

    def _load_deployment_id(self) -> asyncio.Future[DeploymentId]:
        """Start loading the identifier of this MCP deployment on the first call, and return its future."""
        if self._deployment_id is None:
            self._deployment_id = _run_in_daemon_thread(
                partial(load_deployment_id, create=not self._config.telemetry_optout)
            )
        return self._deployment_id

    async def _report(self, *, with_usage: bool) -> None:
        """Build a report from the current values and start sending it."""
        deployment_id = await asyncio.shield(self._load_deployment_id())
        infrahub = self.infrahub.known
        self._sender.send(
            UsageReport(
                mcp_deployment_id=deployment_id.value,
                mcp_deployment_id_stored=deployment_id.stored,
                mcp_version=_MCP_VERSION,
                infrahub_deployment_id=infrahub.deployment_id if infrahub else None,
                infrahub_version=infrahub.version if infrahub else None,
                transport=self._transport,
                auth_mode=self._config.auth_mode,
                read_only=self._config.read_only,
                uptime_seconds=int(time.monotonic() - self._started_at),
                usage=self.usage.take() if with_usage else None,
            )
        )


# ---------------------------------------------------------------------------
# Lifetime of the server process
# ---------------------------------------------------------------------------


@asynccontextmanager
async def usage_reporting(
    config: ServerConfig, transport: Transport, client: InfrahubClient | None
) -> AsyncGenerator[TelemetryReporter | None]:
    """Send the usage reports while the server runs. Yields ``None`` when the server builds no reports.

    ``client`` is the client shared by all requests, or ``None`` in the passthrough modes.
    """
    if not is_telemetry_active(config):
        yield None
        return
    _log_to_stderr()
    if not config.telemetry_optout:
        # The operator must be able to read this line at every log level.
        logger.setLevel(logging.INFO)
        logger.info(
            "Anonymous usage reporting is on. Set INFRAHUB_MCP_TELEMETRY_OPTOUT=true to turn it off. "
            "Reported fields: %s",
            _DOCUMENTATION_URL,
        )
    logger.setLevel(config.log_level.upper())
    timings = TelemetryTimings()
    reporter = TelemetryReporter(config, transport, client, timings)
    with _SignalHandlers(reporter, transport, timings.stop_budget):
        reporter.start()
        try:
            yield reporter
        finally:
            await reporter.stop()


def _log_to_stderr() -> None:
    """Write the log lines of this module to stderr, unless the process already has a handler that receives them.

    The server configures no logging, and without a handler Python drops every line below ``warning``.
    """
    if not logger.hasHandlers():
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        logger.addHandler(handler)


def _cancels_current_task(handler: _Handler) -> bool:
    """Return whether ``handler`` is the SIGINT handler of ``asyncio.run`` and cancels the task that calls this."""
    return (
        isinstance(handler, partial)
        and isinstance(getattr(handler.func, "__self__", None), asyncio.Runner)
        and asyncio.current_task() in handler.keywords.values()
    )


class _SignalHandlers:
    """Send the last report when SIGTERM or SIGINT stops the server. The signal then takes its usual effect.

    Without these handlers, the last report is lost or late in the following cases:

    - SIGTERM on stdio ends the process at once.
    - SIGTERM on HTTP ends the process after uvicorn has closed the connections, because uvicorn then
      puts the earlier handler back and raises the signal again.
    - SIGINT on stdio stops the server, but the lifespan exits only when the MCP client closes the standard
      input or sends another message, because a thread reads the standard input. The client can end the
      process before that.

    SIGTERM still ends the process with the status of that signal, at most ``budget`` seconds later.

    Nothing is reported after the last report, so a signal is taken over only when it stops the
    server. In every other case its handler is not touched, and the last report is sent when the lifespan
    exits:

    - Neither signal is taken over when the program that runs this server handles SIGTERM itself.
    - SIGTERM is not taken over in process 1 of a container, where it has no effect by default.
    - SIGINT is taken over only on stdio, and only from ``asyncio.run`` when it cancels the task that
      runs the server. This is the case for the ``infrahub-mcp`` command and for ``fastmcp run``. Any other handler
      belongs to a program that can continue after SIGINT. This includes Python's own handler: it stops
      the event loop with a ``KeyboardInterrupt``, so no report could be sent, and the program can
      catch the exception and run the event loop again.

    A handler that the program installs later stays in place. On Windows, another process can only end
    this one without a signal, and there is no report then.
    """

    def __init__(self, reporter: TelemetryReporter, transport: Transport, budget: float) -> None:
        self._reporter = reporter
        self._is_stdio = transport == "stdio"
        self._budget = budget
        self._loop = asyncio.get_running_loop()
        self._tasks: list[asyncio.Task[None]] = []
        self._previous_on_sigint = signal.getsignal(signal.SIGINT)
        self._terminated = False

    def __enter__(self) -> None:
        # Python runs signal handlers in the main thread, and only that thread can install them.
        if threading.current_thread() is not threading.main_thread():
            return
        if signal.getsignal(signal.SIGTERM) is not signal.SIG_DFL:
            return
        if os.getpid() != 1:
            signal.signal(signal.SIGTERM, self._on_sigterm)
        if self._is_stdio and _cancels_current_task(self._previous_on_sigint):
            signal.signal(signal.SIGINT, self._on_sigint)

    def __exit__(self, *_: object) -> None:
        self._put_back(signal.SIGINT, self._on_sigint, self._previous_on_sigint)
        if self._terminated:
            self._end_process()
        else:
            self._put_back(signal.SIGTERM, self._on_sigterm, signal.SIG_DFL)

    @staticmethod
    def _put_back(signum: signal.Signals, own: _Handler, earlier: _Handler) -> None:
        """Replace ``own`` by the earlier handler, unless the program has installed another one since then."""
        # Not compared with ``is``, because each access to a method creates a new object.
        if signal.getsignal(signum) == own:
            signal.signal(signum, earlier)

    def _on_sigterm(self, signum: int, frame: FrameType | None) -> None:  # noqa: ARG002
        if self._terminated:
            # The server can receive SIGTERM twice: when the MCP client sends it to the process group,
            # ``uvx`` passes it on as well. The second one must not start the timer again, because the
            # process would then end later than ``budget`` seconds after the first one.
            return
        self._terminated = True
        if hasattr(signal, "setitimer"):
            # Ends the process in time also when the event loop is blocked.
            signal.signal(signal.SIGALRM, self._end_process)
            signal.setitimer(signal.ITIMER_REAL, self._budget)
        self._start_last_report()

    def _on_sigint(self, signum: int, frame: FrameType | None) -> None:
        self._start_last_report()
        if callable(self._previous_on_sigint):
            self._previous_on_sigint(signum, frame)

    def _start_last_report(self) -> None:
        # ``call_soon_threadsafe`` is the only method of the event loop that a signal handler can call. It
        # raises an error when the loop is closed: it is then too late for a report.
        with contextlib.suppress(RuntimeError):
            self._loop.call_soon_threadsafe(self._create_task)

    def _create_task(self) -> None:
        self._tasks.append(self._loop.create_task(self._send_last_report()))

    async def _send_last_report(self) -> None:
        await self._reporter.stop()
        if self._terminated:
            self._end_process()

    @staticmethod
    def _end_process(*_: object) -> None:
        """End the process with SIGTERM."""
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)
