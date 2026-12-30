"""Settings for the whole test run.

pytest imports this file before any test module, so the settings are in effect when
``infrahub_mcp.server`` loads its configuration at import.
"""

from __future__ import annotations

import os
import signal
from contextlib import ExitStack
from typing import TYPE_CHECKING

import pytest

from tests.utils import run_local_server

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from tests.utils import LocalServer

# No test may send a usage report to OpsMill. Tests of the reports set both settings themselves.
# The endpoint is a port on this machine that refuses connections, in case a test turns reporting on
# without choosing an endpoint.
os.environ["INFRAHUB_MCP_TELEMETRY_OPTOUT"] = "true"
os.environ["INFRAHUB_MCP_TELEMETRY_ENDPOINT"] = "http://127.0.0.1:9/infrahub-mcp"

# A script that runs pytest in the background makes it ignore SIGINT. The server processes that the
# tests start would inherit that, and the tests of SIGINT would fail.
if signal.getsignal(signal.SIGINT) is signal.SIG_IGN:
    signal.signal(signal.SIGINT, signal.default_int_handler)


@pytest.fixture
def start_server() -> Iterator[Callable[..., LocalServer]]:
    """Return a function that starts a ``LocalServer`` for the duration of the test."""
    with ExitStack() as running:

        def start(**options: object) -> LocalServer:
            return running.enter_context(run_local_server(**options))

        yield start
