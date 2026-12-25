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
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from infrahub_mcp.infrahub_tasks import (
    COMPLETED,
    FAILED_STATES,
    FINAL_STATES,
    MAX_LOG_LINES,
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

# Infrahub shows a task that waits for a worker only for these workflows.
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
_GENERATOR_AS_CHECK = "run-generator-as-check"
_SINGLE_CHECK_WORKFLOWS = [
    "git-repository-check-artifact-create",
    "git-repository-check-import-status",
    "git-repository-check-merge-conflict",
    "git-repository-run-user-check",
    _GENERATOR_AS_CHECK,
]

_PENDING = "PENDING"
_OPEN_STATE = "open"
_SUCCESS = "success"
_VALIDATOR_COMPLETED = "completed"
_DATA_VALIDATOR = "CoreDataValidator"
_GENERATOR_CHECK_KIND = "CoreGeneratorCheck"

# A task is visible a moment after the one that started it ended, and a log line two seconds
# after it was written: the checks are finished when two reads this far apart say so.
_CONFIRM_SECONDS = 5.0
# Most tasks are not visible while they wait for a worker, which takes minutes when the workers are busy.
_MAX_IDLE_SECONDS = 600.0
# A run waits for a worker before its first visible task, and a task whose worker stopped can wait for good.
_MAX_START_SECONDS = 1800.0
# The most that Infrahub returns in one query.
_MAX_TASKS = 200
_MAX_TASK_PAGES = 5
_MAX_VALIDATORS = 1000
_MAX_CHECKS_PER_VALIDATOR = 20
_MAX_FAILURES = 50
_MAX_FAILED_TASKS = 10
_MAX_TITLES = 3

_CHECKS_STATE_QUERY = """
query ProposedChangeChecks(
  $pc: ID!, $related: [String], $workflows: [String], $waiting: [String], $tasks: Int, $validators: Int,
  $previous: [String], $has_previous: Boolean!
) {
  CoreProposedChange(ids: [$pc]) {
    edges { node { id display_label state { value } source_branch { value } } }
  }
  CoreValidator(proposed_change__ids: [$pc], limit: $validators) {
    edges { node { id display_label state { value } } }
  }
  started: InfrahubTask(related_node__ids: $related, workflow: $workflows, limit: $tasks) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
  previous: InfrahubTask(ids: $previous, workflow: $workflows, limit: 1) @include(if: $has_previous) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
  waiting: InfrahubTask(state: [SCHEDULED, PENDING, RUNNING], workflow: $waiting, limit: $tasks) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
  never_started: InfrahubTask(state: [FAILED, CRASHED, CANCELLED], workflow: $waiting, limit: $tasks) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
}
"""

_OLDER_TASKS_QUERY = """
query OlderTasks($related: [String], $workflows: [String], $waiting: [String], $tasks: Int, $offset: Int) {
  started: InfrahubTask(related_node__ids: $related, workflow: $workflows, limit: $tasks, offset: $offset) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
  never_started: InfrahubTask(
    state: [FAILED, CRASHED, CANCELLED], workflow: $waiting, limit: $tasks, offset: $offset
  ) {
    edges { node { id workflow title state created_at start_time updated_at parameters } }
  }
}
"""

_CHECKS_RESULT_QUERY = """
query ProposedChangeResult($pc: ID!, $validators: Int, $checks: Int) {
  CoreValidator(proposed_change__ids: [$pc], limit: $validators) {
    edges { node {
      __typename id display_label state { value } conclusion { value }
      failed: checks(conclusion__value: "failure", limit: $checks) {
        count
        edges { node {
          __typename id display_label
          message { value updated_at } created_at { updated_at }
          ... on CoreGeneratorCheck { instance { value } }
          ... on CoreSchemaCheck { conflicts { value } }
          ... on CoreFileCheck { files { value } }
        } }
      }
    } }
  }
}
"""

# Someone can resolve a data conflict by choosing the branch to keep; the check still counts as failed.
_UNRESOLVED_CONFLICTS_QUERY = """
query UnresolvedConflicts($validators: [ID], $checks: Int) {
  CoreDataCheck(
    validator__ids: $validators, conclusion__value: "failure", keep_branch__isnull: true, limit: $checks
  ) {
    count
    edges { node { __typename id display_label message { value } conflicts { value } } }
  }
}
"""

# Infrahub links a task to its branch when the task starts, so a task that failed before has no branch.
_FAILED_TASKS_QUERY = """
query FailedChecks($branch: String, $workflows: [String], $tasks: Int) {
  of_branch: InfrahubTask(
    branch: $branch, workflow: $workflows, state: [FAILED, CRASHED, CANCELLED], limit: $tasks
  ) {
    edges { node { id workflow title state created_at updated_at parameters } }
  }
  of_all_branches: InfrahubTask(workflow: $workflows, state: [FAILED, CRASHED, CANCELLED], limit: $tasks) {
    edges { node { id workflow title state created_at updated_at parameters } }
  }
}
"""

_GENERATOR_CHECK_TASKS_QUERY = """
query GeneratorCheckTasks($related: [String], $workflows: [String], $tasks: Int) {
  InfrahubTask(related_node__ids: $related, workflow: $workflows, limit: $tasks) {
    edges { node { id workflow title state created_at updated_at parameters } }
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
_ARTIFACT_CHECK_LOG_LINE = re.compile(r"^Trigger processing of ")

# A user-defined check stores each entry of its log as "Message: <text>" and "Level: <level>", after a separator line.
_LOGGED_ERROR = re.compile(r"^Message: (.*(?:\n(?!Message: |Level: ).*)*)\nLevel: ERROR$", re.MULTILINE)

# When one of these checks runs again, Infrahub updates its conclusion but keeps the message of the first run.
_KEEPS_FIRST_MESSAGE = frozenset({"CoreArtifactCheck", _GENERATOR_CHECK_KIND})
_OLD_MESSAGE = (
    "Infrahub kept the message of an earlier run. "
    "View the log of the latest task of this check in Infrahub for the reason."
)


@dataclass(frozen=True)
class CheckTask:  # pylint: disable=too-many-instance-attributes
    """One Infrahub task of the checks of a proposed change."""

    id: str
    workflow: str
    title: str
    state: str
    created_at: datetime
    # The end of the task when it has ended.
    updated_at: datetime = field(compare=False)
    # Shared by most tasks of one run of the checks; some tasks do not have it.
    pipeline_id: str | None
    proposed_change_id: str | None
    validator_id: str | None
    repository_id: str | None
    generator_instance: str | None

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
            updated_at=datetime.fromisoformat(node["updated_at"]),
            pipeline_id=(model.get("branch_diff") or {}).get("pipeline_id"),
            proposed_change_id=model.get("proposed_change"),
            validator_id=model.get("validator_id"),
            repository_id=model.get("repository") or model.get("repository_id"),
            generator_instance=model.get("generator_instance"),
        )

    @property
    def is_final(self) -> bool:
        """Whether the task has ended."""
        return self.state in FINAL_STATES

    @property
    def creation_order(self) -> tuple[datetime, str]:
        """Sort key: Infrahub can create two tasks at the same time and return them in any order."""
        return self.created_at, self.id


def _git_conflict_run(tasks: list[CheckTask]) -> list[CheckTask]:
    """Return the tasks of the most recent run if it stopped on a Git conflict.

    ``tasks`` are in the order of their creation. A run that finds a Git conflict between
    the branches starts only the internal checks of each repository. A complete run also
    starts the user checks of each repository, right after its internal checks.
    """
    run: list[CheckTask] = []
    repositories: set[str | None] = set()
    for task in reversed(tasks):
        if task.workflow == _INTERNAL_CHECKS:
            if task.repository_id in repositories:
                break
            run.append(task)
        if task.workflow in {_INTERNAL_CHECKS, _USER_CHECKS}:
            repositories.add(task.repository_id)
    return run[::-1]


class UnknownRunError(ValueError):
    """The proposed change has no run of the checks with the given ID."""


@dataclass(frozen=True)
class ChecksRun:
    """The most recent run of the checks."""

    tasks: tuple[CheckTask, ...]
    # Tasks of earlier runs that have not ended: they can still change the same validators.
    earlier_active: tuple[CheckTask, ...] = ()

    @classmethod
    def latest(cls, tasks: Iterable[CheckTask], previous: CheckTask | None = None) -> ChecksRun:
        """Select the tasks of the most recent run that started after ``previous``, the last task of another run."""
        tasks = sorted(tasks, key=lambda task: task.creation_order)
        run = [task for task in tasks if previous is None or task.creation_order > previous.creation_order]
        git_conflict_run = _git_conflict_run(run)
        first_tasks = {task.pipeline_id: task for task in reversed(run) if task.pipeline_id is not None}
        if first_tasks:
            newest = max(first_tasks.values(), key=lambda task: task.created_at)
            run = [
                task
                for task in run
                if task.pipeline_id == newest.pipeline_id
                or (task.pipeline_id is None and task.created_at >= newest.created_at)
            ]
            # A repository-checks task that failed can have started only the internal checks of a repository.
            ends = [t.updated_at for t in run if t.workflow == _REPOSITORY_CHECKS and t.state in FAILED_STATES]
            if git_conflict_run and git_conflict_run[0].created_at <= max([newest.created_at, *ends]):
                git_conflict_run = []
        run = git_conflict_run or run
        selected = {task.id for task in run}
        return cls(
            tasks=tuple(run),
            earlier_active=tuple(
                task
                for task in tasks
                # A worker that stops before it starts a task leaves the task pending for good.
                if not task.is_final and task.state != _PENDING and task.id not in selected
            ),
        )

    @property
    def id(self) -> str | None:
        """ID of the run: that of its last task, because no ID of Infrahub exists for every run."""
        return self.tasks[-1].id if self.tasks else None

    @property
    def started_at(self) -> datetime | None:
        """Creation time of the first task."""
        return self.tasks[0].created_at if self.tasks else None

    @property
    def stopped_on_git_conflict(self) -> bool:
        """Whether Infrahub started only the internal checks of the repositories."""
        return bool(self.tasks) and all(task.workflow == _INTERNAL_CHECKS for task in self.tasks)

    @property
    def active(self) -> list[CheckTask]:
        """Tasks that have not ended and can still change the result."""
        return [*(task for task in self.tasks if not task.is_final), *self.earlier_active]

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
            return self.stopped_on_git_conflict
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
    # Infrahub has so many recent tasks that some of this run can be missing from ``run``.
    can_miss_tasks: bool = False


async def _expected_artifact_checks(wait: Wait, client: InfrahubClient, run: ChecksRun) -> int | None:
    """Count the artifact checks that Infrahub announced in the log of the artifact refresh."""
    if not run.refresh_task_ids:
        return 0
    data = await wait.query(client, _TASK_LOG_LINES_QUERY, {"ids": run.refresh_task_ids, "log_limit": MAX_LOG_LINES})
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


def _latest_run(data: dict[str, Any], proposed_change_id: str, previous_run_id: str | None) -> ChecksRun:
    """Return the most recent run from the lists of tasks.

    A task is linked to its proposed change only when a worker starts it. Until then, or
    when it ended before, its parameters name the proposed change.

    Raises:
        UnknownRunError: When no task of the checks of the proposed change has the ID ``previous_run_id``.
    """
    not_linked = map(CheckTask.from_node, [*edges(data, "waiting"), *edges(data, "never_started")])
    tasks = {task.id: task for task in not_linked if task.proposed_change_id == proposed_change_id}
    tasks |= {task.id: task for task in map(CheckTask.from_node, edges(data, "started"))}
    if previous_run_id is None:
        return ChecksRun.latest(tasks.values())
    for previous in map(CheckTask.from_node, edges(data, "previous")):
        if previous.proposed_change_id == proposed_change_id:
            return ChecksRun.latest(tasks.values(), previous)
    raise UnknownRunError(previous_run_id)


def _can_hide_tasks(nodes: list[dict[str, Any]], run: ChecksRun) -> bool:
    """Return whether a list, which has the most recent tasks first, can be too short for the tasks of ``run``."""
    if len(nodes) < _MAX_TASKS:
        return False
    oldest = nodes[-1]["start_time"] or nodes[-1]["created_at"]
    return run.started_at is None or datetime.fromisoformat(oldest) >= run.started_at


def _knows_start(started: list[dict[str, Any]], run: ChecksRun) -> bool:
    """Return whether the list of tasks goes back to the start of ``run``.

    A complete run starts with the generators. When no complete run precedes a run that
    stopped on a Git conflict, its tasks can also be the end of a longer run.
    """
    if not run.stopped_on_git_conflict:
        return bool(run.with_workflow(_RUN_GENERATORS))
    return any(task["workflow"] == _RUN_GENERATORS for task in started)


async def _read_state(
    wait: Wait, client: InfrahubClient, proposed_change_id: str, previous_run_id: str | None
) -> tuple[dict[str, Any], bool] | None:
    """Read the state of the checks, and whether tasks of the most recent run can be missing from it.

    Returns ``None`` when Infrahub does not answer.
    """
    tasks = {
        "related": [proposed_change_id],
        "workflows": _PIPELINE_WORKFLOWS,
        "waiting": _VISIBLE_WHILE_WAITING,
        "tasks": _MAX_TASKS,
    }
    previous = {"previous": [previous_run_id], "has_previous": previous_run_id is not None}
    data = await wait.query(
        client, _CHECKS_STATE_QUERY, {"pc": proposed_change_id, "validators": _MAX_VALIDATORS, **tasks, **previous}
    )
    if data is None:
        return None
    if not edges(data, "CoreProposedChange"):
        return data, False
    last_page = data
    pages = 1
    while True:
        run = _latest_run(data, proposed_change_id, previous_run_id)
        if not run.tasks:
            return data, False
        started, never_started = edges(last_page, "started"), edges(last_page, "never_started")
        is_cut = _can_hide_tasks(started, run) or _can_hide_tasks(never_started, run)
        if len(started) == _MAX_TASKS and not _knows_start(edges(data, "started"), run):
            is_cut = True
        if not is_cut or pages == _MAX_TASK_PAGES:
            return data, is_cut or _can_hide_tasks(edges(data, "waiting"), run)
        older = await wait.query(client, _OLDER_TASKS_QUERY, tasks | {"offset": pages * _MAX_TASKS})
        if older is None:
            return None
        last_page = older
        pages += 1
        for name in ("started", "never_started"):
            data[name]["edges"].extend(last_page[name]["edges"])


def _read_progress(data: dict[str, Any], previous_run_id: str | None, *, is_cut: bool) -> ChecksProgress | None:
    """Return the state of the checks, or ``None`` when the proposed change does not exist."""
    nodes = edges(data, "CoreProposedChange")
    if not nodes:
        return None
    node = nodes[0]
    return ChecksProgress(
        proposed_change=ProposedChange(
            id=node["id"],
            title=node["display_label"],
            state=node["state"]["value"],
            source_branch=node["source_branch"]["value"],
        ),
        run=_latest_run(data, node["id"], previous_run_id),
        finished=False,
        can_miss_tasks=is_cut,
    )


class _Activity:
    """Remembers when the checks last ran or changed."""

    def __init__(self, now: float) -> None:
        self._last = now
        self._run: ChecksRun | None = None

    def is_too_old(self, run: ChecksRun, now: float) -> bool:
        """Return whether nothing has happened for longer than the limit for the state of ``run``."""
        if run != self._run or any(task.state == RUNNING for task in run.active):
            self._last, self._run = now, run
        waits_for_a_worker = run.active or not run.tasks
        return now - self._last > (_MAX_START_SECONDS if waits_for_a_worker else _MAX_IDLE_SECONDS)


async def follow_checks(
    wait: Wait, client: InfrahubClient, proposed_change_id: str, previous_run_id: str | None
) -> ChecksProgress | None:
    """Follow the most recent run of the checks until it is finished or ``wait`` is over.

    It also stops when nothing changes: for ``_MAX_IDLE_SECONDS`` when no task is active, for
    ``_MAX_START_SECONDS`` when there is no task yet or the active ones wait for a worker.
    Returns ``None`` when Infrahub has no proposed change with this id.
    """
    progress: ChecksProgress | None = None
    complete_since: float | None = None
    complete_run: ChecksRun | None = None
    activity = _Activity(wait.elapsed)
    while True:
        state = await _read_state(wait, client, proposed_change_id, previous_run_id)
        if state is not None:
            data, is_cut = state
            progress = _read_progress(data, previous_run_id, is_cut=is_cut)
            if progress is None:
                return None
            run = progress.run

            expected = await _expected_artifact_checks(wait, client, run) if not run.active else None
            if expected is None or is_cut or not run.is_complete(expected):
                complete_since = None
            elif complete_since is None or complete_run != run:
                complete_since, complete_run = wait.elapsed, run
            elif wait.elapsed - complete_since >= _CONFIRM_SECONDS:
                return replace(progress, finished=True)

            has_stopped = activity.is_too_old(run, wait.elapsed) or progress.proposed_change.state != _OPEN_STATE
            if has_stopped and complete_since is None:
                return progress
            await wait.report(_describe(edges(data, "CoreValidator"), run))
        if not await wait.pause(wait.poll_seconds if complete_since is None else _CONFIRM_SECONDS):
            return progress


def _conflict_text(conflict: dict[str, Any]) -> str:
    """Describe one data or schema conflict, with the value on each branch."""
    subject = " ".join(str(conflict[key]) for key in ("kind", "id", "name") if conflict.get(key))
    values = ", ".join(
        f"{change['action'] if change.get('new') is None else repr(change['new'])} on {change['branch']}"
        for change in conflict.get("changes") or []
        if "branch" in change
    )
    return f"Conflict on {subject or conflict.get('path')}{f': {values}' if values else ''}"


def _has_old_message(check: dict[str, Any]) -> bool:
    """Return whether the check ran again after Infrahub wrote its message."""
    return (
        check["__typename"] in _KEEPS_FIRST_MESSAGE
        and check["message"]["updated_at"] != check["created_at"]["updated_at"]
    )


def _check_message(check: dict[str, Any]) -> str:
    """Return the reason of a failed check. The attribute that holds it depends on the kind of check."""
    if _has_old_message(check):
        return _OLD_MESSAGE
    if message := check["message"]["value"]:
        errors = [error for entry in _LOGGED_ERROR.findall(message) if (error := shorten(entry))]
        return shorten("; ".join(errors) or message.lstrip("-\n"))
    if conflicts := (check.get("conflicts") or {}).get("value"):
        # The label of a schema check is its violation; that of a data check only names the attribute.
        texts = [_conflict_text(conflict) for conflict in conflicts]
        if check["__typename"] == "CoreSchemaCheck":
            texts.insert(0, check["display_label"])
        return shorten("; ".join(texts))
    if files := (check.get("files") or {}).get("value"):
        return shorten(f"Conflict in {', '.join(files)}")
    return shorten(check["display_label"] or check["__typename"])


def _has_failed(validator: dict[str, Any]) -> bool:
    """Return whether a validator found a problem that nobody has resolved."""
    return validator["conclusion"]["value"] != _SUCCESS and not validator.get("is_resolved")


def _judge(validators: list[dict[str, Any]], run: ChecksRun) -> ChecksResult:
    """Return the result of the checks. ``error`` means that Infrahub could not run some of them."""
    if run.failed or any(validator["state"]["value"] != _VALIDATOR_COMPLETED for validator in validators):
        return "error"
    return "failed" if any(_has_failed(validator) for validator in validators) else "passed"


async def _read_validators(wait: Wait, client: InfrahubClient, proposed_change_id: str) -> list[dict[str, Any]] | None:
    """Return the validators with their failed checks, without the data conflicts that someone resolved."""
    data = await wait.query_until_answer(
        client,
        _CHECKS_RESULT_QUERY,
        {"pc": proposed_change_id, "validators": _MAX_VALIDATORS, "checks": _MAX_CHECKS_PER_VALIDATOR},
    )
    if data is None:
        return None
    validators = edges(data, "CoreValidator")
    for validator in validators:
        if validator["__typename"] != _DATA_VALIDATOR or not validator["failed"]["count"]:
            continue
        data = await wait.query_until_answer(
            client,
            _UNRESOLVED_CONFLICTS_QUERY,
            {"validators": [validator["id"]], "checks": _MAX_CHECKS_PER_VALIDATOR},
        )
        if data is None:
            return None
        validator["failed"] = data["CoreDataCheck"]
        validator["is_resolved"] = not data["CoreDataCheck"]["count"]
    return validators


async def _failed_single_checks(
    wait: Wait, client: InfrahubClient, progress: ChecksProgress, validator_ids: set[str]
) -> list[CheckTask]:
    """Return the failed tasks behind validators that report a failure but no failed check."""
    if not validator_ids:
        return []
    data = await wait.query_until_answer(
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
    nodes = {node["id"]: node for node in [*edges(data, "of_branch"), *edges(data, "of_all_branches")]}
    tasks = [CheckTask.from_node(node) for node in nodes.values()]
    return [task for task in tasks if task.validator_id in validator_ids and task.created_at >= started_at]


async def _read_generator_errors(
    wait: Wait, client: InfrahubClient, proposed_change_id: str, checks: list[dict[str, Any]]
) -> dict[str, str]:
    """Return the reasons of generator checks that ran again, by check ID, from the logs of their last tasks."""
    # Not the name of the target: two targets of a generator can have the same one.
    repeated = {
        check["instance"]["value"]: check["id"]
        for check in checks
        if check["__typename"] == _GENERATOR_CHECK_KIND and _has_old_message(check)
    }
    if not repeated:
        return {}
    data = await wait.query_until_answer(
        client,
        _GENERATOR_CHECK_TASKS_QUERY,
        {"related": [proposed_change_id], "workflows": [_GENERATOR_AS_CHECK], "tasks": _MAX_TASKS},
    )
    if data is None:
        return {}
    last_tasks: dict[str, CheckTask] = {}
    for task in sorted(map(CheckTask.from_node, edges(data, "InfrahubTask")), key=lambda task: task.created_at):
        if task.generator_instance and (check_id := repeated.get(task.generator_instance)):
            last_tasks[check_id] = task
    if not last_tasks:
        return {}
    outcomes = await read_outcomes(wait, client, {task.id: task.state for task in last_tasks.values()})
    return {
        check_id: outcomes[task.id].errors[-1]
        for check_id, task in last_tasks.items()
        if task.id in outcomes and outcomes[task.id].errors
    }


async def read_result(wait: Wait, client: InfrahubClient, progress: ChecksProgress) -> dict[str, Any] | None:
    """Return the result of the checks and the reasons of the failures, or ``None`` when ``wait`` is over first."""
    validators = await _read_validators(wait, client, progress.proposed_change.id)
    if validators is None:
        return None
    names = {validator["id"]: validator["display_label"] for validator in validators}
    failing = [validator for validator in validators if _has_failed(validator)] if progress.finished else []

    failed_checks = [(validator["id"], check) for validator in failing for check in edges(validator, "failed")]
    failed_checks = failed_checks[:_MAX_FAILURES]
    generator_errors = await _read_generator_errors(
        wait, client, progress.proposed_change.id, [check for _, check in failed_checks]
    )
    failure_count = sum(validator["failed"]["count"] for validator in failing)

    unexplained = {validator["id"] for validator in failing if not validator["failed"]["count"]}
    failed_tasks = progress.run.failed + await _failed_single_checks(wait, client, progress, unexplained)
    outcomes = {}
    if failed_tasks:
        outcomes = await read_outcomes(wait, client, {task.id: task.state for task in failed_tasks[:_MAX_FAILED_TASKS]})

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
        "failures": [
            {
                "validator": names[validator_id],
                "check": check["display_label"],
                "message": generator_errors.get(check["id"]) or _check_message(check),
            }
            for validator_id, check in failed_checks
        ],
        "failure_count": failure_count,
        "failed_tasks": [
            {
                "task_id": task.id,
                "title": task.title,
                "workflow": task.workflow,
                "state": task.state,
                "validator": names.get(task.validator_id or ""),
                "message": outcomes[task.id].message if task.id in outcomes else None,
            }
            for task in failed_tasks[:_MAX_FAILED_TASKS]
        ],
        "failed_task_count": len(failed_tasks),
    }
