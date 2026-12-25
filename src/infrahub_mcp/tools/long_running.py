"""Tools that wait for Infrahub: a task, the checks of a proposed change, the diff of a branch.

Each of them runs as an MCP task for a client that supports it (``infrahub_mcp.mcp_tasks``).
None of them starts work that must not run twice, so an agent can call it again when the
result was lost or not ready.
"""

from typing import Annotated, Any

from fastmcp import Context, FastMCP
from infrahub_sdk.client import InfrahubClient
from infrahub_sdk.exceptions import BranchNotFoundError, GraphQLError
from infrahub_sdk.utils import is_valid_uuid
from mcp.types import ToolAnnotations
from pydantic import Field

from infrahub_mcp.branch_diff import DiffNotReadError, read_page, update_diff
from infrahub_mcp.connection import get_config
from infrahub_mcp.errors import raise_tool_error
from infrahub_mcp.infrahub_tasks import FAILED_STATES, RUNNING, follow_task, read_outcomes
from infrahub_mcp.mcp_tasks import RUNS_AS_TASK, Wait, infrahub_client
from infrahub_mcp.proposed_change_checks import (
    ChecksProgress,
    ChecksRun,
    UnknownRunError,
    follow_checks,
    read_result,
)
from infrahub_mcp.session_branch import get_default_branch, get_session_branch

mcp: FastMCP = FastMCP(name="Infrahub Long-Running Operations")

_READS_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True)
_MAX_DIFF_NODES = 200
_MAX_NAMED_TASKS = 3
_CALL_AGAIN = "Call wait_for_proposed_change_checks again with the same arguments."


@mcp.tool(tags={"tasks", "retrieve"}, annotations=_READS_ONLY, task=RUNS_AS_TASK)
async def wait_for_task(
    ctx: Context,
    task_id: Annotated[
        str,
        Field(description="ID of an Infrahub task, for example the `task_id` that run_generator returned."),
    ],
) -> dict[str, Any]:
    """Wait until an Infrahub task ends, and return its result.

    Use it after ``run_generator``, or for any task of Infrahub's task manager.
    The tool only reads: it is safe to call it again with the same ``task_id``, and
    stopping it does not stop the task in Infrahub.

    When ``finished`` is false, the task is still running and the tool stopped waiting:
    call the tool again with the same ``task_id``. Do not start the operation again.

    Parameters:
        task_id: ID of the Infrahub task.

    Returns:
        Dict with ``finished`` (bool), ``state`` (Infrahub's state of the task: ``COMPLETED``,
        ``FAILED``, ``CRASHED`` or ``CANCELLED`` once finished), ``title``, ``workflow``,
        ``branch``, ``message`` (the last message of the task, with the reason of a failure)
        and ``errors`` (the error lines of its log).
    """
    if not is_valid_uuid(task_id):
        await raise_tool_error(
            ctx, f"{task_id!r} is not an Infrahub task ID.", "Pass the `task_id` that Infrahub returned, a UUID."
        )
    async with infrahub_client(ctx) as client:
        wait = Wait(ctx)
        task = await follow_task(wait, client, task_id)
        if task is None:
            await raise_tool_error(
                ctx,
                f"Infrahub has no task with the ID {task_id}.",
                "Check the ID. The task may have been deleted, for example with its branch.",
            )
        result: dict[str, Any] = {
            "task_id": task.id,
            "finished": task.is_final,
            "state": task.state,
            "title": task.title,
            "workflow": task.workflow,
            "branch": task.branch,
        }
        if not task.is_final:
            result["message"] = "The task has not ended. Call wait_for_task again with the same task_id."
            return result
        outcome = (await read_outcomes(wait, client, {task.id: task.state})).get(task.id)
        result["message"] = outcome.message if outcome is not None else None
        result["errors"] = outcome.errors if outcome is not None else []
        return result


