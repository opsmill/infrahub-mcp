"""Tests for the checks of a proposed change, through the tool ``wait_for_proposed_change_checks``.

``FakeInfrahub`` replays what Infrahub shows over time and runs the real GraphQL queries on it,
with the same limits as Infrahub: it hides some tasks until a worker starts them, and some tasks
name neither their pipeline nor their proposed change. ``Clock`` replaces the time that the tool waits.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock
from uuid import NAMESPACE_OID, uuid4, uuid5

import pytest
from fastmcp.exceptions import ToolError
from graphql import build_schema, graphql_sync
from infrahub_sdk.checks import InfrahubCheck
from infrahub_sdk.exceptions import ServerNotReachableError

from infrahub_mcp.config import ServerConfig
from infrahub_mcp.mcp_tasks import REQUEST_WAIT_SECONDS
from infrahub_mcp.tools.long_running import wait_for_proposed_change_checks
from tests.unit.conftest import make_app_context

if TYPE_CHECKING:
    from collections.abc import Iterable

    from graphql import GraphQLResolveInfo

_PC = "18f477fc-44e1-f846-35c7-c518f74a67eb"
_OTHER_PC = "18f47802-0828-c534-35c2-c51647d10b1d"
_BRANCH = "add-widgets"
# Ten times the time that the test needs, and a tenth of what a search that restarts at each space needs.
_MAX_CPU_SECONDS = 2.0
_START = datetime(2026, 12, 25, 10, 21, 12, tzinfo=UTC)

_DATA_INTEGRITY = "proposed-changed-data-integrity"
_SCHEMA_INTEGRITY = "proposed-changed-schema-integrity"
_USER_TESTS = "proposed-changed-user-tests"
_RUN_GENERATORS = "proposed-changed-run-generator"
_GENERATOR_CHECK = "request-generator-definition-check"
_REFRESH_ARTIFACTS = "proposed-changed-refresh-artifacts"
_REPOSITORY_CHECKS = "proposed-changed-repository-checks"
_ARTIFACT_CHECK = "artifacts-generation-validation"
_INTERNAL_CHECKS = "git-repository-trigger-internal-checks"
_USER_CHECKS = "git-repository-trigger-user-checks"
_USER_CHECK_DEFINITION = "git-repository-user-checks-definition-trigger"
_SINGLE_ARTIFACT_CHECK = "git-repository-check-artifact-create"
_SINGLE_GENERATOR_CHECK = "run-generator-as-check"

# Seconds after which Infrahub creates the tasks of a run, in the order of the pipeline.
_CREATED_AFTER = {
    _RUN_GENERATORS: 0,
    _DATA_INTEGRITY: 0,
    _SCHEMA_INTEGRITY: 0,
    _USER_TESTS: 0,
    _GENERATOR_CHECK: 2,
    _REFRESH_ARTIFACTS: 2,
    _REPOSITORY_CHECKS: 2,
    _ARTIFACT_CHECK: 4,
    _INTERNAL_CHECKS: 4,
    _USER_CHECKS: 4.1,
    _USER_CHECK_DEFINITION: 6,
}
_INVISIBLE_WHILE_WAITING = {_RUN_GENERATORS, _REFRESH_ARTIFACTS, _REPOSITORY_CHECKS, _ARTIFACT_CHECK}
_WITHOUT_PIPELINE_ID = {_INTERNAL_CHECKS, _SINGLE_ARTIFACT_CHECK, _SINGLE_GENERATOR_CHECK}
_WAITING_STATES = {"SCHEDULED", "PENDING"}

_SCHEMA = build_schema("""
scalar GenericScalar
enum StateType { SCHEDULED PENDING RUNNING COMPLETED FAILED CRASHED CANCELLED PAUSED CANCELLING }
type Text { value: String updated_at: String }
type Json { value: GenericScalar }

type Query {
  CoreProposedChange(ids: [ID]): ProposedChanges!
  CoreValidator(proposed_change__ids: [ID], limit: Int): Validators!
  CoreDataCheck(
    validator__ids: [ID], conclusion__value: String, keep_branch__isnull: Boolean, limit: Int
  ): DataChecks!
  InfrahubTask(
    ids: [String], branch: String, related_node__ids: [String], workflow: [String], state: [StateType],
    limit: Int, offset: Int, log_limit: Int
  ): Tasks!
}

type ProposedChanges { edges: [ProposedChangeEdge!]! }
type ProposedChangeEdge { node: ProposedChange }
type ProposedChange { id: String! display_label: String state: Text source_branch: Text }

type Validators { edges: [ValidatorEdge!]! }
type ValidatorEdge { node: CoreValidator }
interface CoreValidator {
  id: String! display_label: String state: Text conclusion: Text
  checks(conclusion__value: String, limit: Int): Checks!
}
type CoreDataValidator implements CoreValidator {
  id: String! display_label: String state: Text conclusion: Text
  checks(conclusion__value: String, limit: Int): Checks!
}
type CoreRepositoryValidator implements CoreValidator {
  id: String! display_label: String state: Text conclusion: Text
  checks(conclusion__value: String, limit: Int): Checks!
}

type Checks { count: Int! edges: [CheckEdge!]! }
type CheckEdge { node: CoreCheck }
type DataChecks { count: Int! edges: [DataCheckEdge!]! }
type DataCheckEdge { node: CoreDataCheck }
interface CoreCheck { id: String display_label: String name: Text message: Text created_at: Text }
type CoreStandardCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text
}
type CoreGeneratorCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text instance: Text
}
type CoreArtifactCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text
}
type CoreDataCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text conflicts: Json keep_branch: Text
}
type CoreSchemaCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text conflicts: Json
}
type CoreFileCheck implements CoreCheck {
  id: String display_label: String name: Text message: Text created_at: Text files: Json
}

type Tasks { edges: [TaskEdge!]! }
type TaskEdge { node: Task }
type Task {
  id: String! title: String! workflow: String state: StateType branch: String created_at: String! start_time: String
  updated_at: String!
  parameters: GenericScalar logs: TaskLogs
}
type TaskLogs { edges: [TaskLogEdge!]! }
type TaskLogEdge { node: TaskLog }
type TaskLog { message: String! severity: String! }
""")


def _edges(nodes: Iterable[dict[str, Any]]) -> dict[str, Any]:
    return {"edges": [{"node": node} for node in nodes]}


def _page(nodes: list[dict[str, Any]], limit: int) -> dict[str, Any]:
    return {"count": len(nodes), **_edges(nodes[:limit])}


def _task_id(workflow: str, title: str, pipeline_id: str = "pipeline-1") -> str:
    return str(uuid5(NAMESPACE_OID, f"{pipeline_id}/{workflow}/{title}"))


@dataclass(frozen=True)
class Task:
    """One task of Infrahub's task manager."""

    workflow: str
    state: str = "COMPLETED"
    pipeline_id: str = "pipeline-1"
    created: float = 0
    title: str = "Task"
    errors: tuple[str, ...] = ()
    log: tuple[str, ...] = ()
    validator_id: str | None = None
    generator_instance: str | None = None
    repository: str = "repository-1"
    proposed_change: str = _PC
    branch: str = _BRANCH
    has_started: bool = True
    start_delay: float = 0
    duration: float = 0

    @property
    def started(self) -> float:
        return self.created + self.start_delay

    @property
    def id(self) -> str:
        return _task_id(self.workflow, self.title, self.pipeline_id)

    def is_returned(self, filters: dict[str, Any]) -> bool:
        """Apply the filters as Infrahub does: a task has its links only once a worker started it."""
        waits = self.state in _WAITING_STATES
        has_links = self.has_started and not waits
        proposed_change = self.proposed_change if has_links and self.workflow != _SINGLE_ARTIFACT_CHECK else None
        return (
            not (waits and self.workflow in _INVISIBLE_WHILE_WAITING)
            and ("ids" not in filters or self.id in filters["ids"])
            and ("workflow" not in filters or self.workflow in filters["workflow"])
            and ("state" not in filters or self.state in filters["state"])
            and ("related_node__ids" not in filters or proposed_change in filters["related_node__ids"])
            and ("branch" not in filters or (has_links and self.branch == filters["branch"]))
        )

    def node(self) -> dict[str, Any]:
        model: dict[str, Any] = {"validator_id": self.validator_id, "generator_instance": self.generator_instance}
        model["repository" if self.workflow == _INTERNAL_CHECKS else "repository_id"] = self.repository
        if self.workflow != _SINGLE_ARTIFACT_CHECK:
            model["proposed_change"] = self.proposed_change
        if self.workflow not in _WITHOUT_PIPELINE_ID:
            model["branch_diff"] = {"pipeline_id": self.pipeline_id}
        return {
            "id": self.id,
            "title": self.title,
            "workflow": self.workflow,
            "state": self.state,
            "branch": self.branch,
            "created_at": (_START + timedelta(seconds=self.created)).isoformat(),
            "start_time": (_START + timedelta(seconds=self.started)).isoformat()
            if self.has_started and self.state not in _WAITING_STATES
            else None,
            "updated_at": (_START + timedelta(seconds=self.started + self.duration)).isoformat(),
            "parameters": {"model": model},
            "logs": _edges(
                [
                    *({"message": message, "severity": "error"} for message in self.errors),
                    *({"message": message, "severity": "info"} for message in self.log),
                ]
            ),
        }


def _check(
    kind: str, label: str, message: str | None = None, *, ran_again: bool = False, **values: Any
) -> dict[str, Any]:
    """Return a failed check. When it ran again, its message is the one that Infrahub stored in the first run."""
    attributes = {"name": label, "conclusion": "failure", **values}
    first_run, second_run = "2026-12-25T10:21:44.247387+00:00", "2026-12-25T10:24:54.638000+00:00"
    return {
        "__typename": kind,
        "id": str(uuid4()),
        "display_label": label,
        "message": {"value": message, "updated_at": first_run},
        "created_at": {"updated_at": second_run if ran_again else first_run},
    } | {name: {"value": value} for name, value in attributes.items()}


@dataclass(frozen=True)
class Validator:
    """One validator of the proposed change."""

    label: str
    state: str = "completed"
    conclusion: str = "success"
    checks: tuple[dict[str, Any], ...] = ()
    kind: str = "CoreRepositoryValidator"

    def _checks(self, _info: GraphQLResolveInfo, conclusion__value: str, limit: int) -> dict[str, Any]:
        return _page([check for check in self.checks if check["conclusion"]["value"] == conclusion__value], limit)

    def node(self) -> dict[str, Any]:
        return {
            "__typename": self.kind,
            "id": self.label,
            "display_label": self.label,
            "state": {"value": self.state},
            "conclusion": {"value": self.conclusion},
            "checks": self._checks,
        }


