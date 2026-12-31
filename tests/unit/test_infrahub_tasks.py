"""Tests for following an Infrahub task to its end, reading its outcome from its log, and wait_for_task.

The log lines have the format of the ones that Infrahub 1.12 stores for its own tasks.
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from infrahub_sdk.exceptions import ServerNotReachableError

from infrahub_mcp import infrahub_tasks, mcp_tasks
from infrahub_mcp.infrahub_tasks import MAX_MESSAGE_LENGTH, TaskOutcome, follow_task, read_outcomes
from infrahub_mcp.mcp_tasks import Wait
from infrahub_mcp.tools.long_running import wait_for_task
from tests.unit.conftest import make_app_context, make_request_context

if TYPE_CHECKING:
    from infrahub_mcp.context import AppContext

_TASK_ID = "d55f23f5-589c-4227-9324-fae27aded98a"
_OTHER_TASK_ID = "a4179bdf-a625-4513-ba6b-77b294da5532"
_COMPLETED_TASK = {_TASK_ID: "COMPLETED"}
_OUTAGE = ServerNotReachableError(address="http://infrahub.test")
_START = ("info", "Beginning flow run 'Execute generator gen-ok' for flow 'request-generator-definition-run'")
_MESSAGE_WITH_TRACEBACK = (
    "Flow run encountered an exception: GraphQLError: Query failed\n"
    'Traceback (most recent call last):\n  File "tasks.py", line 12, in run\n'
)
_SUCCESS = "Successfully run 3 generators"
_COMPLETED = ("info", f"Finished in state Completed('{_SUCCESS}')")
_FAILURE = "1 of 3 generators failed"
_FAILED = ("error", f"Finished in state Failed('{_FAILURE}')")
_STEP_COMPLETED = ("info", "Finished in state Completed('Loaded 3 racks')")
_STEP_ERROR = "Finished in state Failed('Task run encountered an exception ValueError: no rack')"
_STEP_FAILED = ("error", _STEP_ERROR)


@pytest.fixture(autouse=True)
def _short_delays(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_FIRST_POLL_SECONDS", "_LOG_DELAY_SECONDS"):
        monkeypatch.setattr(infrahub_tasks, name, 0.001)


def _ctx(app_ctx: AppContext | None = None) -> MagicMock:
    return make_request_context(app_ctx or make_app_context())


def _reported(ctx: MagicMock) -> list[str]:
    return [call.kwargs["message"] for call in ctx.report_progress.await_args_list]


def _infrahub(*answers: dict[str, Any] | Exception) -> MagicMock:
    """Stand in for the SDK client: each query gets the next answer."""
    return MagicMock(execute_graphql=AsyncMock(side_effect=answers))


def _state(state: str, title: str = "Execute generator gen-ok") -> dict[str, Any]:
    node = {
        "id": _TASK_ID,
        "title": title,
        "workflow": "request-generator-definition-run",
        "state": state,
        "branch": "mcp/session-1",
    }
    return {"InfrahubTask": {"edges": [{"node": node}]}}


def _logs(*lines: tuple[str, str], **other_tasks: list[tuple[str, str]]) -> dict[str, Any]:
    """Build the answer with the log of the task, and the logs of ``other_tasks`` by task ID."""
    return {
        "InfrahubTask": {
            "edges": [
                {
                    "node": {
                        "id": task_id,
                        "logs": {
                            "edges": [{"node": {"severity": severity, "message": text}} for severity, text in log]
                        },
                    }
                }
                for task_id, log in {_TASK_ID: list(lines), **other_tasks}.items()
            ]
        }
    }


class TestFollowTask:
    @pytest.mark.parametrize("final_state", ["COMPLETED", "FAILED", "CRASHED", "CANCELLED"])
    async def test_follows_the_task_to_its_final_state(self, final_state: str) -> None:
        ctx = _ctx()
        client = _infrahub(
            _state("SCHEDULED", title="marigold-quokka"),
            _state("PENDING", title="marigold-quokka"),
            _state("RUNNING"),
            _state(final_state),
        )

        task = await follow_task(Wait(ctx), client, _TASK_ID)

        assert task is not None
        assert (task.id, task.state, task.is_final) == (_TASK_ID, final_state, True)
        assert _reported(ctx) == [
            "Waiting for an Infrahub worker",
            "Waiting for an Infrahub worker",
            "Execute generator gen-ok: running",
        ]

    async def test_unknown_task_gives_none(self) -> None:
        client = _infrahub({"InfrahubTask": {"edges": []}})

        assert await follow_task(Wait(_ctx()), client, _TASK_ID) is None

    async def test_wait_over_gives_the_state_of_the_running_task(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.01)
        client = MagicMock(execute_graphql=AsyncMock(return_value=_state("RUNNING")))

        async with asyncio.timeout(5):
            task = await follow_task(Wait(_ctx()), client, _TASK_ID)

        assert task is not None
        assert (task.state, task.is_final) == ("RUNNING", False)

    async def test_task_is_followed_again_after_an_outage(self) -> None:
        client = _infrahub(_state("RUNNING"), _OUTAGE, _OUTAGE, _state("COMPLETED"))

        task = await follow_task(Wait(_ctx()), client, _TASK_ID)

        assert task is not None
        assert task.state == "COMPLETED"

    async def test_server_stop_during_an_outage_gives_the_last_known_state(self) -> None:
        app_ctx = make_app_context()

        async def answer(**_: Any) -> dict[str, Any]:  # noqa: RUF029
            if client.execute_graphql.await_count == 1:
                return _state("RUNNING")
            app_ctx.stopping.set()
            raise _OUTAGE

        client = MagicMock(execute_graphql=AsyncMock(side_effect=answer))

        task = await follow_task(Wait(_ctx(app_ctx)), client, _TASK_ID)

        assert task is not None
        assert (task.state, task.is_final) == ("RUNNING", False)


class TestReadOutcomes:
    @pytest.mark.parametrize(
        ("state", "final_line", "message"),
        [
            pytest.param("COMPLETED", _COMPLETED, _SUCCESS, id="completed"),
            pytest.param("FAILED", _FAILED, _FAILURE, id="failed"),
            pytest.param(
                "CRASHED",
                ("error", "Finished in state Crashed('Execution was aborted by a termination signal.')"),
                "Execution was aborted by a termination signal.",
                id="crashed",
            ),
            pytest.param(
                "CANCELLED",
                ("error", "Finished in state Cancelled('The delivery was cancelled.')"),
                "The delivery was cancelled.",
                id="cancelled",
            ),
            pytest.param(
                "FAILED",
                (
                    "error",
                    "Finished in state TimedOut('Flow run exceeded timeout of 10.0 second(s)', type=FAILED)",
                ),
                "Flow run exceeded timeout of 10.0 second(s)",
                id="state-name-that-is-not-its-type",
            ),
            pytest.param(
                "FAILED",
                ("error", "Finished in state Failed('beta (InfraDevice, type=LEAF) has no rack')"),
                "beta (InfraDevice, type=LEAF) has no rack",
                id="type-in-the-message",
            ),
            pytest.param(
                "FAILED",
                (
                    "error",
                    "Finished in state Failed('1 of 3 generators failed, 2 succeeded: "
                    "beta (18f477d0-c681-4387-35c9-c5134ec4c3dd): beta has no rack')",
                ),
                "1 of 3 generators failed, 2 succeeded: beta (18f477d0-c681-4387-35c9-c5134ec4c3dd): beta has no rack",
                id="parentheses-in-the-message",
            ),
            pytest.param(
                "FAILED",
                (
                    "error",
                    'Finished in state Failed("Flow run encountered an exception: ValueError: it\'s wrong")',
                ),
                "Flow run encountered an exception: ValueError: it's wrong",
                id="quote-in-the-message",
            ),
            pytest.param(
                "FAILED",
                ("error", f"Finished in state Failed({_MESSAGE_WITH_TRACEBACK!r})"),
                "Flow run encountered an exception: GraphQLError: Query failed",
                id="traceback-after-the-first-line",
            ),
            pytest.param(
                "FAILED",
                ("error", f"Finished in state Failed('{'x' * 501}')"),
                f"{'x' * MAX_MESSAGE_LENGTH}… (501 characters)",
                id="long-message",
            ),
            pytest.param(
                "COMPLETED",
                ("info", f"Finished in state Completed('{'x' * 500}')"),
                "x" * 500,
                id="longest-uncut-message",
            ),
        ],
    )
    async def test_message_is_the_reason_that_ends_the_log(
        self, state: str, final_line: tuple[str, str], message: str
    ) -> None:
        client = _infrahub(_logs(_START, final_line))

        outcomes = await read_outcomes(Wait(_ctx()), client, {_TASK_ID: state})

        assert outcomes == {_TASK_ID: TaskOutcome(message=message, errors=[])}

    @pytest.mark.parametrize(
        ("state", "answers", "message", "errors"),
        [
            pytest.param("COMPLETED", [_logs(_STEP_FAILED, _COMPLETED)], _SUCCESS, [_STEP_ERROR], id="failed-step"),
            pytest.param("COMPLETED", [_logs(_STEP_FAILED)], None, [_STEP_ERROR], id="failed-step-and-no-last-line"),
            pytest.param(
                "COMPLETED", [_logs(), _logs(_START), _logs(_START, _COMPLETED)], _SUCCESS, [], id="late-last-line"
            ),
            pytest.param("COMPLETED", [_logs(_START)], None, [], id="no-last-line"),
            pytest.param(
                "FAILED",
                [_logs(_STEP_COMPLETED), _logs(_STEP_COMPLETED, _FAILED)],
                _FAILURE,
                [],
                id="failed-task-with-completed-step",
            ),
            pytest.param(
                "FAILED",
                [_logs(_STEP_FAILED), _logs(_STEP_FAILED, _FAILED)],
                _FAILURE,
                [_STEP_ERROR],
                id="failed-task-with-failed-step",
            ),
            pytest.param(
                "FAILED", [_logs(_STEP_FAILED)], None, [_STEP_ERROR], id="failed-task-with-failed-step-and-no-last-line"
            ),
        ],
    )
    async def test_only_the_last_line_of_the_task_is_its_message(
        self, state: str, answers: list[dict[str, Any]], message: str | None, errors: list[str]
    ) -> None:
        """Infrahub stores this line after the final state, or never, and the steps of the task write similar lines."""
        client = _infrahub(*answers, *[answers[-1]] * 10)

        async with asyncio.timeout(5):
            outcomes = await read_outcomes(Wait(_ctx()), client, {_TASK_ID: state})

        assert outcomes == {_TASK_ID: TaskOutcome(message=message, errors=errors)}

    async def test_reads_the_end_of_a_long_log(self) -> None:
        """Infrahub returns the oldest lines first, and refuses to return more than 10,000."""
        log = [*(("info", f"line {number}") for number in range(9_999)), _COMPLETED]

        async def answer(*, variables: dict[str, Any], **_: Any) -> dict[str, Any]:  # noqa: RUF029
            assert variables["log_limit"] <= 10_000
            return _logs(*log[: variables["log_limit"]])

        client = MagicMock(execute_graphql=answer)

        outcomes = await read_outcomes(Wait(_ctx()), client, _COMPLETED_TASK)

        assert outcomes[_TASK_ID].message == _SUCCESS

    async def test_wait_over_gives_what_the_log_says_so_far(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)
        client = _infrahub(_logs(_START, ("error", "beta has no rack")))

        outcomes = await read_outcomes(Wait(_ctx()), client, {_TASK_ID: "FAILED"})

        assert outcomes == {_TASK_ID: TaskOutcome(message=None, errors=["beta has no rack"])}

    async def test_log_is_read_again_after_an_outage(self) -> None:
        client = _infrahub(_state("COMPLETED"), _OUTAGE, _logs(_START, _COMPLETED))
        wait = Wait(_ctx())
        await follow_task(wait, client, _TASK_ID)

        outcomes = await read_outcomes(wait, client, _COMPLETED_TASK)

        assert outcomes[_TASK_ID].message == _SUCCESS

    async def test_errors_are_the_first_lines_of_the_error_and_critical_lines(self) -> None:
        client = _infrahub(
            _logs(
                _START,
                ("warning", "beta has no site"),
                ("error", 'Unable to run the generator\nTraceback (most recent call last):\n  File "gen.py", line 3'),
                ("critical", "y" * 600),
                _FAILED,
            )
        )

        outcomes = await read_outcomes(Wait(_ctx()), client, {_TASK_ID: "FAILED"})

        assert outcomes[_TASK_ID].errors == [
            "Unable to run the generator",
            f"{'y' * MAX_MESSAGE_LENGTH}… (600 characters)",
        ]

    async def test_only_the_last_ten_errors_are_returned(self) -> None:
        client = _infrahub(_logs(*[("error", f"error {number}") for number in range(15)], _COMPLETED))

        outcomes = await read_outcomes(Wait(_ctx()), client, _COMPLETED_TASK)

        assert outcomes[_TASK_ID].errors == [f"error {number}" for number in range(5, 15)]

    async def test_each_of_several_tasks_gets_its_own_outcome(self) -> None:
        """The answer is complete only when the log of the slowest task has its last line."""
        failed = [("error", "beta has no rack"), _FAILED]
        client = _infrahub(
            _logs(_START, _COMPLETED, **{_OTHER_TASK_ID: failed[:1]}),
            _logs(_START, _COMPLETED, **{_OTHER_TASK_ID: failed}),
        )

        outcomes = await read_outcomes(Wait(_ctx()), client, {_TASK_ID: "COMPLETED", _OTHER_TASK_ID: "FAILED"})

        assert outcomes == {
            _TASK_ID: TaskOutcome(message=_SUCCESS, errors=[]),
            _OTHER_TASK_ID: TaskOutcome(message=_FAILURE, errors=["beta has no rack"]),
        }


class TestWaitForTask:
    @pytest.mark.parametrize(
        ("state", "lines", "message", "errors"),
        [
            pytest.param("COMPLETED", (_COMPLETED,), _SUCCESS, [], id="completed"),
            pytest.param("COMPLETED", (), None, [], id="completed-without-message"),
            pytest.param(
                "FAILED",
                (("error", "beta has no rack"), _FAILED),
                _FAILURE,
                ["beta has no rack"],
                id="failed",
            ),
        ],
    )
    async def test_returns_the_result_of_a_finished_task(
        self, state: str, lines: tuple[tuple[str, str], ...], message: str | None, errors: list[str]
    ) -> None:
        log = _logs(_START, *lines)
        client = _infrahub(_state("RUNNING"), _state(state), log, log, log, log)

        result = await wait_for_task(ctx=_ctx(make_app_context(client)), task_id=_TASK_ID)

        assert result == {
            "task_id": _TASK_ID,
            "finished": True,
            "state": state,
            "title": "Execute generator gen-ok",
            "workflow": "request-generator-definition-run",
            "branch": "mcp/session-1",
            "message": message,
            "errors": errors,
        }

    async def test_running_task_is_not_taken_for_a_finished_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(mcp_tasks, "REQUEST_WAIT_SECONDS", 0.0)

        result = await wait_for_task(ctx=_ctx(make_app_context(_infrahub(_state("RUNNING")))), task_id=_TASK_ID)

        assert (result["finished"], result["state"]) == (False, "RUNNING")
        assert result["message"] == "The task has not ended. Call wait_for_task again with the same task_id."
        assert "errors" not in result

    async def test_final_state_is_returned_when_infrahub_stops_before_the_log_is_read(self) -> None:
        client = _infrahub(_state("FAILED"), _OUTAGE, _OUTAGE, _OUTAGE, _OUTAGE)

        result = await wait_for_task(ctx=_ctx(make_app_context(client)), task_id=_TASK_ID)

        assert (result["finished"], result["state"]) == (True, "FAILED")
        assert (result["message"], result["errors"]) == (None, [])

    async def test_unknown_task_says_why_it_can_be_missing(self) -> None:
        client = _infrahub({"InfrahubTask": {"edges": []}})

        with pytest.raises(ToolError, match=rf"(?s)no task with the ID {_TASK_ID}.*may have been deleted"):
            await wait_for_task(ctx=_ctx(make_app_context(client)), task_id=_TASK_ID)

    @pytest.mark.parametrize("task_id", ["", "gen-ok"], ids=["empty", "name-of-a-generator"])
    async def test_value_that_is_not_an_id_is_rejected_without_asking_infrahub(self, task_id: str) -> None:
        client = _infrahub()

        with pytest.raises(ToolError, match=rf"(?s)'{task_id}' is not an Infrahub task ID.*a UUID"):
            await wait_for_task(ctx=_ctx(make_app_context(client)), task_id=task_id)

        client.execute_graphql.assert_not_awaited()
