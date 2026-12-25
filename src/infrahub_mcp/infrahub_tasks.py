"""Infrahub tasks: read the state of a task that Infrahub runs, and follow it to its end.

An Infrahub task is a run in Infrahub's own task manager (``InfrahubTask`` in GraphQL),
such as a generator run or the computation of a branch diff. It is not an MCP task:
stopping the MCP task does not stop the Infrahub task.
"""

from __future__ import annotations

import ast
import contextlib
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from infrahub_sdk.client import InfrahubClient

    from infrahub_mcp.mcp_tasks import Wait

COMPLETED = "COMPLETED"
RUNNING = "RUNNING"
FAILED_STATES = frozenset({"FAILED", "CRASHED", "CANCELLED"})
FINAL_STATES = FAILED_STATES | {COMPLETED}

MAX_MESSAGE_LENGTH = 500
# The most that Infrahub returns in one query. It returns the oldest lines first, for all the tasks together.
MAX_LOG_LINES = 10_000
_MAX_ERROR_LINES = 10
_ERROR_SEVERITIES = frozenset({"error", "critical"})

_FIRST_POLL_SECONDS = 1.0
# Infrahub stores the last log line of a task about two seconds after its final state.
_LOG_DELAY_SECONDS = 1.0
_LOG_READS = 4

_TASK_STATE_QUERY = """
query TaskState($ids: [String]) {
  InfrahubTask(ids: $ids) { edges { node { id title workflow state branch } } }
}
"""
_TASK_LOGS_QUERY = """
query TaskLogs($ids: [String], $limit: Int, $log_limit: Int) {
  InfrahubTask(ids: $ids, limit: $limit, log_limit: $log_limit) {
    edges { node { id logs { edges { node { message severity } } } } }
  }
}
"""

# The task manager ends each log with "Finished in state Failed('<message>')", or
# "Finished in state TimedOut('<message>', type=FAILED)".
_FINAL_LOG_LINE = re.compile(r"Finished in state (?P<name>\w+)\((?P<message>.*?)(?:, type=\w+)?\)\s*$", re.DOTALL)
_COMPLETED_NAME = "Completed"
_FAILED_STEP_MESSAGE = "Task run encountered an exception"


@dataclass(frozen=True)
class TaskState:
    """State of one Infrahub task."""

    id: str
    title: str
    workflow: str
    state: str
    branch: str | None

    @property
    def is_final(self) -> bool:
        """Whether the task has ended, with or without an error."""
        return self.state in FINAL_STATES


def edges(data: dict[str, Any], field: str) -> list[dict[str, Any]]:
    """Return the nodes of a paginated GraphQL field."""
    return [edge["node"] for edge in data[field]["edges"]]


def shorten(text: str) -> str:
    """Return the first line of ``text``, cut to ``MAX_MESSAGE_LENGTH`` characters.

    The next lines of a task log are Python tracebacks, which say nothing to the user.
    """
    first_line = text.strip().split("\n", 1)[0]
    if len(first_line) <= MAX_MESSAGE_LENGTH:
        return first_line
    return f"{first_line[:MAX_MESSAGE_LENGTH]}… ({len(first_line)} characters)"


async def follow_task(wait: Wait, client: InfrahubClient, task_id: str) -> TaskState | None:
    """Follow a task until it ends or ``wait`` is over, and return its last known state.

    Returns ``None`` when Infrahub has no task with this id.
    """
    task: TaskState | None = None
    poll_seconds = _FIRST_POLL_SECONDS
    while True:
        data = await wait.query(client, _TASK_STATE_QUERY, {"ids": [task_id]})
        if data is not None:
            nodes = edges(data, "InfrahubTask")
            if not nodes:
                return None
            task = TaskState(**nodes[0])
            if task.is_final:
                return task
            # Until a task runs, its title is a random name.
            await wait.report(f"{task.title}: running" if task.state == RUNNING else "Waiting for an Infrahub worker")
        if not await wait.pause(poll_seconds):
            return task
        poll_seconds = min(poll_seconds * 2, wait.poll_seconds)


@dataclass(frozen=True)
class TaskOutcome:
    """What the log of a finished task says about its result."""

    message: str | None
    errors: list[str]


def _own_message(line: str, state: str) -> str | None:
    """Return the message of a task that ended in ``state``, or ``None`` when ``line`` is not its final line.

    The steps of a task write the same kind of final line in its log. A step can fail and
    be tried again, and its line can be stored before the one of the task.
    """
    final = _FINAL_LOG_LINE.search(line)
    if final is None or (final["name"] == _COMPLETED_NAME) != (state == COMPLETED):
        return None
    message = final["message"]
    with contextlib.suppress(SyntaxError, ValueError):
        message = str(ast.literal_eval(message))
    return None if message.startswith(_FAILED_STEP_MESSAGE) else shorten(message)


def _outcome(lines: list[dict[str, Any]], state: str) -> TaskOutcome:
    """Read the result of a task that ended in ``state`` from its log."""
    message: str | None = None
    errors: list[str] = []
    for line in reversed(lines):
        if message is None and (own_message := _own_message(line["message"], state)) is not None:
            message = own_message
        elif line["severity"] in _ERROR_SEVERITIES and len(errors) < _MAX_ERROR_LINES:
            errors.append(shorten(line["message"]))
    return TaskOutcome(message=message, errors=errors[::-1])


async def read_outcomes(wait: Wait, client: InfrahubClient, states: dict[str, str]) -> dict[str, TaskOutcome]:
    """Read the logs of finished tasks, once Infrahub has stored their last line.

    ``states`` maps the ID of each task to its final state, and every task gets an outcome.
    Infrahub does not store a last line for a task that completed without a message, so the
    outcome is returned without a message after a few reads.
    """
    outcomes = {task_id: TaskOutcome(message=None, errors=[]) for task_id in states}
    if not states:
        return outcomes
    variables = {"ids": list(states), "limit": len(states), "log_limit": MAX_LOG_LINES}
    for read in range(_LOG_READS):
        data = await wait.query(client, _TASK_LOGS_QUERY, variables)
        if data is not None:
            read_now = {
                node["id"]: _outcome(edges(node, "logs"), states[node["id"]]) for node in edges(data, "InfrahubTask")
            }
            outcomes |= read_now
            if all(outcome.message is not None for outcome in read_now.values()):
                break
        if read == _LOG_READS - 1 or not await wait.pause(_LOG_DELAY_SECONDS):
            break
    return outcomes