@dataclass(frozen=True)
class Snapshot:
    """What Infrahub shows at one moment."""

    tasks: tuple[Task, ...] = ()
    validators: tuple[Validator, ...] = ()
    state: str = "open"


class Clock:
    """Stands in for ``time`` and ``asyncio`` in the module that waits: a timeout passes without any sleep."""

    def __init__(self) -> None:
        self.now = 0.0

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    def monotonic(self) -> float:
        return self.now

    def timeout(self, seconds: float) -> Clock:
        self.now += seconds
        return self

    async def __aenter__(self) -> None:
        raise TimeoutError

    async def __aexit__(self, *_: object) -> None:
        """Do nothing: the block is never entered."""


class FakeInfrahub:
    """Stands in for ``InfrahubClient``: the tool reads Infrahub only through ``execute_graphql``."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.query_count = 0
        self._timeline: list[tuple[float, Snapshot]] = []
        self._outages: list[tuple[float, float, str]] = []

    def shows(self, snapshot: Snapshot, at: float = 0) -> None:
        """Show ``snapshot`` from ``at`` seconds until the next one."""
        assert len({task.id for task in snapshot.tasks}) == len(snapshot.tasks), "two tasks have the same ID"
        self._timeline.append((at, snapshot))

    def is_unavailable(self, start: float = 0, end: float = float("inf"), query: str = "") -> None:
        """Fail the queries that contain ``query`` during this time."""
        self._outages.append((start, end, query))

    async def execute_graphql(
        self, query: str, variables: dict[str, Any] | None = None, branch_name: str | None = None
    ) -> dict[str, Any]:
        self.query_count += 1
        if any(start <= self.clock.now < end and text in query for start, end, text in self._outages):
            raise ServerNotReachableError(address="http://infrahub")
        snapshot = [shown for at, shown in self._timeline if at <= self.clock.now][-1]

        def proposed_changes(_info: GraphQLResolveInfo, ids: list[str]) -> dict[str, Any]:
            node = {
                "id": _PC,
                "display_label": "Add widgets",
                "state": {"value": snapshot.state},
                "source_branch": {"value": _BRANCH},
            }
            return _edges([node] if _PC in ids else [])

        def validators(_info: GraphQLResolveInfo, proposed_change__ids: list[str], limit: int) -> dict[str, Any]:
            found = snapshot.validators if _PC in proposed_change__ids else ()
            return _edges(validator.node() for validator in found[:limit])

        def data_checks(
            _info: GraphQLResolveInfo,
            validator__ids: list[str],
            conclusion__value: str,
            keep_branch__isnull: bool,
            limit: int,
        ) -> dict[str, Any]:
            checks = [
                check
                for validator in snapshot.validators
                for check in validator.checks
                if validator.label in validator__ids
                and check["__typename"] == "CoreDataCheck"
                and check["conclusion"]["value"] == conclusion__value
                and (check["keep_branch"]["value"] is None) == keep_branch__isnull
            ]
            return _page(checks, limit)

        def tasks(_info: GraphQLResolveInfo, limit: int = 10, offset: int = 0, **filters: Any) -> dict[str, Any]:
            last_started_first = sorted(snapshot.tasks, key=lambda task: task.started, reverse=True)
            found = [task.node() for task in last_started_first if task.is_returned(filters)]
            return _edges(found[offset : offset + limit])

        root = {
            "CoreProposedChange": proposed_changes,
            "CoreValidator": validators,
            "CoreDataCheck": data_checks,
            "InfrahubTask": tasks,
        }
        result = graphql_sync(_SCHEMA, query, root_value=root, variable_values=variables)
        assert result.errors is None
        assert result.data is not None
        return result.data


@pytest.fixture
def infrahub(monkeypatch: pytest.MonkeyPatch) -> FakeInfrahub:
    clock = Clock()
    monkeypatch.setattr("infrahub_mcp.mcp_tasks.time", clock)
    monkeypatch.setattr("infrahub_mcp.mcp_tasks.asyncio", clock)
    return FakeInfrahub(clock)


def _ctx(infrahub: FakeInfrahub) -> MagicMock:
    ctx = MagicMock()
    ctx.request_context.lifespan_context = make_app_context(client=infrahub, config=ServerConfig(auth_mode="none"))
    ctx.report_progress = AsyncMock()
    ctx.error = AsyncMock()
    return ctx


async def _wait(infrahub: FakeInfrahub, previous_run_id: str | None = None) -> dict[str, Any]:
    return await wait_for_proposed_change_checks(
        ctx=_ctx(infrahub), proposed_change_id=_PC, previous_run_id=previous_run_id
    )


def _run(
    states: dict[str, str | None] | None = None,
    *,
    pipeline_id: str = "pipeline-1",
    created: float = 0,
    artifact_checks: int = 1,
) -> tuple[Task, ...]:
    """Return the tasks of a run that has ended, except for ``states``: ``None`` leaves a task out.

    The task that Infrahub created last comes last, and the tool uses its ID as the ID of the run.
    ``artifact_checks`` is the number of artifact checks that Infrahub announces in its log.
    """
    states = states or {}
    log = ("Beginning subflow run", *(f"Trigger processing of widget-{number}" for number in range(artifact_checks)))
    return tuple(
        Task(
            workflow=workflow,
            state=state,
            pipeline_id=pipeline_id,
            created=created + created_after,
            title=f"Title of {workflow}",
            log=log if workflow == _REFRESH_ARTIFACTS else (),
        )
        for workflow, created_after in _CREATED_AFTER.items()
        if (state := states.get(workflow, "COMPLETED")) is not None
    )


_PASSED_VALIDATORS = (Validator("Data Integrity"), Validator("Schema Integrity"), Validator("Generator Validator: gen"))


def _assert_not_finished(result: dict[str, Any]) -> None:
    assert result["finished"] is False
    assert result["result"] is None
    assert result["run_id"] is None
    text = result["message"].replace("This is not a success", "").lower()
    assert "passed" not in text
    assert "success" not in text


# Two runs of the checks on Infrahub 1.12.7, read about once a second: one character per snapshot.
# Tasks: Scheduled, Pending, Running, Completed. Validators: queued, in progress, in progress with
# a failure (f), completed with a success (+) or a failure (-).
_TASK_STATES = {"S": "SCHEDULED", "P": "PENDING", "R": "RUNNING", "C": "COMPLETED"}
_VALIDATOR_STATES = {
    "q": ("queued", "unknown"),
    "i": ("in_progress", "unknown"),
    "f": ("in_progress", "failure"),
    "+": ("completed", "success"),
    "-": ("completed", "failure"),
}
_NORMAL_RUN_SECONDS = (
    *(1.2, 8.6, 9.4, 10.3, 11.1, 12.9, 13.8, 14.6, 15.4, 16.3, 17.2),
    *(18.8, 19.8, 20.6, 21.5, 22.5, 23.4, 24.5, 25.3, 28.7, 29.6, 30.5),
)
_NORMAL_RUN = {
    _RUN_GENERATORS: "....RCCCCCCCCCCCCCCCCC",
    _DATA_INTEGRITY: "..SPRCCCCCCCCCCCCCCCCC",
    _SCHEMA_INTEGRITY: "..SPRRRRCCCCCCCCCCCCCC",
    _USER_TESTS: "..SPRRCCCCCCCCCCCCCCCC",
    _GENERATOR_CHECK: ".....SPRRRRRRRRRRRRRRC",
    _REFRESH_ARTIFACTS: ".......RCCCCCCCCCCCCCC",
    _REPOSITORY_CHECKS: ".......CCCCCCCCCCCCCCC",
    _INTERNAL_CHECKS: ".......SPRRRRRRRRRCCCC",
    _USER_CHECKS: ".......SPRCCCCCCCCCCCC",
    _ARTIFACT_CHECK: ".........RRRRRRRRRCCCC",
    "Data Integrity": ".i++++++++++++++++++++",
    "Schema Integrity": "........++++++++++++++",
    "Generator Validator": ".........qqqiiiiiiii++",
    "Artifact Validator": "...........qiiiiii----",
    "Repository Validator": "...........qiiiiii++++",
}
_DATA_CONFLICT_RUN_SECONDS = (
    *(0.5, 4.0, 4.8, 5.6, 6.4, 7.3, 8.2, 9.0, 9.8),
    *(10.7, 11.7, 12.9, 13.7, 14.5, 15.4, 16.2, 17.0),
)
_DATA_CONFLICT_RUN = {
    _RUN_GENERATORS: "....RRCCCCCCCCCCC",
    _DATA_INTEGRITY: "..SPRRCCCCCCCCCCC",
    _SCHEMA_INTEGRITY: "..SPRRRCCCCCCCCCC",
    _USER_TESTS: "..SPRCCCCCCCCCCCC",
    _GENERATOR_CHECK: ".....SPRRRRRRCCCC",
    _REFRESH_ARTIFACTS: ".......CCCCCCCCCC",
    _REPOSITORY_CHECKS: ".........RCCCCCCC",
    _INTERNAL_CHECKS: "..........PRRRRRC",
    _USER_CHECKS: "..........SPCCCCC",
    _ARTIFACT_CHECK: "..........RRRRRRC",
    "Data Integrity": ".----------------",
    "Schema Integrity": ".......++++++++++",
    "Generator Validator": ".......qiiiii++++",
    "Artifact Validator": "...........qifff-",
    "Repository Validator": "............iiii+",
}


def _recorded_snapshots(seconds: tuple[float, ...], rows: dict[str, str]) -> list[tuple[float, Snapshot]]:
    snapshots = []
    for column, second in enumerate(seconds):
        symbols = {name: row[column] for name, row in rows.items() if row[column] != "."}
        states = dict.fromkeys(_CREATED_AFTER) | {
            name: _TASK_STATES[symbol] for name, symbol in symbols.items() if name in _CREATED_AFTER
        }
        validators = tuple(
            Validator(name, *_VALIDATOR_STATES[symbol])
            for name, symbol in symbols.items()
            if name not in _CREATED_AFTER
        )
        snapshots.append((second, Snapshot(_run(states), validators)))
    return snapshots


_RECORDED_RUNS = {
    "normal run": _recorded_snapshots(_NORMAL_RUN_SECONDS, _NORMAL_RUN),
    "run with a data conflict": _recorded_snapshots(_DATA_CONFLICT_RUN_SECONDS, _DATA_CONFLICT_RUN),
}


@pytest.mark.parametrize(
    "snapshot",
    [
        pytest.param(snapshot, id=f"{name}, {second} s")
        for name, snapshots in _RECORDED_RUNS.items()
        for second, snapshot in snapshots[:-1]
    ],
)
async def test_no_intermediate_state_of_a_real_run_is_finished(infrahub: FakeInfrahub, snapshot: Snapshot) -> None:
    infrahub.shows(snapshot)

    _assert_not_finished(await _wait(infrahub))


@pytest.mark.parametrize("first_read", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("name", _RECORDED_RUNS)
async def test_a_real_run_is_finished_only_after_its_last_check(
    infrahub: FakeInfrahub, name: str, first_read: float
) -> None:
    infrahub.shows(Snapshot())
    for second, snapshot in _RECORDED_RUNS[name]:
        infrahub.shows(snapshot, at=second)
    infrahub.clock.now = first_read

    result = await _wait(infrahub)

    assert result["finished"] is True
    assert result["result"] == "failed"
    assert infrahub.clock.now >= _RECORDED_RUNS[name][-1][0]


_STARTED_BY_REPOSITORY_CHECKS = [_INTERNAL_CHECKS, _USER_CHECKS, _USER_CHECK_DEFINITION]
_NOT_STARTED_AFTER_GENERATORS = dict.fromkeys(
    [_REFRESH_ARTIFACTS, _REPOSITORY_CHECKS, _ARTIFACT_CHECK, *_STARTED_BY_REPOSITORY_CHECKS]
)


@pytest.mark.parametrize("state", ["SCHEDULED", "PENDING", "RUNNING", "CANCELLING"])
@pytest.mark.parametrize("workflow", _CREATED_AFTER)
async def test_checks_are_not_finished_while_one_of_their_tasks_has_not_ended(
    infrahub: FakeInfrahub, workflow: str, state: str
) -> None:
    """Every validator is completed with a success, as after a previous run."""
    not_started = _STARTED_BY_REPOSITORY_CHECKS if workflow == _REPOSITORY_CHECKS else []
    infrahub.shows(Snapshot(_run({workflow: state} | dict.fromkeys(not_started)), _PASSED_VALIDATORS))

    _assert_not_finished(await _wait(infrahub))


@pytest.mark.parametrize(
    "tasks",
    [
        pytest.param((), id="no task at all"),
        pytest.param((Task(_DATA_INTEGRITY),), id="only the data integrity check"),
        pytest.param(_run({_USER_TESTS: None}), id="every task but the user tests, which Infrahub starts last"),
        pytest.param(_run(_NOT_STARTED_AFTER_GENERATORS), id="no task that follows the generators"),
        pytest.param(_run(artifact_checks=2), id="one of the two announced artifact checks"),
    ],
)
async def test_checks_are_not_finished_while_a_task_is_missing(infrahub: FakeInfrahub, tasks: tuple[Task, ...]) -> None:
    """Every validator is completed with a success, as after a previous run."""
    infrahub.shows(Snapshot(tasks, _PASSED_VALIDATORS))

    _assert_not_finished(await _wait(infrahub))


async def test_checks_are_finished_when_a_second_read_confirms_it(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result == {
        "proposed_change_id": _PC,
        "title": "Add widgets",
        "state": "open",
        "source_branch": _BRANCH,
        "run_id": _task_id(_USER_CHECK_DEFINITION, f"Title of {_USER_CHECK_DEFINITION}"),
        "started_at": "2026-12-25T10:21:12+00:00",
        "finished": True,
        "result": "passed",
        "validators": [
            {"name": "Data Integrity", "state": "completed", "conclusion": "success"},
            {"name": "Schema Integrity", "state": "completed", "conclusion": "success"},
            {"name": "Generator Validator: gen", "state": "completed", "conclusion": "success"},
        ],
        "failures": [],
        "failure_count": 0,
        "failed_tasks": [],
        "failed_task_count": 0,
    }
    assert infrahub.clock.now == 5


async def test_a_task_that_appears_between_the_two_reads_restarts_the_confirmation(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot((*_run(), Task(_USER_CHECKS, title="Second repository")), _PASSED_VALIDATORS), at=5)

    result = await _wait(infrahub)

    assert result["finished"] is True
    assert infrahub.clock.now == 10


async def test_two_reads_close_to_each_other_do_not_confirm_the_end(
    infrahub: FakeInfrahub, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both can come before Infrahub stores the log line that announces an artifact check."""
    monkeypatch.setattr("infrahub_mcp.mcp_tasks.REQUEST_WAIT_SECONDS", 7)
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "RUNNING"}), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS), at=5)

    _assert_not_finished(await _wait(infrahub))
    assert infrahub.clock.now == 7