def _active_message(run: ChecksRun) -> str:
    # Until a task runs, its title is a random name.
    running = [f"{task.title} ({task.id})" for task in run.active if task.state == RUNNING]
    if running:
        return f"Checks are still running: {', '.join(running[:_MAX_NAMED_TASKS])}. {_CALL_AGAIN}"
    return (
        f"The checks are waiting for an Infrahub worker. {_CALL_AGAIN} If the answer stays the same for more "
        "than 30 minutes, ask the user to check that Infrahub's workers run and to view the waiting tasks in "
        "the list of all tasks in Infrahub, and start all the checks again only if the user agrees."
    )


def _unfinished_message(progress: ChecksProgress) -> str:
    if progress.finished:
        return f"The checks have ended, but Infrahub did not return their result in time. {_CALL_AGAIN}"
    state = progress.proposed_change.state
    if progress.can_miss_tasks and not progress.run.active:
        return (
            "Infrahub has too many recent tasks for this tool to find all those of these checks, so their result is "
            f"not known. This is not a success. {_CALL_AGAIN} If the answer stays the same, ask the user to view "
            "the checks of the proposed change in Infrahub."
        )
    if state != "open":
        return f"The proposed change is {state}, so its checks were not followed to the end."
    if progress.run.active:
        return _active_message(progress.run)
    if not progress.run.tasks:
        return (
            "Infrahub shows no task of these checks. It has not started them yet, it is still computing the diff of "
            "the branch, which can take several minutes when its workers are busy, or it has deleted the tasks of an "
            f"old run. This is not a success. {_CALL_AGAIN} If the answer stays the same for more than 30 minutes, "
            "ask the user to view the checks of the proposed change in Infrahub, and start all the checks again "
            "only if the user agrees."
        )
    return (
        "Infrahub shows no running check, but it has not reported all the checks of the proposed change: "
        "they are waiting for a worker, they stopped before the end, or someone started only some of them again. "
        f"This is not a success. {_CALL_AGAIN} If the answer stays the same for more than 10 minutes, "
        "start all the checks again, or ask the user to view the tasks of the proposed change in Infrahub."
    )


