"""The checks that Infrahub runs on a proposed change: when they are finished, and their result.

Infrahub has no single state for "all checks of this proposed change". The pipeline
that starts them is not visible in the API, validators appear one by one, and a
validator keeps its previous conclusion while its checks run again. So:

- the **tasks** of the pipeline decide whether the checks are finished
  (``ChecksRun.is_complete``);
- the **validators** decide the result (``_judge``).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from infrahub_mcp.infrahub_tasks import (
    COMPLETED,
    FAILED_STATES,
    FINAL_STATES,
    RUNNING,
    edges,
    read_outcomes,
    shorten,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from infrahub_sdk.client import InfrahubClient

    from infrahub_mcp.mcp_tasks import Wait

ChecksResult = Literal["passed", "failed", "error"]

_DATA_INTEGRITY = "proposed-changed-data-integrity"
_SCHEMA_INTEGRITY = "proposed-changed-schema-integrity"
_USER_TESTS = "proposed-changed-user-tests"
_RUN_GENERATORS = "proposed-changed-run-generator"
_REFRESH_ARTIFACTS = "proposed-changed-refresh-artifacts"
_REPOSITORY_CHECKS = "proposed-changed-repository-checks"
_GENERATOR_CHECK = "request-generator-definition-check"
_ARTIFACT_CHECK = "artifacts-generation-validation"
_INTERNAL_CHECKS = "git-repository-trigger-internal-checks"
_USER_CHECKS = "git-repository-trigger-user-checks"
_USER_CHECK_DEFINITION = "git-repository-user-checks-definition-trigger"

# Infrahub links a waiting task to its proposed change only for these workflows.
_VISIBLE_WHILE_WAITING = [
    _DATA_INTEGRITY,
    _SCHEMA_INTEGRITY,
    _USER_TESTS,
    _GENERATOR_CHECK,
    _INTERNAL_CHECKS,
    _USER_CHECKS,
    _USER_CHECK_DEFINITION,
]
# Each of these waits for the tasks of its own checks, so those are not followed one by one.
_PIPELINE_WORKFLOWS = [
    *_VISIBLE_WHILE_WAITING,
    _RUN_GENERATORS,
    _REFRESH_ARTIFACTS,
    _REPOSITORY_CHECKS,
    _ARTIFACT_CHECK,
]
# The tasks of single checks. A failed one can leave its validator without any failed check.
_SINGLE_CHECK_WORKFLOWS = [
    "git-repository-check-artifact-create",
    "git-repository-check-import-status",
    "git-repository-check-merge-conflict",
    "git-repository-run-user-check",
    "run-generator-as-check",
]

_OPEN_STATE = "open"
_SUCCESS = "success"
_VALIDATOR_COMPLETED = "completed"

_POLL_SECONDS = 5.0
# A task is visible a moment after the one that started it ended, and a log line two seconds
# after it was written: the checks are finished when two reads this far apart say so.
_CONFIRM_SECONDS = 5.0
_MAX_TASKS = 200
_MAX_VALIDATORS = 100
_MAX_CHECKS_PER_VALIDATOR = 20
_MAX_FAILURES = 50
_MAX_FAILED_TASKS = 10
_MAX_TITLES = 3

_CHECKS_STATE_QUERY = """
query ProposedChangeChecks(
  $pc: ID!, $related: [String], $workflows: [String], $waiting: [String], $tasks: Int, $validators: Int
) {
  CoreProposedChange(ids: [$pc]) {
    edges { node { id display_label state { value } source_branch { value } } }
  }
  CoreValidator(proposed_change__ids: [$pc], limit: $validators) {
    edges { node { id display_label state { value } } }
  }
  started: InfrahubTask(related_node__ids: $related, workflow: $workflows, limit: $tasks) {
    edges { node { id workflow title state created_at parameters } }
  }
  waiting: InfrahubTask(state: [SCHEDULED, PENDING, RUNNING], workflow: $waiting, limit: $tasks) {
    edges { node { id workflow title state created_at parameters } }
  }
}
"""

_CHECKS_RESULT_QUERY = """
query ProposedChangeResult($pc: ID!, $validators: Int, $checks: Int) {
  CoreValidator(proposed_change__ids: [$pc], limit: $validators) {
    edges { node {
      id display_label state { value } conclusion { value }
      failed: checks(conclusion__value: "failure", limit: $checks) {
        count
        edges { node {
          __typename display_label message { value }
          ... on CoreDataCheck { conflicts { value } keep_branch { value } }
          ... on CoreSchemaCheck { conflicts { value } }
          ... on CoreFileCheck { files { value } }
        } }
      }
    } }
  }
}
"""

_FAILED_TASKS_QUERY = """
query FailedChecks($branch: String, $workflows: [String], $tasks: Int) {
  InfrahubTask(branch: $branch, workflow: $workflows, state: [FAILED, CRASHED, CANCELLED], limit: $tasks) {
    edges { node { id workflow title state created_at parameters } }
  }
}
"""

_TASK_LOG_LINES_QUERY = """
query TaskLogLines($ids: [String], $log_limit: Int) {
  InfrahubTask(ids: $ids, log_limit: $log_limit) {
    edges { node { id logs { edges { node { message } } } } }
  }
}
"""
_MAX_LOG_LINES = 1000
_ARTIFACT_CHECK_LOG_LINE = re.compile(r"^Trigger processing of ")


@dataclass(frozen=True)
class CheckTask:  # pylint: disable=too-many-instance-attributes
    """One Infrahub task of the checks of a proposed change."""

    id: str
    workflow: str
    title: str
    state: str
    created_at: datetime
    # Shared by most tasks of one run of the checks; some tasks do not have it.
    run_id: str | None
    proposed_change_id: str | None
    validator_id: str | None

    @classmethod
    def from_node(cls, node: dict[str, Any]) -> CheckTask:
        """Build the task from its GraphQL node."""
        model = (node["parameters"] or {}).get("model") or {}
        return cls(
            id=node["id"],
            workflow=node["workflow"],
            title=node["title"],
            state=node["state"],
            created_at=datetime.fromisoformat(node["created_at"]),
            run_id=(model.get("branch_diff") or {}).get("pipeline_id"),
            proposed_change_id=model.get("proposed_change"),
            validator_id=model.get("validator_id"),
        )

    @property
    def is_final(self) -> bool:
        """Whether the task has ended."""
        return self.state in FINAL_STATES


@dataclass(frozen=True)
class ChecksRun:
    """The tasks of the most recent run of the checks."""

    id: str | None
    tasks: tuple[CheckTask, ...]

    @classmethod
    def latest(cls, tasks: Iterable[CheckTask], previous_run_id: str | None = None) -> ChecksRun:
        """Select the tasks of the most recent run, or none when that run is ``previous_run_id``."""
        tasks = sorted(tasks, key=lambda task: task.created_at)
        first_tasks = {task.run_id: task for task in reversed(tasks) if task.run_id is not None}
        if not first_tasks:
            return cls(id=None, tasks=tuple(tasks))
        newest = max(first_tasks.values(), key=lambda task: task.created_at)
        if newest.run_id == previous_run_id:
            return cls(id=None, tasks=())
        return cls(
            id=newest.run_id,
            tasks=tuple(
                task
                for task in tasks
                if task.run_id == newest.run_id or (task.run_id is None and task.created_at >= newest.created_at)
            ),
        )

    @property
    def started_at(self) -> datetime | None:
        """Creation time of the first task."""
        return self.tasks[0].created_at if self.tasks else None

    @property
    def active(self) -> list[CheckTask]:
        """Tasks that have not ended."""
        return [task for task in self.tasks if not task.is_final]

    @property
    def failed(self) -> list[CheckTask]:
        """Tasks that ended with an error, so that their checks did not run to the end."""
        return [task for task in self.tasks if task.state in FAILED_STATES]

    def with_workflow(self, workflow: str) -> list[CheckTask]:
        """Return the tasks of one workflow."""
        return [task for task in self.tasks if task.workflow == workflow]

    def _completed(self, workflow: str) -> bool:
        return any(task.state == COMPLETED for task in self.with_workflow(workflow))

    def is_complete(self, expected_artifact_checks: int) -> bool:
        """Return whether every task that Infrahub starts for the checks is known and has ended.

        Infrahub starts the user tests last, the artifact refresh and the repository
        checks after the generators, and then one artifact check per artifact definition.
        An artifact check that waits for a worker is not visible, hence
        ``expected_artifact_checks``.
        """
        if not self.tasks or self.active:
            return False
        if not self.with_workflow(_USER_TESTS):
            # A Git conflict between the branches: Infrahub runs only the repository checks.
            return bool(self.with_workflow(_INTERNAL_CHECKS)) and not (
                self.with_workflow(_RUN_GENERATORS) or self.with_workflow(_REPOSITORY_CHECKS)
            )
        if not self.with_workflow(_RUN_GENERATORS):
            return False
        if self._completed(_RUN_GENERATORS) and not (
            self.with_workflow(_REFRESH_ARTIFACTS) and self.with_workflow(_REPOSITORY_CHECKS)
        ):
            return False
        return len(self.with_workflow(_ARTIFACT_CHECK)) >= expected_artifact_checks

    @property
    def refresh_task_ids(self) -> list[str]:
        """Tasks whose log names the artifact definitions that Infrahub checks."""
        return [task.id for task in self.with_workflow(_REFRESH_ARTIFACTS) if task.state == COMPLETED]


@dataclass(frozen=True)
class ProposedChange:
    """The proposed change whose checks are followed."""

    id: str
    title: str
    state: str
    source_branch: str


@dataclass(frozen=True)
class ChecksProgress:
    """What is known about the checks when the tool stops waiting."""

    proposed_change: ProposedChange
    run: ChecksRun
    finished: bool


async def _expected_artifact_checks(wait: Wait, client: InfrahubClient, run: ChecksRun) -> int | None:
    """Count the artifact checks that Infrahub announced in the log of the artifact refresh."""
    if not run.refresh_task_ids:
        return 0
    data = await wait.query(client, _TASK_LOG_LINES_QUERY, {"ids": run.refresh_task_ids, "log_limit": _MAX_LOG_LINES})
    if data is None:
        return None
    return sum(
        _ARTIFACT_CHECK_LOG_LINE.match(line["message"]) is not None
        for task in edges(data, "InfrahubTask")
        for line in edges(task, "logs")
    )


def _describe(validators: list[dict[str, Any]], run: ChecksRun) -> str:
    """Describe the progress of the checks in one line."""
    completed = sum(validator["state"]["value"] == _VALIDATOR_COMPLETED for validator in validators)
    text = f"{completed} of {len(validators)} validators completed so far"
    # Until a task runs, its title is a random name.
    titles = [task.title for task in run.active if task.state == RUNNING]
    if not titles:
        return text
    more = f" and {len(titles) - _MAX_TITLES} more" if len(titles) > _MAX_TITLES else ""
    return f"{text}. Running: {', '.join(titles[:_MAX_TITLES])}{more}"


def _read_progress(data: dict[str, Any], previous_run_id: str | None) -> ChecksProgress | None:
    """Return the state of the checks, or ``None`` when the proposed change does not exist."""
    nodes = edges(data, "CoreProposedChange")
    if not nodes:
        return None
    node = nodes[0]
    started = [CheckTask.from_node(task) for task in edges(data, "started")]
    waiting = [CheckTask.from_node(task) for task in edges(data, "waiting")]
    tasks = {task.id: task for task in waiting if task.proposed_change_id == node["id"]}
    tasks |= {task.id: task for task in started}
    return ChecksProgress(
        proposed_change=ProposedChange(
            id=node["id"],
            title=node["display_label"],
            state=node["state"]["value"],
            source_branch=node["source_branch"]["value"],
        ),
        run=ChecksRun.latest(tasks.values(), previous_run_id),
        finished=False,
    )


async def follow_checks(
    wait: Wait, client: InfrahubClient, proposed_change_id: str, previous_run_id: str | None
) -> ChecksProgress | None:
    """Follow the most recent run of the checks until it is finished or ``wait`` is over.

    Returns ``None`` when Infrahub has no proposed change with this id.
    """
    variables = {
        "pc": proposed_change_id,
        "related": [proposed_change_id],
        "workflows": _PIPELINE_WORKFLOWS,
        "waiting": _VISIBLE_WHILE_WAITING,
        "tasks": _MAX_TASKS,
        "validators": _MAX_VALIDATORS,
    }
    progress: ChecksProgress | None = None
    complete_since: float | None = None
    complete_run: ChecksRun | None = None
    while True:
        data = await wait.query(client, _CHECKS_STATE_QUERY, variables)
        if data is not None:
            progress = _read_progress(data, previous_run_id)
            if progress is None:
                return None
            run = progress.run

            expected = await _expected_artifact_checks(wait, client, run) if not run.active else None
            if expected is None or not run.is_complete(expected):
                complete_since = None
            elif complete_since is None or complete_run != run:
                complete_since, complete_run = wait.elapsed, run
            elif wait.elapsed - complete_since >= _CONFIRM_SECONDS:
                return replace(progress, finished=True)

            if progress.proposed_change.state != _OPEN_STATE and complete_since is None:
                return progress
            await wait.report(_describe(edges(data, "CoreValidator"), run))
        if not await wait.pause(_POLL_SECONDS):
            return progress


def _conflict_text(conflict: dict[str, Any]) -> str:
    """Describe one data or schema conflict, with the value on each branch."""
    subject = " ".join(str(conflict[key]) for key in ("kind", "id", "name") if conflict.get(key))
    values = ", ".join(
        f"{change.get('new')!r} on {change['branch']}" for change in conflict.get("changes") or [] if "branch" in change
    )
    return f"Conflict on {subject or conflict.get('path')}{f': {values}' if values else ''}"


def _check_message(check: dict[str, Any]) -> str:
    """Return the reason of a failed check. The attribute that holds it depends on the kind of check."""
    if message := check["message"]["value"]:
        return shorten(message)
    if conflicts := (check.get("conflicts") or {}).get("value"):
        # The label of a schema check is its violation; that of a data check only names the attribute.
        texts = [_conflict_text(conflict) for conflict in conflicts]
        if check["__typename"] == "CoreSchemaCheck":
            texts.insert(0, check["display_label"])
        return shorten("; ".join(texts))
    if files := (check.get("files") or {}).get("value"):
        return shorten(f"Conflict in {', '.join(files)}")
    return shorten(check["display_label"] or check["__typename"])


def _unresolved_checks(validator: dict[str, Any]) -> list[dict[str, Any]]:
    """Return the failed checks, without the data conflicts for which someone chose the branch to keep."""
    return [check for check in edges(validator, "failed") if (check.get("keep_branch") or {}).get("value") is None]


def _has_failed(validator: dict[str, Any]) -> bool:
    """Return whether a validator found a problem that nobody has resolved."""
    if validator["conclusion"]["value"] == _SUCCESS:
        return False
    # Without any failed check, the failed task of the validator has the reason.
    return not validator["failed"]["count"] or bool(_unresolved_checks(validator))


def _judge(validators: list[dict[str, Any]], run: ChecksRun) -> ChecksResult:
    """Return the result of the checks. ``error`` means that Infrahub could not run some of them."""
    if run.failed or any(validator["state"]["value"] != _VALIDATOR_COMPLETED for validator in validators):
        return "error"
    return "failed" if any(_has_failed(validator) for validator in validators) else "passed"


async def _failed_single_checks(
    wait: Wait, client: InfrahubClient, progress: ChecksProgress, validator_ids: set[str]
) -> list[CheckTask]:
    """Return the failed tasks behind validators that report a failure but no failed check."""
    if not validator_ids:
        return []
    data = await wait.query(
        client,
        _FAILED_TASKS_QUERY,
        {
            "branch": progress.proposed_change.source_branch,
            "workflows": _SINGLE_CHECK_WORKFLOWS,
            "tasks": _MAX_TASKS,
        },
    )
    started_at = progress.run.started_at
    if data is None or started_at is None:
        return []
    tasks = [CheckTask.from_node(node) for node in edges(data, "InfrahubTask")]
    return [task for task in tasks if task.validator_id in validator_ids and task.created_at >= started_at]


async def read_result(wait: Wait, client: InfrahubClient, progress: ChecksProgress) -> dict[str, Any] | None:
    """Return the result of the checks and the reasons of the failures, or ``None`` during an outage."""
    data = await wait.query(
        client,
        _CHECKS_RESULT_QUERY,
        {
            "pc": progress.proposed_change.id,
            "validators": _MAX_VALIDATORS,
            "checks": _MAX_CHECKS_PER_VALIDATOR,
        },
    )
    if data is None:
        return None
    validators = edges(data, "CoreValidator")
    names = {validator["id"]: validator["display_label"] for validator in validators}
    failing = [validator for validator in validators if _has_failed(validator)] if progress.finished else []

    failures = [
        {"validator": validator["display_label"], "check": check["display_label"], "message": _check_message(check)}
        for validator in failing
        for check in _unresolved_checks(validator)
    ]
    failure_count = sum(validator["failed"]["count"] for validator in failing)

    unexplained = {validator["id"] for validator in failing if not validator["failed"]["count"]}
    failed_tasks = progress.run.failed + await _failed_single_checks(wait, client, progress, unexplained)
    outcomes = {}
    if failed_tasks:
        outcomes = await read_outcomes(wait, client, [task.id for task in failed_tasks[:_MAX_FAILED_TASKS]])

    return {
        "result": _judge(validators, progress.run) if progress.finished else None,
        "validators": [
            {
                "name": validator["display_label"],
                "state": validator["state"]["value"],
                "conclusion": validator["conclusion"]["value"],
            }
            for validator in validators
        ],
        "failures": failures[:_MAX_FAILURES],
        "failure_count": failure_count,
        "failed_tasks": [
            {
                "task_id": task.id,
                "title": task.title,
                "validator": names.get(task.validator_id or ""),
                "message": outcomes[task.id].message if task.id in outcomes else None,
            }
            for task in failed_tasks[:_MAX_FAILED_TASKS]
        ],
        "failed_task_count": len(failed_tasks),
    }