async def test_an_artifact_check_announced_after_the_first_read_is_waited_for(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_ARTIFACT_CHECK: None}, artifact_checks=0), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run({_ARTIFACT_CHECK: None}), _PASSED_VALIDATORS), at=2)
    infrahub.shows(Snapshot(_run({_ARTIFACT_CHECK: "RUNNING"}), _PASSED_VALIDATORS), at=12)
    failed = Validator("Artifact Validator", conclusion="failure")
    infrahub.shows(Snapshot(_run(), (*_PASSED_VALIDATORS, failed)), at=20)

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert infrahub.clock.now == 25


_GIT_CONFLICT = _check("CoreFileCheck", "Merge Conflict", files=["generators/widget.py", ".infrahub.yml"])


async def test_a_git_conflict_is_reported_after_the_repository_checks(infrahub: FakeInfrahub) -> None:
    """Infrahub then starts only the internal checks of each repository, and no other check."""
    first = Task(_INTERNAL_CHECKS, title="First repository")
    second = Task(_INTERNAL_CHECKS, title="Second repository", repository="repository-2", created=1)
    failed = Validator("Repository Validator: first", conclusion="failure", checks=(_GIT_CONFLICT,))
    infrahub.shows(Snapshot())
    infrahub.shows(Snapshot((replace(first, state="SCHEDULED"),)), at=5)
    infrahub.shows(Snapshot((first,), (failed,)), at=10)
    infrahub.shows(Snapshot((first, replace(second, state="RUNNING")), (failed,)), at=15)
    infrahub.shows(Snapshot((first, second), (failed, Validator("Repository Validator: second"))), at=20)

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["run_id"] == second.id
    assert result["failures"] == [
        {
            "validator": "Repository Validator: first",
            "check": "Merge Conflict",
            "message": "Conflict in generators/widget.py, .infrahub.yml",
        }
    ]
    assert infrahub.clock.now == 25


# In a complete run, Infrahub starts both kinds of checks for each repository.
_CHECKS_OF_ONE_REPOSITORY = ((_INTERNAL_CHECKS, 0), (_USER_CHECKS, 0.05))
_SECOND_REPOSITORY = tuple(
    Task(workflow, created=5 + delay, title="Second repository", repository="repository-2")
    for workflow, delay in _CHECKS_OF_ONE_REPOSITORY
)


async def test_the_repository_checks_of_a_complete_run_are_not_taken_for_a_git_conflict(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_SCHEMA_INTEGRITY: "CRASHED"}) + _SECOND_REPOSITORY, _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert [task["title"] for task in result["failed_tasks"]] == [f"Title of {_SCHEMA_INTEGRITY}"]