@mcp.tool(tags={"branches", "tasks", "retrieve"}, annotations=_READS_ONLY, task=RUNS_AS_TASK)
async def wait_for_proposed_change_checks(
    ctx: Context,
    proposed_change_id: Annotated[
        str, Field(description="ID of the proposed change, for example the `id` that propose_changes returned.")
    ],
    previous_run_id: Annotated[
        str | None,
        Field(
            default=None,
            description=(
                "The `run_id` of a result you already have. Pass it after the checks were started again, "
                "to wait for the new run instead of getting the previous result."
            ),
        ),
    ] = None,
) -> dict[str, Any]:
    """Wait until Infrahub has run the checks (CI/CD pipeline) of a proposed change, and return the result.

    Infrahub starts the checks when the proposed change is created: data integrity,
    schema integrity, generators, artifacts, repository checks and user-defined checks.
    The generators can change nodes on the source branch: call ``get_branch_diff`` again
    after the checks to report the final changes.

    Use this tool after ``propose_changes`` to tell the user whether the checks passed,
    and why they failed. The tool only reads: it is safe to call it again, and stopping
    it does not stop the checks.

    When ``finished`` is false, ``result`` is null: the checks did **not** pass, their
    result is not known yet. Read ``message`` for what to do.

    When ``finished`` is true, ``result`` is one of:

    - ``passed``: every check succeeded.
    - ``failed``: at least one check failed. ``failures`` gives the reasons, and
      ``failed_tasks`` those of the checks that stopped before their end.
    - ``error``: Infrahub could not run all the checks, so ``failures`` can be incomplete.
      Read ``failed_tasks``, tell the user, and do not present the proposed change as ready.

    When the checks passed, tell the user that the proposed change is ready for review. Do
    not merge it: a human reviews it and merges it in Infrahub.

    Infrahub does not run the checks again when nodes change on the source branch. After
    a fix, start them with ``mutate_graphql``, then call this tool with ``previous_run_id``:
    ``mutation { CoreProposedChangeRunCheck(data: {id: "<proposed change id>", check_type: ALL}) { ok } }``

    Parameters:
        proposed_change_id: ID of the proposed change.
        previous_run_id: ``run_id`` of the run whose result must not be returned again.

    Returns:
        Dict with ``finished`` (bool), ``result`` (null when not finished), ``validators``,
        ``failures`` (check and reason, without the data conflicts that someone resolved),
        ``failed_tasks`` (Infrahub tasks that failed, with their workflow, their state and the
        reason, which is null for a task that ended before it started),
        ``run_id`` (null when not finished), ``started_at``, and the title, state and source
        branch of the proposed change.
    """
    if not is_valid_uuid(proposed_change_id):
        await raise_tool_error(
            ctx,
            f"{proposed_change_id!r} is not the ID of a proposed change.",
            "Pass the `id` that propose_changes returned, or find it with get_nodes(kind='CoreProposedChange').",
        )
    async with infrahub_client(ctx) as client:
        wait = Wait(ctx)
        try:
            if previous_run_id is not None and not is_valid_uuid(previous_run_id):
                raise UnknownRunError(previous_run_id)
            progress = await follow_checks(wait, client, proposed_change_id, previous_run_id)
        except UnknownRunError:
            await raise_tool_error(
                ctx,
                f"The proposed change has no run of the checks with the ID {previous_run_id!r}.",
                "Pass the `run_id` that this tool returned, or omit `previous_run_id` to get the most recent run.",
            )
        if progress is None:
            await raise_tool_error(
                ctx,
                f"Infrahub has no proposed change with the ID {proposed_change_id}.",
                "Find the proposed change with get_nodes(kind='CoreProposedChange').",
            )
        details = await read_result(wait, client, progress)

    finished = progress.finished and details is not None
    started_at = progress.run.started_at
    result: dict[str, Any] = {
        "proposed_change_id": progress.proposed_change.id,
        "title": progress.proposed_change.title,
        "state": progress.proposed_change.state,
        "source_branch": progress.proposed_change.source_branch,
        # The last task of a run is known only when the run is finished.
        "run_id": progress.run.id if finished else None,
        "started_at": started_at.isoformat() if started_at is not None else None,
        "finished": finished,
        "result": None,
        "validators": [],
        "failures": [],
        "failure_count": 0,
        "failed_tasks": [],
        "failed_task_count": 0,
    }
    if details is not None:
        result |= details
    if not finished:
        result["message"] = _unfinished_message(progress)
    return result


async def _refresh_diff(ctx: Context, wait: Wait, client: InfrahubClient, branch: str) -> str | None:
    """Update the diff of ``branch``, and return the ID of the task that computes it if it is still running."""
    task = await update_diff(wait, client, branch)
    if task is None:
        return None
    if task.state in FAILED_STATES:
        outcome = (await read_outcomes(wait, client, {task.id: task.state})).get(task.id)
        reason = outcome.message if outcome is not None else None
        await raise_tool_error(
            ctx,
            f"Infrahub could not compute the diff of branch {branch!r}: {reason or task.state}",
            "Call the tool with refresh=false to read the last diff that Infrahub computed.",
        )
    return None if task.is_final else task.id