@pytest.mark.parametrize(
    ("tasks", "message"),
    [
        pytest.param(
            _run({_GENERATOR_CHECK: "RUNNING"}),
            f"Checks are still running: Title of {_GENERATOR_CHECK} "
            f"({_task_id(_GENERATOR_CHECK, f'Title of {_GENERATOR_CHECK}')}).",
            id="a check is running",
        ),
        pytest.param(
            tuple(Task(_USER_CHECKS, "RUNNING", created=number, title=f"Repository {number}") for number in range(5)),
            "Checks are still running: "
            f"Repository 0 ({_task_id(_USER_CHECKS, 'Repository 0')}), "
            f"Repository 1 ({_task_id(_USER_CHECKS, 'Repository 1')}), "
            f"Repository 2 ({_task_id(_USER_CHECKS, 'Repository 2')}).",
            id="many checks are running",
        ),
        pytest.param(
            (Task(_USER_TESTS, "SCHEDULED", title="victorious-squirrel"), Task(_USER_CHECKS, "RUNNING", title="gen")),
            f"Checks are still running: gen ({_task_id(_USER_CHECKS, 'gen')}).",
            id="a check is running and another one waits",
        ),
        pytest.param(
            (Task(_USER_TESTS, "SCHEDULED", title="victorious-squirrel"),),
            "The checks are waiting for an Infrahub worker.",
            id="a check waits",
        ),
        pytest.param((), "Infrahub shows no task of these checks", id="the checks have not started"),
        pytest.param(
            _run({_USER_TESTS: None}), "Infrahub shows no running check", id="the checks stopped before the end"
        ),
    ],
)
async def test_the_message_at_the_time_limit_says_what_the_checks_do(
    infrahub: FakeInfrahub, tasks: tuple[Task, ...], message: str
) -> None:
    infrahub.shows(Snapshot(tasks, _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert result["message"].startswith(message)
    assert "Call wait_for_proposed_change_checks again" in result["message"]
    assert infrahub.clock.now == REQUEST_WAIT_SECONDS


async def test_checks_without_any_task_are_started_again_only_with_the_agreement_of_the_user(
    infrahub: FakeInfrahub,
) -> None:
    infrahub.shows(Snapshot())

    assert (await _wait(infrahub))["message"].endswith("start all the checks again only if the user agrees.")


@pytest.fixture
def long_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the tool wait for hours, as it does in an MCP task."""
    monkeypatch.setattr("infrahub_mcp.mcp_tasks.REQUEST_WAIT_SECONDS", 7200)


@pytest.mark.usefixtures("long_wait")
async def test_the_wait_ends_when_no_check_has_run_for_ten_minutes(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_USER_TESTS: None}), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert "Infrahub shows no running check" in result["message"]
    assert infrahub.clock.now == 615


@pytest.mark.usefixtures("long_wait")
async def test_the_ten_minutes_start_when_the_last_check_ends(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "RUNNING", _USER_TESTS: None}), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run({_USER_TESTS: None}), _PASSED_VALIDATORS), at=1000)

    _assert_not_finished(await _wait(infrahub))
    assert infrahub.clock.now == 1620


@pytest.mark.usefixtures("long_wait")
async def test_tasks_that_wait_invisibly_for_a_busy_worker_do_not_end_the_wait(infrahub: FakeInfrahub) -> None:
    waiting = {_REFRESH_ARTIFACTS: "SCHEDULED", _REPOSITORY_CHECKS: "SCHEDULED"}
    infrahub.shows(Snapshot(_run(_NOT_STARTED_AFTER_GENERATORS | waiting), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS), at=600)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 605


@pytest.mark.usefixtures("long_wait")
async def test_checks_that_start_late_and_run_for_a_long_time_are_waited_for(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot())
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "RUNNING"}), _PASSED_VALIDATORS), at=1700)
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS), at=3000)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 3005


@pytest.mark.usefixtures("long_wait")
async def test_the_wait_ends_when_the_checks_have_not_started_for_thirty_minutes(infrahub: FakeInfrahub) -> None:
    """A run has no visible task while it waits for a worker and while Infrahub computes the diff of the branch."""
    infrahub.shows(Snapshot())

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert infrahub.clock.now == 1815


@pytest.mark.usefixtures("long_wait")
async def test_the_wait_ends_when_a_task_has_waited_for_a_worker_for_thirty_minutes(infrahub: FakeInfrahub) -> None:
    """A worker that stops before it starts a task leaves the task pending for good."""
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "PENDING"}), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert result["message"].startswith("The checks are waiting for an Infrahub worker.")
    assert result["message"].endswith("start all the checks again only if the user agrees.")
    assert infrahub.clock.now == 1815


@pytest.mark.usefixtures("long_wait")
async def test_a_long_wait_reads_infrahub_less_often(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "RUNNING"}), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS), at=3600)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.query_count < 300


@pytest.mark.parametrize("state", ["closed", "merged", "canceled"])
async def test_a_proposed_change_that_is_not_open_ends_the_wait(infrahub: FakeInfrahub, state: str) -> None:
    running = Snapshot(_run({_GENERATOR_CHECK: "RUNNING"}), _PASSED_VALIDATORS)
    infrahub.shows(running)
    infrahub.shows(replace(running, state=state), at=10)

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert result["state"] == state
    assert f"The proposed change is {state}" in result["message"]
    assert infrahub.clock.now == 10


async def test_a_merged_proposed_change_still_has_the_result_of_its_checks(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS, state="merged"))

    result = await _wait(infrahub)

    assert result["state"] == "merged"
    assert result["result"] == "passed"


async def test_a_waiting_check_of_another_proposed_change_does_not_delay_the_result(infrahub: FakeInfrahub) -> None:
    other = Task(_USER_TESTS, "SCHEDULED", pipeline_id="other-pipeline", created=60, proposed_change=_OTHER_PC)
    infrahub.shows(Snapshot((*_run(), other), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["run_id"] == _run()[-1].id
    assert result["result"] == "passed"


async def test_a_waiting_check_of_another_proposed_change_is_not_reported_as_running(infrahub: FakeInfrahub) -> None:
    other = Task(_USER_TESTS, "SCHEDULED", pipeline_id="other-pipeline", proposed_change=_OTHER_PC)
    infrahub.shows(Snapshot((other,)))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert "Infrahub shows no task of these checks" in result["message"]


async def test_a_full_list_of_waiting_tasks_delays_the_result(infrahub: FakeInfrahub) -> None:
    """Infrahub returns the 200 most recent waiting tasks, so a waiting check of this proposed change can be missing."""
    others = tuple(
        Task(_USER_TESTS, "SCHEDULED", f"other-pipeline-{number}", created=60, proposed_change=_OTHER_PC)
        for number in range(200)
    )
    hidden_check = _run({_USER_CHECK_DEFINITION: "SCHEDULED"})
    infrahub.shows(Snapshot(hidden_check + others, _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run() + others[1:], _PASSED_VALIDATORS), at=12)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 20


def _cancelled(number: int, created: float) -> Task:
    """Return a task of another proposed change that never started."""
    return Task(
        _USER_TESTS, "CANCELLED", f"other-{number}", created=created, proposed_change=_OTHER_PC, has_started=False
    )


async def test_200_later_tasks_that_never_started_do_not_hide_the_result(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot((*_run(), *(_cancelled(number, created=60) for number in range(200))), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 5


async def test_200_later_tasks_that_never_started_do_not_hide_a_cancelled_check(infrahub: FakeInfrahub) -> None:
    cancelled = Task(_USER_CHECK_DEFINITION, "CANCELLED", created=7, title="logical-gecko", has_started=False)
    others = (_cancelled(number, created=60) for number in range(200))
    infrahub.shows(Snapshot((*_run(), cancelled, *others), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert [task["task_id"] for task in result["failed_tasks"]] == [cancelled.id]


@pytest.mark.parametrize("state", ["open", "merged"])
async def test_too_many_later_tasks_that_never_started_hide_the_result(infrahub: FakeInfrahub, state: str) -> None:
    others = (_cancelled(number, created=60) for number in range(1_000))
    infrahub.shows(Snapshot((*_run(), *others), _PASSED_VALIDATORS, state))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert "Infrahub has too many recent tasks" in result["message"]


async def test_old_tasks_that_never_started_do_not_delay_the_result(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot((*_run(), *(_cancelled(number, created=-60) for number in range(200))), _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 5


_VISIBLE_BEFORE_THEY_START = [workflow for workflow in _CREATED_AFTER if workflow not in _INVISIBLE_WHILE_WAITING]


@pytest.mark.parametrize("state", ["CANCELLED", "CRASHED"])
@pytest.mark.parametrize("workflow", _VISIBLE_BEFORE_THEY_START)
async def test_a_task_that_ended_before_it_started_is_an_error(
    infrahub: FakeInfrahub, workflow: str, state: str
) -> None:
    """Infrahub never links such a task to the proposed change."""
    tasks = tuple(
        replace(task, state=state, has_started=False) if task.workflow == workflow else task for task in _run()
    )
    infrahub.shows(Snapshot(tasks, _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert [task["title"] for task in result["failed_tasks"]] == [f"Title of {workflow}"]


def _crash_after(seconds: float, tasks: tuple[Task, ...]) -> tuple[Task, ...]:
    """Return the tasks with repository checks that crashed ``seconds`` after they were created."""
    return tuple(
        replace(task, state="CRASHED", duration=seconds) if task.workflow == _REPOSITORY_CHECKS else task
        for task in tasks
    )


_CRASHED_IN_REPOSITORY_CHECKS = _crash_after(3, _run({_USER_CHECKS: None, _USER_CHECK_DEFINITION: None}))


async def test_repository_checks_that_failed_after_the_internal_checks_are_an_error(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_CRASHED_IN_REPOSITORY_CHECKS, _PASSED_VALIDATORS))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert [task["title"] for task in result["failed_tasks"]] == [f"Title of {_REPOSITORY_CHECKS}"]


class TestRunOfMoreThan200Tasks:
    """Infrahub returns at most 200 tasks, the most recent ones, in one answer."""

    _repositories = tuple(
        Task(workflow, created=5 + number / 10 + delay, title=f"Repository {number}", repository=f"repository-{number}")
        for number in range(100)
        for workflow, delay in _CHECKS_OF_ONE_REPOSITORY
    )

    async def test_its_first_tasks_count_when_a_task_of_an_earlier_run_starts_after_them(
        self, infrahub: FakeInfrahub
    ) -> None:
        """Infrahub sorts the tasks by start time, so that task is the last of the first 200."""
        late = Task(_USER_CHECK_DEFINITION, pipeline_id="pipeline-0", created=-600, start_delay=600.5)
        run = tuple(
            replace(task, start_delay=1) if task.workflow == _RUN_GENERATORS else task
            for task in _run({_SCHEMA_INTEGRITY: "CRASHED"})
        )
        started_later = sum(task.started > late.started for task in run)
        definitions = tuple(
            Task(_USER_CHECK_DEFINITION, created=20, title=f"Definition {number}")
            for number in range(199 - started_later)
        )
        infrahub.shows(Snapshot((late, *run, *definitions), _PASSED_VALIDATORS))

        assert (await _wait(infrahub))["result"] == "error"

    async def test_it_is_reported_with_the_start_of_the_run(self, infrahub: FakeInfrahub) -> None:
        infrahub.shows(Snapshot(_run() + self._repositories, _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["started_at"] == _START.isoformat()
        assert result["result"] == "passed"

    @pytest.mark.parametrize(
        ("states", "expected"),
        [
            pytest.param({_SCHEMA_INTEGRITY: "CRASHED"}, "error", id="a failed task"),
            pytest.param({_ARTIFACT_CHECK: "RUNNING"}, None, id="a running task"),
            pytest.param({_REFRESH_ARTIFACTS: "RUNNING", _ARTIFACT_CHECK: None}, None, id="a missing task"),
        ],
    )
    async def test_its_first_tasks_count(
        self, infrahub: FakeInfrahub, states: dict[str, str | None], expected: str | None
    ) -> None:
        infrahub.shows(Snapshot(_run(states) + self._repositories, _PASSED_VALIDATORS))

        assert (await _wait(infrahub))["result"] == expected

    async def test_its_end_is_not_taken_for_a_git_conflict(self, infrahub: FakeInfrahub) -> None:
        """The repository checks failed after they started the internal checks of the last repository."""
        first_tasks = _crash_after(20, _run(dict.fromkeys(_STARTED_BY_REPOSITORY_CHECKS)))
        definitions = tuple(
            Task(_USER_CHECK_DEFINITION, created=20, title=f"Definition {number}") for number in range(100)
        )
        infrahub.shows(Snapshot(first_tasks + self._repositories[:-1] + definitions, _PASSED_VALIDATORS))

        assert (await _wait(infrahub))["result"] == "error"

    async def test_an_outage_between_two_pages_only_delays_the_result(self, infrahub: FakeInfrahub) -> None:
        infrahub.shows(Snapshot(_run() + self._repositories, _PASSED_VALIDATORS))
        infrahub.is_unavailable(4, 12, query="query OlderTasks")

        result = await _wait(infrahub)

        assert result["result"] == "passed"
        assert infrahub.clock.now == 15


class TestChecksStartedAgain:
    """The validators keep the result of the first run until the second run updates them."""

    _first_run = _run()
    _first_run_id = _first_run[-1].id
    _second_run_started_at = "2026-12-25T10:31:12+00:00"

    def _second_run(self, states: dict[str, str | None] | None = None) -> tuple[Task, ...]:
        return _run(states, pipeline_id="pipeline-2", created=600)

    async def test_the_new_run_is_waited_for_when_the_previous_run_is_given(self, infrahub: FakeInfrahub) -> None:
        waiting = dict.fromkeys(_CREATED_AFTER) | {_USER_TESTS: "SCHEDULED"}
        infrahub.shows(Snapshot(self._first_run, _PASSED_VALIDATORS))
        infrahub.shows(Snapshot(self._first_run + self._second_run(waiting), _PASSED_VALIDATORS), at=12)
        infrahub.shows(Snapshot(self._first_run + self._second_run(), _PASSED_VALIDATORS), at=22)

        result = await _wait(infrahub, previous_run_id=self._first_run_id)

        assert result["run_id"] == self._second_run()[-1].id
        assert result["started_at"] == self._second_run_started_at
        assert result["result"] == "passed"
        assert infrahub.clock.now == 30

    async def test_the_previous_run_is_not_returned_while_the_new_run_has_not_started(
        self, infrahub: FakeInfrahub
    ) -> None:
        infrahub.shows(Snapshot(self._first_run, _PASSED_VALIDATORS))

        result = await _wait(infrahub, previous_run_id=self._first_run_id)

        _assert_not_finished(result)
        assert result["started_at"] is None
        assert "Infrahub shows no task of these checks" in result["message"]

    async def test_the_previous_run_is_recognized_when_its_last_tasks_have_the_same_creation_time(
        self, infrahub: FakeInfrahub
    ) -> None:
        """Infrahub can return tasks with the same creation time in any order."""
        repositories = tuple(
            Task(_INTERNAL_CHECKS, title=f"Repository {number}", repository=f"repository-{number}")
            for number in range(2)
        )
        infrahub.shows(Snapshot(repositories, _PASSED_VALIDATORS))
        infrahub.shows(Snapshot(repositories[::-1], _PASSED_VALIDATORS), at=10)

        first_result = await _wait(infrahub)
        infrahub.clock.now = 10
        second_result = await _wait(infrahub, previous_run_id=first_result["run_id"])

        assert first_result["finished"] is True
        _assert_not_finished(second_result)

    async def test_without_the_previous_run_the_last_run_is_returned(self, infrahub: FakeInfrahub) -> None:
        infrahub.shows(Snapshot(self._first_run, _PASSED_VALIDATORS))

        assert (await _wait(infrahub))["run_id"] == self._first_run_id

    async def test_an_unknown_previous_run_is_an_error(self, infrahub: FakeInfrahub) -> None:
        infrahub.shows(Snapshot(self._first_run, _PASSED_VALIDATORS))

        with pytest.raises(ToolError, match="The proposed change has no run of the checks with the ID 'pipeline-1'"):
            await _wait(infrahub, previous_run_id="pipeline-1")

    async def test_a_run_of_another_proposed_change_is_an_error(self, infrahub: FakeInfrahub) -> None:
        other = Task(_USER_TESTS, pipeline_id="other-pipeline", proposed_change=_OTHER_PC)
        infrahub.shows(Snapshot((*self._first_run, other), _PASSED_VALIDATORS))

        with pytest.raises(ToolError, match=f"The proposed change has no run of the checks with the ID '{other.id}'"):
            await _wait(infrahub, previous_run_id=other.id)

    async def test_a_previous_run_is_found_when_its_last_task_never_started(self, infrahub: FakeInfrahub) -> None:
        """Infrahub returns that task only after the 1,000 more recent ones."""
        last = Task(_USER_CHECK_DEFINITION, "CANCELLED", created=7, title="logical-gecko", has_started=False)
        others = (_cancelled(number, created=60) for number in range(1_000))
        infrahub.shows(Snapshot((*self._first_run, last, *others, *self._second_run()), _PASSED_VALIDATORS))

        result = await _wait(infrahub, previous_run_id=last.id)

        assert result["started_at"] == self._second_run_started_at
        assert result["result"] == "passed"

    async def test_a_previous_run_too_old_for_infrahub_to_return_is_not_an_error(self, infrahub: FakeInfrahub) -> None:
        """Infrahub returns at most 200 tasks, the most recent ones."""
        runs = [_run(pipeline_id=f"pipeline-{number}", created=600 * number) for number in range(20)]
        infrahub.shows(Snapshot(sum(runs, ()), _PASSED_VALIDATORS))

        result = await _wait(infrahub, previous_run_id=runs[0][-1].id)

        assert result["run_id"] == runs[-1][-1].id
        assert result["result"] == "passed"

    @pytest.mark.parametrize("previous_run_id", [_first_run_id, None], ids=["previous run given", "no previous run"])
    async def test_a_second_run_that_stops_on_a_git_conflict_is_reported(
        self, infrahub: FakeInfrahub, previous_run_id: str | None
    ) -> None:
        """No task of such a run names its pipeline."""
        internal_checks = Task(_INTERNAL_CHECKS, pipeline_id="pipeline-2", created=600)
        failed = Validator("Repository Validator: first", conclusion="failure", checks=(_GIT_CONFLICT,))
        infrahub.shows(Snapshot((*self._first_run, internal_checks), (*_PASSED_VALIDATORS, failed)))

        result = await _wait(infrahub, previous_run_id=previous_run_id)

        assert result["result"] == "failed"
        assert result["run_id"] == internal_checks.id
        assert result["started_at"] == self._second_run_started_at
        assert [failure["check"] for failure in result["failures"]] == ["Merge Conflict"]

    @pytest.mark.parametrize(
        "first_run",
        [
            pytest.param(_run({_INTERNAL_CHECKS: "CRASHED"}), id="complete run"),
            pytest.param(
                (Task(_RUN_GENERATORS), Task(_GENERATOR_CHECK, "CRASHED", created=2)), id="run of only the generators"
            ),
            pytest.param(
                (
                    Task(_REPOSITORY_CHECKS),
                    Task(_INTERNAL_CHECKS, "CRASHED", created=2),
                    Task(_USER_CHECKS, created=2),
                ),
                id="run of only the repository checks",
            ),
            pytest.param((Task(_INTERNAL_CHECKS, "CRASHED"),), id="run that stopped on a Git conflict"),
            pytest.param(_CRASHED_IN_REPOSITORY_CHECKS, id="complete run whose repository checks crashed"),
            pytest.param(
                _crash_after(3, (Task(_REPOSITORY_CHECKS), Task(_INTERNAL_CHECKS, created=2))),
                id="run of only the repository checks, which crashed",
            ),
        ],
    )
    async def test_the_run_before_one_that_stops_on_a_git_conflict_does_not_count(
        self, infrahub: FakeInfrahub, first_run: tuple[Task, ...]
    ) -> None:
        internal_checks = Task(_INTERNAL_CHECKS, pipeline_id="pipeline-2", created=600)
        failed = Validator("Repository Validator: first", conclusion="failure", checks=(_GIT_CONFLICT,))
        infrahub.shows(Snapshot((*first_run, internal_checks), (*_PASSED_VALIDATORS, failed)))

        result = await _wait(infrahub)

        assert result["started_at"] == self._second_run_started_at
        assert result["result"] == "failed"
        assert result["failed_tasks"] == []

    async def test_a_run_that_stops_on_a_git_conflict_has_one_task_per_repository(self, infrahub: FakeInfrahub) -> None:
        first = Task(_INTERNAL_CHECKS, "CRASHED", "pipeline-2", created=600, title="First repository")
        second = replace(_SECOND_REPOSITORY[0], pipeline_id="pipeline-2", created=601)
        infrahub.shows(Snapshot((*self._first_run, *_SECOND_REPOSITORY, first, second), _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["started_at"] == self._second_run_started_at
        assert result["result"] == "error"
        assert [task["task_id"] for task in result["failed_tasks"]] == [first.id]

    async def test_the_run_after_one_that_stopped_on_a_git_conflict_is_waited_for(self, infrahub: FakeInfrahub) -> None:
        internal_checks = Task(_INTERNAL_CHECKS)
        infrahub.shows(Snapshot((internal_checks,), _PASSED_VALIDATORS))
        infrahub.shows(Snapshot((internal_checks, *self._second_run()), _PASSED_VALIDATORS), at=12)

        result = await _wait(infrahub, previous_run_id=internal_checks.id)

        assert result["run_id"] == self._second_run()[-1].id
        assert result["result"] == "passed"
        assert infrahub.clock.now == 20

    async def test_the_tasks_of_the_first_run_do_not_complete_the_second(self, infrahub: FakeInfrahub) -> None:
        second_run = self._second_run({_RUN_GENERATORS: None, _GENERATOR_CHECK: None} | _NOT_STARTED_AFTER_GENERATORS)
        infrahub.shows(Snapshot(self._first_run + second_run, _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        _assert_not_finished(result)
        assert result["started_at"] == self._second_run_started_at

    @pytest.mark.parametrize(
        "workflows",
        [
            pytest.param({_DATA_INTEGRITY}, id="data integrity"),
            pytest.param({_SCHEMA_INTEGRITY}, id="schema integrity"),
            pytest.param({_RUN_GENERATORS, _GENERATOR_CHECK}, id="generators"),
            pytest.param({_REFRESH_ARTIFACTS, _ARTIFACT_CHECK}, id="artifacts"),
            pytest.param({_REPOSITORY_CHECKS, _INTERNAL_CHECKS, _USER_CHECKS, _USER_CHECK_DEFINITION}, id="repository"),
            pytest.param({_USER_TESTS}, id="tests"),
        ],
    )
    async def test_a_run_of_only_some_checks_is_not_a_result(self, infrahub: FakeInfrahub, workflows: set[str]) -> None:
        second_run = self._second_run(dict.fromkeys(_CREATED_AFTER.keys() - workflows))
        infrahub.shows(Snapshot(self._first_run + second_run, _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        _assert_not_finished(result)
        assert "someone started only some of them again" in result["message"]

    @pytest.mark.parametrize("state", ["SCHEDULED", "RUNNING"])
    async def test_a_task_of_the_first_run_that_has_not_ended_delays_the_result_of_the_second(
        self, infrahub: FakeInfrahub, state: str
    ) -> None:
        """It can still change the validators, which both runs share."""
        first_run = _run({_GENERATOR_CHECK: state})
        infrahub.shows(Snapshot(first_run + self._second_run(), _PASSED_VALIDATORS))
        infrahub.shows(Snapshot(self._first_run + self._second_run(), _PASSED_VALIDATORS), at=12)

        result = await _wait(infrahub)

        assert result["run_id"] == self._second_run()[-1].id
        assert result["result"] == "passed"
        assert infrahub.clock.now == 20

    async def test_a_pending_task_of_the_first_run_does_not_delay_the_result_of_the_second(
        self, infrahub: FakeInfrahub
    ) -> None:
        """A worker that stops before it starts a task leaves the task pending for good."""
        first_run = _run({_GENERATOR_CHECK: "PENDING"})
        infrahub.shows(Snapshot(first_run + self._second_run(), _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["result"] == "passed"
        assert infrahub.clock.now == 5

    async def test_a_task_of_the_first_run_that_still_runs_is_named_at_the_time_limit(
        self, infrahub: FakeInfrahub
    ) -> None:
        first_run = _run({_GENERATOR_CHECK: "RUNNING"})
        infrahub.shows(Snapshot(first_run + self._second_run(), _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        _assert_not_finished(result)
        assert f"Checks are still running: Title of {_GENERATOR_CHECK} (" in result["message"]

    async def test_a_running_task_without_pipeline_id_of_the_second_run_is_waited_for(
        self, infrahub: FakeInfrahub
    ) -> None:
        second_run = self._second_run({_INTERNAL_CHECKS: "RUNNING"})
        infrahub.shows(Snapshot(self._first_run + second_run, _PASSED_VALIDATORS))

        _assert_not_finished(await _wait(infrahub))

    async def test_a_failed_task_without_pipeline_id_of_the_second_run_is_an_error(
        self, infrahub: FakeInfrahub
    ) -> None:
        second_run = self._second_run({_INTERNAL_CHECKS: "CRASHED"})
        infrahub.shows(Snapshot(self._first_run + second_run, _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["result"] == "error"
        assert [task["title"] for task in result["failed_tasks"]] == [f"Title of {_INTERNAL_CHECKS}"]

    async def test_a_failed_task_without_pipeline_id_of_the_first_run_does_not_count(
        self, infrahub: FakeInfrahub
    ) -> None:
        first_run = _run({_INTERNAL_CHECKS: "CRASHED"})
        infrahub.shows(Snapshot(first_run + self._second_run(), _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["run_id"] == self._second_run()[-1].id
        assert result["result"] == "passed"
        assert result["failed_tasks"] == []


class TestOverlappingRuns:
    """Someone starts the checks again before the first run ends."""

    @pytest.mark.parametrize(
        ("states", "expected"),
        [
            pytest.param({_SCHEMA_INTEGRITY: "CRASHED"}, "error", id="a failed task"),
            pytest.param({_ARTIFACT_CHECK: "SCHEDULED"}, None, id="a check that waits for a worker"),
            pytest.param(
                _NOT_STARTED_AFTER_GENERATORS | {_REPOSITORY_CHECKS: "SCHEDULED"},
                None,
                id="repository checks that wait for a worker",
            ),
        ],
    )
    async def test_a_second_run_that_starts_during_the_first_is_not_taken_for_a_git_conflict(
        self, infrahub: FakeInfrahub, states: dict[str, str | None], expected: str | None
    ) -> None:
        """The first run then starts its repository checks after the first tasks of the second run."""
        second_run = _run(states, pipeline_id="pipeline-2", created=3)
        infrahub.shows(Snapshot(_run() + second_run, _PASSED_VALIDATORS))

        result = await _wait(infrahub)

        assert result["started_at"] == "2026-12-25T10:21:15+00:00"
        assert result["result"] == expected

    async def test_late_repository_checks_of_the_first_run_are_not_a_third_run(self, infrahub: FakeInfrahub) -> None:
        second_run = _run(pipeline_id="pipeline-2", created=10)
        late = tuple(
            Task(workflow, created=100 + number + delay, title=f"Late {number}", repository=f"repository-{number}")
            for number in range(2)
            for workflow, delay in _CHECKS_OF_ONE_REPOSITORY
        )
        infrahub.shows(Snapshot(_run(dict.fromkeys(_STARTED_BY_REPOSITORY_CHECKS)) + second_run + late))

        _assert_not_finished(await _wait(infrahub, previous_run_id=second_run[-1].id))

    async def test_a_git_conflict_run_that_overlaps_the_next_run_does_not_hide_it(self, infrahub: FakeInfrahub) -> None:
        git_conflict_run = tuple(
            Task(
                _INTERNAL_CHECKS,
                created=599.6 + number * 0.8,
                title=f"Conflict {number}",
                repository=f"repository-{number}",
            )
            for number in range(2)
        )
        next_run = _run(pipeline_id="pipeline-2", created=600)
        not_started = dict.fromkeys(_STARTED_BY_REPOSITORY_CHECKS) | {_REPOSITORY_CHECKS: "SCHEDULED"}
        infrahub.shows(
            Snapshot(git_conflict_run + _run(not_started, pipeline_id="pipeline-2", created=600), _PASSED_VALIDATORS)
        )
        infrahub.shows(Snapshot(git_conflict_run + next_run, _PASSED_VALIDATORS), at=20)

        result = await _wait(infrahub)

        assert result["started_at"] == "2026-12-25T10:31:12+00:00"
        assert result["result"] == "passed"
        assert infrahub.clock.now == 25


async def test_an_outage_during_the_wait_only_delays_the_result(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run({_GENERATOR_CHECK: "RUNNING"}), _PASSED_VALIDATORS))
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS), at=12)
    infrahub.is_unavailable(5, 25)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 30


async def test_checks_are_not_finished_while_the_announced_artifact_checks_cannot_be_read(
    infrahub: FakeInfrahub,
) -> None:
    infrahub.shows(Snapshot(_run({_ARTIFACT_CHECK: None}), _PASSED_VALIDATORS))
    infrahub.is_unavailable(query="logs")

    _assert_not_finished(await _wait(infrahub))


_DATA_CONFLICT = {
    "name": "color",
    "type": "data",
    "kind": "TestingWidget",
    "id": "18f477d0-a420",
    "path": "data/18f477d0-a420/color/value",
    "path_type": "attribute",
    "property_name": "HAS_VALUE",
    "change_type": "attribute_value",
    "changes": [
        {"previous": "red", "new": "blue", "branch": "main", "action": "updated"},
        {"previous": "red", "new": "green", "branch": _BRANCH, "action": "updated"},
    ],
}
_DELETE_VERSUS_MODIFY_CONFLICT = {
    "name": "",
    "type": "data",
    "kind": "TestingWidget",
    "id": "18f477d0-a420",
    "path": "data/18f477d0-a420",
    "path_type": "node",
    "property_name": None,
    "change_type": "node",
    "changes": [
        {"previous": None, "new": None, "branch": "main", "action": "removed"},
        {"previous": None, "new": None, "branch": _BRANCH, "action": "updated"},
    ],
}
_SCHEMA_CONFLICT = {
    "name": "schema/TestingWidget/serial/unique",
    "type": "attribute.unique.update",
    "kind": "TestingWidget",
    "id": "18f477d0-a420",
    "path": "schema/TestingWidget/serial/unique",
    "branch": _BRANCH,
    "value": "NA",
}


@pytest.mark.parametrize(
    ("check", "message"),
    [
        pytest.param(
            _check("CoreStandardCheck", "tags-present", "alpha has no tag\nTraceback (most recent call last)"),
            "alpha has no tag",
            id="message",
        ),
        pytest.param(
            _check("CoreSchemaCheck", "Two nodes have the serial 'X1'", conflicts=[_SCHEMA_CONFLICT]),
            "Two nodes have the serial 'X1'; "
            "Conflict on TestingWidget 18f477d0-a420 schema/TestingWidget/serial/unique",
            id="schema conflict",
        ),
        pytest.param(
            _check("CoreFileCheck", "Merge Conflict", files=["widget.py", "schema.yml"]),
            "Conflict in widget.py, schema.yml",
            id="file conflict",
        ),
        pytest.param(_check("CoreStandardCheck", "tags-present"), "tags-present", id="no reason but a label"),
        pytest.param(
            _check("CoreStandardCheck", "tags-present", "FATAL Error/n:'tags'"),
            "FATAL Error/n:'tags'",
            id="exception in a user-defined check",
        ),
        pytest.param(
            _check("CoreStandardCheck", "tags-present", "alpha has no tag", ran_again=True),
            "alpha has no tag",
            id="same reason in two runs of a user-defined check",
        ),
        pytest.param(
            _check("CoreGeneratorCheck", "Beta", "Failed to execute generator: beta has no rack"),
            "Failed to execute generator: beta has no rack",
            id="first run of a generator check",
        ),
        pytest.param(
            _check("CoreArtifactCheck", "Widget-Config: Beta", "Failed to render artifact: beta has no rack"),
            "Failed to render artifact: beta has no rack",
            id="first run of an artifact check",
        ),
    ],
)
async def test_a_failed_check_is_reported_with_its_reason(
    infrahub: FakeInfrahub, check: dict[str, Any], message: str
) -> None:
    successful = _check("CoreStandardCheck", "names-valid", "Not a problem", conclusion="success")
    failed = Validator("Validator", conclusion="failure", checks=(successful, check))
    infrahub.shows(Snapshot(_run(), (*_PASSED_VALIDATORS, failed)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failures"] == [{"validator": "Validator", "check": check["display_label"], "message": message}]
    assert result["failure_count"] == 1


class WidgetCheck(InfrahubCheck):
    """A user-defined check that finds two problems."""

    query = "widgets"

    def validate(self, data: dict[str, Any]) -> None:
        self.log_info("Read 2 widgets\nalpha, beta")
        self.log_error("alpha has no tag")
        self.log_error("beta has 2 problems:\nno tag\nno color", object_id="18f477d0-a420", object_type="TestingWidget")


class CheckWithOneError(WidgetCheck):
    """A user-defined check that logs one error."""

    def __init__(self, error: str) -> None:
        super().__init__(branch=_BRANCH)
        self.error = error

    def validate(self, data: dict[str, Any]) -> None:
        self.log_error(self.error)


@pytest.mark.parametrize(
    ("error", "message"),
    [
        pytest.param("\nVLAN 10 is missing on:\n leaf1", "VLAN 10 is missing on:", id="first line is empty"),
        pytest.param("interface down\nLevel: 3", "Message: interface down", id="line that looks like the log"),
    ],
)
async def test_the_reason_of_a_user_defined_check_is_never_a_separator_line(
    infrahub: FakeInfrahub, error: str, message: str
) -> None:
    widget_check = CheckWithOneError(error)
    await widget_check.run(data={"widgets": []})
    failed_check = _check("CoreStandardCheck", "Widget-Check", widget_check.log_entries)
    infrahub.shows(Snapshot(_run(), (Validator("Check: widgets", conclusion="failure", checks=(failed_check,)),)))

    result = await _wait(infrahub)

    assert [failure["message"] for failure in result["failures"]] == [message]


async def test_a_log_with_many_spaces_does_not_block_the_server(infrahub: FakeInfrahub) -> None:
    widget_check = CheckWithOneError("alpha has no tag")
    widget_check.log_info(" " * 50_000 + "\nend")
    await widget_check.run(data={"widgets": []})
    failed_check = _check("CoreStandardCheck", "Widget-Check", widget_check.log_entries)
    infrahub.shows(Snapshot(_run(), (Validator("Check: widgets", conclusion="failure", checks=(failed_check,)),)))
    start = time.process_time()

    result = await _wait(infrahub)

    assert [failure["message"] for failure in result["failures"]] == ["alpha has no tag"]
    assert time.process_time() - start < _MAX_CPU_SECONDS


async def test_a_user_defined_check_is_reported_with_the_first_line_of_each_error(infrahub: FakeInfrahub) -> None:
    widget_check = WidgetCheck(branch=_BRANCH)
    await widget_check.run(data={"widgets": []})
    failed_check = _check("CoreStandardCheck", "Widget-Check", widget_check.log_entries)
    infrahub.shows(Snapshot(_run(), (Validator("Check: widgets", conclusion="failure", checks=(failed_check,)),)))

    result = await _wait(infrahub)

    assert [failure["message"] for failure in result["failures"]] == ["alpha has no tag; beta has 2 problems:"]


def _generator_check(
    target: str, *, label: str | None = None, validator: str = "Generator Validator"
) -> dict[str, Any]:
    """Return the check of a target for which the generator succeeded in the first run and failed in the second."""
    message = "Instance successfully generated"
    instance = f"{validator}/{target}"
    return _check("CoreGeneratorCheck", label or target.title(), message, ran_again=True, instance=instance)


def _generator_run(target: str, error: str | None, *, run: int = 2, validator: str = "Generator Validator") -> Task:
    """Return the task that ran the generator for a target: it completes when the generator fails too."""
    return Task(
        _SINGLE_GENERATOR_CHECK,
        pipeline_id=f"pipeline-{run}",
        created=600 * run,
        title=f"Execute Generator {validator} for {target}",
        errors=(f"Failed to execute generator: {error}\nTraceback (most recent call last):",) if error else (),
        log=("Generator run completed, starting update",),
        validator_id=validator,
        generator_instance=f"{validator}/{target}",
    )


def _generator_validator(*targets: str, label: str = "Generator Validator") -> Validator:
    checks = tuple(_generator_check(target, validator=label) for target in targets)
    return Validator(label, conclusion="failure", checks=checks)


async def test_a_generator_check_that_ran_again_is_reported_with_the_error_of_its_last_run(
    infrahub: FakeInfrahub,
) -> None:
    tasks = (_generator_run("beta", "beta has no site", run=1), _generator_run("beta", "beta has no rack", run=2))
    infrahub.shows(Snapshot(_run() + tasks, (_generator_validator("beta"),)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failures"] == [
        {
            "validator": "Generator Validator",
            "check": "Beta",
            "message": "Failed to execute generator: beta has no rack",
        }
    ]


async def test_each_generator_check_is_reported_with_the_error_of_its_own_task(infrahub: FakeInfrahub) -> None:
    tasks = (
        _generator_run("alpha", "alpha has no rack", validator="First generator"),
        _generator_run("beta", "beta has no rack", validator="First generator"),
        _generator_run("alpha", "alpha has no site", validator="Second generator"),
    )
    validators = (
        _generator_validator("alpha", "beta", label="First generator"),
        _generator_validator("alpha", label="Second generator"),
    )
    infrahub.shows(Snapshot(_run() + tasks, validators))

    result = await _wait(infrahub)

    assert [(failure["validator"], failure["check"], failure["message"]) for failure in result["failures"]] == [
        ("First generator", "Alpha", "Failed to execute generator: alpha has no rack"),
        ("First generator", "Beta", "Failed to execute generator: beta has no rack"),
        ("Second generator", "Alpha", "Failed to execute generator: alpha has no site"),
    ]


async def test_two_targets_with_the_same_name_keep_their_own_error(infrahub: FakeInfrahub) -> None:
    tasks = (
        _generator_run("ethernet1 of leaf1", "leaf1 has no VLAN"),
        _generator_run("ethernet1 of leaf2", "leaf2 has no address"),
    )
    checks = tuple(_generator_check(f"ethernet1 of {device}", label="Ethernet1") for device in ("leaf1", "leaf2"))
    infrahub.shows(Snapshot(_run() + tasks, (Validator("Generator Validator", conclusion="failure", checks=checks),)))

    result = await _wait(infrahub)

    assert [failure["message"] for failure in result["failures"]] == [
        "Failed to execute generator: leaf1 has no VLAN",
        "Failed to execute generator: leaf2 has no address",
    ]


_OLD_MESSAGE = "Infrahub kept the message of an earlier run."


@pytest.mark.parametrize(
    ("check", "task"),
    [
        pytest.param(
            _check("CoreArtifactCheck", "Widget-Config: Beta", "Artifact rendered successfully", ran_again=True),
            _generator_run("beta", "beta has no rack"),
            id="artifact check",
        ),
        pytest.param(_generator_check("beta"), _generator_run("beta", None), id="generator task without an error"),
        pytest.param(
            _generator_check("beta"), _generator_run("alpha", "alpha has no rack"), id="no task for the target"
        ),
    ],
)
async def test_the_message_of_an_earlier_run_is_never_given_as_the_reason(
    infrahub: FakeInfrahub, check: dict[str, Any], task: Task
) -> None:
    validator = Validator("Generator Validator", conclusion="failure", checks=(check,))
    infrahub.shows(Snapshot((*_run(), task), (validator,)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    [failure] = result["failures"]
    assert failure["message"].startswith(_OLD_MESSAGE)
    assert "View the log of the latest task of this check in Infrahub" in failure["message"]


@pytest.mark.parametrize("query", ["GeneratorCheckTasks", "TaskLogs("])
async def test_the_result_does_not_depend_on_the_log_of_a_generator_check(infrahub: FakeInfrahub, query: str) -> None:
    infrahub.shows(Snapshot((*_run(), _generator_run("beta", "beta has no rack")), (_generator_validator("beta"),)))
    infrahub.is_unavailable(query=query)

    result = await _wait(infrahub)

    assert result["finished"] is True
    assert result["result"] == "failed"
    [failure] = result["failures"]
    assert failure["message"].startswith(_OLD_MESSAGE)


async def test_an_outage_only_delays_the_reason_of_a_generator_check(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot((*_run(), _generator_run("beta", "beta has no rack")), (_generator_validator("beta"),)))
    infrahub.is_unavailable(5, 20, query="GeneratorCheckTasks")

    result = await _wait(infrahub)

    assert [failure["message"] for failure in result["failures"]] == ["Failed to execute generator: beta has no rack"]


def _data_integrity(*keep_branches: str | None, conflict: dict[str, Any] = _DATA_CONFLICT) -> Validator:
    """Infrahub keeps the failure of the validator when someone chooses the branch to keep."""
    checks = tuple(
        _check("CoreDataCheck", f"conflict-{number}", conflicts=[conflict], keep_branch=keep_branch)
        for number, keep_branch in enumerate(keep_branches)
    )
    return Validator("Data Integrity", conclusion="failure", checks=checks, kind="CoreDataValidator")


@pytest.mark.parametrize(
    ("conflict", "message"),
    [
        pytest.param(
            _DATA_CONFLICT,
            f"Conflict on TestingWidget 18f477d0-a420 color: 'blue' on main, 'green' on {_BRANCH}",
            id="two values",
        ),
        pytest.param(
            _DELETE_VERSUS_MODIFY_CONFLICT,
            f"Conflict on TestingWidget 18f477d0-a420: removed on main, updated on {_BRANCH}",
            id="delete versus modify",
        ),
    ],
)
async def test_a_data_conflict_is_reported_with_the_change_on_each_branch(
    infrahub: FakeInfrahub, conflict: dict[str, Any], message: str
) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity(None, conflict=conflict),)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failures"] == [{"validator": "Data Integrity", "check": "conflict-0", "message": message}]


@pytest.mark.parametrize("count", [2, 25], ids=["one page", "more than one page"])
async def test_data_conflicts_with_a_chosen_branch_do_not_fail_the_checks(infrahub: FakeInfrahub, count: int) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity(*["source", "target"] * count),)))

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert result["failures"] == []
    assert result["failure_count"] == 0


@pytest.mark.parametrize("resolved", [1, 25], ids=["one resolved conflict", "more than one page of resolved conflicts"])
async def test_a_data_conflict_without_a_chosen_branch_fails_the_checks(infrahub: FakeInfrahub, resolved: int) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity(*["source"] * resolved, None),)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert [failure["check"] for failure in result["failures"]] == [f"conflict-{resolved}"]
    assert result["failure_count"] == 1


async def test_failures_are_not_reported_before_the_checks_are_finished(infrahub: FakeInfrahub) -> None:
    """They can be those of a previous run."""
    infrahub.shows(Snapshot(_run({_DATA_INTEGRITY: "RUNNING"}), (_data_integrity(None),)))

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert result["failures"] == []
    assert result["failure_count"] == 0


@pytest.mark.parametrize("query", ["ProposedChangeResult", "UnresolvedConflicts"])
async def test_the_result_is_not_known_when_it_cannot_be_read(infrahub: FakeInfrahub, query: str) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity("source"),)))
    infrahub.is_unavailable(query=query)

    result = await _wait(infrahub)

    _assert_not_finished(result)
    assert result["message"] == (
        "The checks have ended, but Infrahub did not return their result in time. "
        "Call wait_for_proposed_change_checks again with the same arguments."
    )


async def test_a_result_that_cannot_be_read_has_the_same_fields_as_any_other(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity(None),)))
    infrahub.is_unavailable(end=100, query="ProposedChangeResult")

    unread = await _wait(infrahub)
    infrahub.clock.now = 100
    read = await _wait(infrahub)

    assert read["finished"] is True
    assert unread.keys() == read.keys() | {"message"}
    assert (unread["validators"], unread["failures"], unread["failed_tasks"]) == ([], [], [])
    assert (unread["failure_count"], unread["failed_task_count"]) == (0, 0)


@pytest.mark.parametrize("query", ["ProposedChangeResult", "UnresolvedConflicts"])
async def test_an_outage_after_the_last_check_only_delays_the_result(infrahub: FakeInfrahub, query: str) -> None:
    infrahub.shows(Snapshot(_run(), (_data_integrity("source"),)))
    infrahub.is_unavailable(5, 20, query=query)

    result = await _wait(infrahub)

    assert result["result"] == "passed"
    assert infrahub.clock.now == 20


@pytest.mark.parametrize("state", ["FAILED", "CRASHED", "CANCELLED"])
async def test_a_check_that_infrahub_could_not_run_is_an_error(infrahub: FakeInfrahub, state: str) -> None:
    """The error wins over a failed validator, because the list of problems is then incomplete."""
    log = ("Beginning subflow run", f"Finished in state {state.title()}('No worker answered')")
    tasks = tuple(
        replace(task, state=state, log=log) if task.workflow == _SCHEMA_INTEGRITY else task for task in _run()
    )
    infrahub.shows(Snapshot(tasks, (_data_integrity(None),)))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert result["failed_tasks"] == [
        {
            "task_id": _task_id(_SCHEMA_INTEGRITY, f"Title of {_SCHEMA_INTEGRITY}"),
            "title": f"Title of {_SCHEMA_INTEGRITY}",
            "workflow": _SCHEMA_INTEGRITY,
            "state": state,
            "validator": None,
            "message": "No worker answered",
        }
    ]


@pytest.mark.parametrize(
    "states",
    [
        pytest.param({_RUN_GENERATORS: "FAILED"} | _NOT_STARTED_AFTER_GENERATORS, id="run of the generators"),
        pytest.param({_REFRESH_ARTIFACTS: "FAILED", _ARTIFACT_CHECK: None}, id="refresh, after it announced a check"),
    ],
)
async def test_checks_that_a_failed_task_did_not_start_are_not_waited_for(
    infrahub: FakeInfrahub, states: dict[str, str | None]
) -> None:
    infrahub.shows(Snapshot(_run(states), _PASSED_VALIDATORS))

    assert (await _wait(infrahub))["result"] == "error"


@pytest.mark.parametrize("state", ["queued", "in_progress"])
async def test_a_validator_that_never_completed_is_an_error(infrahub: FakeInfrahub, state: str) -> None:
    abandoned = Validator("Repository Tests Validator", state=state, conclusion="unknown")
    infrahub.shows(Snapshot(_run(), (*_PASSED_VALIDATORS, abandoned)))

    result = await _wait(infrahub)

    assert result["result"] == "error"
    assert {"name": "Repository Tests Validator", "state": state, "conclusion": "unknown"} in result["validators"]


_ARTIFACT_VALIDATOR = Validator("Artifact Validator: widget-config", conclusion="failure")
_FAILED_ARTIFACT = Task(
    _SINGLE_ARTIFACT_CHECK,
    "FAILED",
    created=10,
    title="Create artifact for alpha",
    log=("Finished in state Failed('The Transform raised KeyError')",),
    validator_id=_ARTIFACT_VALIDATOR.label,
)


@pytest.mark.parametrize(
    "workflow",
    [
        _SINGLE_ARTIFACT_CHECK,
        _SINGLE_GENERATOR_CHECK,
        "git-repository-check-import-status",
        "git-repository-check-merge-conflict",
        "git-repository-run-user-check",
    ],
)
async def test_a_validator_that_failed_without_a_failed_check_gives_the_reason_of_its_task(
    infrahub: FakeInfrahub, workflow: str
) -> None:
    task = replace(_FAILED_ARTIFACT, workflow=workflow)
    infrahub.shows(Snapshot((*_run(), task), (*_PASSED_VALIDATORS, _ARTIFACT_VALIDATOR)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failures"] == []
    assert result["failed_tasks"] == [
        {
            "task_id": task.id,
            "title": "Create artifact for alpha",
            "workflow": workflow,
            "state": "FAILED",
            "validator": "Artifact Validator: widget-config",
            "message": "The Transform raised KeyError",
        }
    ]
    assert result["failed_task_count"] == 1


async def test_a_check_whose_task_never_started_gives_the_state_of_the_task(infrahub: FakeInfrahub) -> None:
    """Infrahub links a task to its branch, names it and writes its log only when the task starts."""
    task = replace(_FAILED_ARTIFACT, state="CANCELLED", title="logical-gecko", log=(), has_started=False)
    infrahub.shows(Snapshot((*_run(), task), (*_PASSED_VALIDATORS, _ARTIFACT_VALIDATOR)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failed_tasks"] == [
        {
            "task_id": task.id,
            "title": "logical-gecko",
            "workflow": task.workflow,
            "state": "CANCELLED",
            "validator": "Artifact Validator: widget-config",
            "message": None,
        }
    ]


async def test_the_failed_tasks_of_other_branches_do_not_hide_the_reason(infrahub: FakeInfrahub) -> None:
    """Infrahub returns the 200 most recent tasks."""
    others = tuple(
        replace(_FAILED_ARTIFACT, created=60, title=f"Other {number}", branch="other", validator_id="Other validator")
        for number in range(200)
    )
    infrahub.shows(Snapshot((*_run(), _FAILED_ARTIFACT, *others), (*_PASSED_VALIDATORS, _ARTIFACT_VALIDATOR)))

    result = await _wait(infrahub)

    assert [task["task_id"] for task in result["failed_tasks"]] == [_FAILED_ARTIFACT.id]


async def test_an_outage_only_delays_the_reason_of_a_failed_task(infrahub: FakeInfrahub) -> None:
    infrahub.shows(Snapshot((*_run(), _FAILED_ARTIFACT), (*_PASSED_VALIDATORS, _ARTIFACT_VALIDATOR)))
    infrahub.is_unavailable(5, 20, query="FailedChecks")

    result = await _wait(infrahub)

    assert [task["message"] for task in result["failed_tasks"]] == ["The Transform raised KeyError"]
    assert infrahub.clock.now == 20


@pytest.mark.parametrize(
    "task",
    [
        pytest.param(replace(_FAILED_ARTIFACT, validator_id="Another validator"), id="another validator"),
        pytest.param(replace(_FAILED_ARTIFACT, created=-60), id="a previous run"),
        pytest.param(replace(_FAILED_ARTIFACT, state="COMPLETED"), id="a successful check"),
    ],
)
async def test_the_reason_never_comes_from_an_unrelated_task(infrahub: FakeInfrahub, task: Task) -> None:
    infrahub.shows(Snapshot((*_run(), task), (*_PASSED_VALIDATORS, _ARTIFACT_VALIDATOR)))

    result = await _wait(infrahub)

    assert result["result"] == "failed"
    assert result["failed_tasks"] == []


async def test_a_failed_validator_after_many_successful_ones_fails_the_checks(infrahub: FakeInfrahub) -> None:
    validators = tuple(Validator(f"Artifact Validator: {number}") for number in range(150))
    failed = Validator("Artifact Validator: last", conclusion="failure")
    infrahub.shows(Snapshot(_run(), (*validators, failed)))

    assert (await _wait(infrahub))["result"] == "failed"


async def test_the_number_of_failures_is_limited_and_the_total_is_given(infrahub: FakeInfrahub) -> None:
    checks = tuple(_check("CoreStandardCheck", f"check-{number}", "Problem") for number in range(25))
    validators = tuple(Validator(f"Validator {number}", conclusion="failure", checks=checks) for number in range(4))
    infrahub.shows(Snapshot(_run(), validators))

    result = await _wait(infrahub)

    assert len(result["failures"]) == 50
    assert result["failure_count"] == 100


async def test_the_number_of_failed_tasks_is_limited_and_the_total_is_given(infrahub: FakeInfrahub) -> None:
    failed = tuple(replace(_FAILED_ARTIFACT, title=f"Create artifact {number}") for number in range(12))
    infrahub.shows(Snapshot(_run() + failed, (_ARTIFACT_VALIDATOR,)))

    result = await _wait(infrahub)

    assert len(result["failed_tasks"]) == 10
    assert all(task["message"] == "The Transform raised KeyError" for task in result["failed_tasks"])
    assert result["failed_task_count"] == 12


def _repositories(count: int, state: str) -> tuple[Task, ...]:
    return tuple(
        Task(_USER_CHECKS, state, created=number, title=f"Checks of repository {number}") for number in range(count)
    )


@pytest.mark.parametrize(
    ("tasks", "message"),
    [
        pytest.param((), "1 of 2 validators completed so far", id="no task"),
        pytest.param(
            _repositories(1, "SCHEDULED"), "1 of 2 validators completed so far", id="a waiting task has a random title"
        ),
        pytest.param(
            _repositories(1, "RUNNING"),
            "1 of 2 validators completed so far. Running: Checks of repository 0",
            id="one running task",
        ),
        pytest.param(
            _repositories(5, "RUNNING"),
            "1 of 2 validators completed so far. "
            "Running: Checks of repository 0, Checks of repository 1, Checks of repository 2 and 2 more",
            id="many running tasks",
        ),
    ],
)
async def test_the_progress_names_what_is_running(
    infrahub: FakeInfrahub, tasks: tuple[Task, ...], message: str
) -> None:
    validators = (Validator("Data Integrity"), Validator("Generator Validator", state="queued", conclusion="unknown"))
    infrahub.shows(Snapshot(tasks, validators))
    ctx = _ctx(infrahub)

    await wait_for_proposed_change_checks(ctx=ctx, proposed_change_id=_PC)

    assert {call.kwargs["message"] for call in ctx.report_progress.await_args_list} == {message}


@pytest.mark.parametrize("previous_run_id", [None, _run()[-1].id], ids=["no previous run", "previous run given"])
async def test_an_unknown_proposed_change_is_an_error(infrahub: FakeInfrahub, previous_run_id: str | None) -> None:
    infrahub.shows(Snapshot(_run(), _PASSED_VALIDATORS))

    with pytest.raises(ToolError, match=f"Infrahub has no proposed change with the ID {_OTHER_PC}"):
        await wait_for_proposed_change_checks(
            ctx=_ctx(infrahub), proposed_change_id=_OTHER_PC, previous_run_id=previous_run_id
        )


async def test_an_id_that_is_not_a_uuid_is_rejected_without_a_query(infrahub: FakeInfrahub) -> None:
    with pytest.raises(ToolError, match="'Add widgets' is not the ID of a proposed change"):
        await wait_for_proposed_change_checks(ctx=_ctx(infrahub), proposed_change_id="Add widgets")

    assert infrahub.query_count == 0