@mcp.tool(tags={"branches", "retrieve"}, annotations=_READS_ONLY, task=RUNS_AS_TASK)
async def get_branch_diff(
    ctx: Context,
    branch: Annotated[
        str | None,
        Field(default=None, description="Branch to compare with the default branch. Defaults to your session branch."),
    ] = None,
    limit: Annotated[
        int, Field(default=50, ge=1, le=_MAX_DIFF_NODES, description="Maximum number of changed nodes to return.")
    ] = 50,
    offset: Annotated[
        int, Field(default=0, ge=0, description="Number of changed nodes to skip: the `next_offset` of the last page.")
    ] = 0,
    refresh: Annotated[
        bool,
        Field(
            default=True,
            description=(
                "Compute the changes made since the last diff before reading it. Set to false to read the diff "
                "that Infrahub already has. Applies to the first page only."
            ),
        ),
    ] = True,
) -> dict[str, Any]:
    """List the nodes that were added, updated or removed on a branch, compared with the default branch.

    Use it before ``propose_changes`` to review what changed on the session branch and to
    describe it in the proposed change, or to answer "what did you change so far?". The
    diff includes the changes made by generators and by other people on the branch. It does
    not contain the nodes of branch-agnostic kinds, because they change on every branch at once.

    The tool changes no node. It asks Infrahub to compute the diff first, except on a
    read-only server, which returns the diff that Infrahub already has.

    Parameters:
        branch: Branch to compare. Defaults to the session branch.
        limit: Maximum number of changed nodes. A page can be shorter when the changes are long.
        offset: Number of changed nodes to skip.
        refresh: Whether to compute the latest changes first.

    Returns:
        Dict with ``branch``, ``finished`` (false when Infrahub has not computed or returned the
        diff in time: read ``message``), ``summary`` (number of nodes added, updated and removed, number of
        conflicts, ``computed_at``, and ``up_to_date``: whether it has every change of the
        branch), ``nodes`` (each with ``id``, ``kind``, ``label``, ``action``, changed
        ``attributes`` as old and new value, changed ``relationships``, and ``omitted_peers``:
        for a relationship with more than 50 changed peers, the number of peers that are not
        listed) and ``next_offset`` (null on the last page).
    """
    async with infrahub_client(ctx) as client:
        wait = Wait(ctx)
        branch = branch or get_session_branch(ctx)
        if branch is None:
            await raise_tool_error(
                ctx,
                "This session has no session branch.",
                "If you have already changed nodes, pass the name of the branch that contains the changes as `branch`: "
                "the MCP server does not keep the session branch after a restart. infrahub://branches lists the "
                "branches.",
            )
        if branch == await wait.until_stopping(get_default_branch(ctx)):
            await raise_tool_error(
                ctx,
                f"{branch!r} is the default branch: there is no other branch to compare it with.",
                "Pass a branch other than the default branch.",
            )
        try:
            if refresh and offset == 0 and not get_config(ctx).read_only:
                running_task_id = await _refresh_diff(ctx, wait, client, branch)
                if running_task_id is not None:
                    return {
                        "branch": branch,
                        "finished": False,
                        "task_id": running_task_id,
                        "message": (
                            "Infrahub is still computing the diff. Call wait_for_task with this task_id, "
                            "then get_branch_diff with refresh=false."
                        ),
                    }
            page = await read_page(wait, client, branch, limit, offset)
        except DiffNotReadError:
            return {
                "branch": branch,
                "finished": False,
                "message": (
                    "Infrahub did not return the diff in time: it is overloaded, or it is computing this diff for "
                    "another caller. "
                    "Call get_branch_diff again with refresh=false and the same offset."
                ),
            }
        except BranchNotFoundError as exc:
            await raise_tool_error(ctx, exc, "Read infrahub://branches for the names of the branches.")
        except GraphQLError as exc:
            await raise_tool_error(ctx, exc, "Check that the branch still exists and that you can read it.")

    if page is None:
        return {
            "branch": branch,
            "finished": True,
            "summary": None,
            "nodes": [],
            "next_offset": None,
            "message": (
                "There is no changed node after this offset."
                if offset
                else "Infrahub has not computed a diff for this branch, so its changes are not known."
            ),
        }
    result: dict[str, Any] = {
        "branch": branch,
        "finished": True,
        "summary": page.summary,
        "nodes": page.nodes,
        "next_offset": page.next_offset,
    }
    if not page.summary["up_to_date"]:
        result["message"] = "The branch changed after this diff was computed, so the latest changes are missing."
    return result
