"""Every state change of a project build. The router (a person's action) and the driver (each tick, Task 2) call
these; neither changes a build's status any other way.

Each function works in the caller's session: it changes the build, flushes, and never commits. What must happen
AFTER the commit (hand a task to the worker, cancel a run or a task) comes back as `Effects`; the caller commits,
then calls `apply_effects`. A function refuses with `BuildError` (409 state conflict, 422 bad input, 404 no such
milestone). Every write bumps `ProjectBuild.version` (SQLAlchemy's version counter), so a write based on a stale
read fails at flush (StaleDataError) instead of losing someone else's change."""

import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select

from .. import tiers
from ..config import settings
from ..constants import Status
from ..gates import runlog, spec
from ..models import Agent, ProjectBuild, Task, Workflow
from ..task_service import build_task
from . import (
    BUDGET_MAX,
    CANCELLED,
    COMPLETED,
    CONTINUABLE,
    CUSTOM_TEMPLATE,
    DEFAULT_STOP_MODE,
    DEFAULT_TEMPLATE,
    FAILED,
    FINAL_READY,
    FINAL_REVIEW,
    FINISHED,
    M_FAILED,
    M_PENDING,
    M_RUNNING,
    M_SKIPPED,
    MAX_GOAL,
    MAX_MILESTONES,
    MAX_TITLE,
    MAX_TOTAL_MILESTONES,
    PAUSED,
    PLAN_READY,
    PLANNING,
    RUNNING,
    STOP_MODES,
    TEMPLATES,
    W_CREATOR_LOST,
    W_LIMIT,
    W_MILESTONE_FAILED,
    W_PLAN_UNREADABLE,
    WAITING,
)
from .plan import clean_milestone, clean_test_command, plan_prompt
from .setup import ensure_agents, make_build_workflow, pin_agents

log = logging.getLogger(__name__)

STALE = "changed by someone else — reload"


class BuildError(Exception):
    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def _conflict(detail: str) -> BuildError:
    return BuildError(409, detail)


def _invalid(detail: str) -> BuildError:
    return BuildError(422, detail)


@dataclass
class Effects:
    """What to do after the commit: tasks to hand to the worker (id, priority, created_at, status), workflow runs to
    cancel, tasks to cancel, workflow runs to pause / resume as a person ((run id, user))."""

    submit: list = field(default_factory=list)
    cancel_runs: list = field(default_factory=list)
    cancel_tasks: list = field(default_factory=list)
    pause_runs: list[tuple[str, object]] = field(default_factory=list)
    resume_runs: list[tuple[str, object]] = field(default_factory=list)

    def __iadd__(self, other: "Effects") -> "Effects":
        self.submit += other.submit
        self.cancel_runs += other.cancel_runs
        self.cancel_tasks += other.cancel_tasks
        self.pause_runs += other.pause_runs
        self.resume_runs += other.resume_runs
        return self


async def apply_effects(fx: "Effects | None", worker, runner) -> None:
    """After the commit: submit new tasks (never one awaiting a person's approval), cancel runs and tasks, pause and
    resume runs (a run already paused, not paused or finished meanwhile is left as it is)."""
    if not fx:
        return
    for tid, prio, created, status in fx.submit:
        if status != Status.AWAITING_APPROVAL:
            await worker.submit(tid, prio, created)
    for rid in fx.cancel_runs:
        try:
            await runner.cancel_run(rid)
        except Exception:  # noqa: BLE001 - the build is already cancelled; a run that will not stop is logged
            log.warning("build: cancelling run %s failed", rid, exc_info=True)
    for tid in fx.cancel_tasks:
        try:
            await worker.cancel(tid)
        except Exception:  # noqa: BLE001
            log.warning("build: cancelling task %s failed", tid, exc_info=True)
    for rid, user in fx.pause_runs:
        try:
            await runner.pause_run(rid, user)
        except (ValueError, LookupError) as e:
            log.info("build: run %s not paused: %s", rid, e)
    for rid, user in fx.resume_runs:
        try:
            await runner.resume_run(rid, user)
        except (ValueError, LookupError) as e:
            log.info("build: run %s not resumed: %s", rid, e)


# ---- small helpers -----------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return _now().isoformat()


def user_name(user) -> str:
    for attr in ("name", "email"):
        v = getattr(user, attr, None)
        if v:
            return str(v)
    return "someone"


def add_log(build, text: str) -> None:
    """A line in the build's log (newest 200), like a run's."""
    runlog.append(build, text)


def set_waiting(build, kind: str, reason: str) -> None:
    """The build waits for a person: `kind` (app.builds.W_*) picks the answers, `reason` is the plain sentence.
    The status to go back to is kept (a build already waiting keeps its first one)."""
    if build.status != WAITING:
        build.resume_status = build.status
    build.status = WAITING
    build.waiting_kind = kind
    build.waiting_reason = reason
    add_log(build, f"Waiting: {reason}")


def _clear_waiting(build, back: str | None = None) -> None:
    build.status = back or build.resume_status or RUNNING
    build.waiting_kind = None
    build.waiting_reason = None
    build.resume_status = None


def check_version(build, version) -> None:
    if version is None or version != build.version:
        raise _conflict(STALE)


def _need(build, *statuses: str, what: str) -> None:
    if build.status not in statuses:
        raise _conflict(f"The build is {build.status.replace('_', ' ')}, so it cannot {what}")


def _need_open(build, what: str) -> None:
    if build.status in FINISHED:
        raise _conflict(f"The build is {build.status}, so it cannot {what}")


def new_milestone(fields: dict) -> dict:
    return {"key": uuid.uuid4().hex[:8], **fields, "status": M_PENDING, "run_id": None, "summary": None,
            "started_at": None, "finished_at": None, "spent_usd": 0.0, "tries": []}


def _check_title(title) -> str:
    if not isinstance(title, str) or not title.strip():
        raise _invalid("The title cannot be empty")
    title = title.strip()
    if len(title) > MAX_TITLE:
        raise _invalid("The title can be at most 120 characters")
    return title


def _check_goal(goal) -> str:
    if not isinstance(goal, str) or not goal.strip():
        raise _invalid("Describe the idea")
    goal = goal.strip()
    if len(goal) > MAX_GOAL:
        raise _invalid("The idea can be at most 20,000 characters")
    return goal


def _check_stop_mode(mode) -> str:
    if mode not in STOP_MODES:
        raise _invalid("Stop for me must be one of: " + ", ".join(STOP_MODES))
    return mode


def _check_budget(budget):
    if budget is None:
        return None
    if isinstance(budget, bool) or not isinstance(budget, (int, float)) or not 0 < budget <= BUDGET_MAX:
        raise _invalid("The spending limit must be more than 0 and at most 10000 dollars")
    return float(budget)


def _check_test_command(cmd) -> str:
    try:
        return clean_test_command(cmd)
    except ValueError as e:
        raise _invalid(str(e)) from None


def _clean(items, where: str = "Milestone") -> list[tuple[str | None, dict]]:
    """[(key or None, {title, goal, done_when})] from a person's list; 422 with a plain reason."""
    if not isinstance(items, list):
        raise _invalid("milestones must be a list")
    out, seen = [], set()
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise _invalid(f"{where} {i + 1} must be an object with title, goal and done_when")
        key = item.get("key")
        if key is not None and (not isinstance(key, str) or key in seen):
            raise _invalid(f"{where} {i + 1}: the key is repeated or not text")
        if key:
            seen.add(key)
        try:
            fields = clean_milestone({k: v for k, v in item.items() if k != "key"}, f"{where} {i + 1}")
        except ValueError as e:
            raise _invalid(str(e)) from None
        out.append((key or None, fields))
    return out


def _replace_pending(build, items) -> list[dict]:
    """The build's milestones with every pending one replaced by `items` (in that order, after the ones that have
    started or are skipped). An item with a key edits that pending milestone; without one it is new; a pending
    milestone left out is removed. A key of a milestone that has started (or is gone) is a 409."""
    cleaned = _clean(items)
    current = list(build.milestones or [])
    by_key = {m.get("key"): m for m in current}
    kept = [m for m in current if m.get("status") != M_PENDING]
    pending = []
    for key, fields in cleaned:
        if key is None:
            pending.append(new_milestone(fields))
            continue
        old = by_key.get(key)
        if old is None:
            raise _conflict(f"A milestone you edited is no longer in the build — {STALE}")
        if old.get("status") != M_PENDING:
            raise _conflict(f"Milestone \"{old.get('title')}\" has already started, so it cannot be changed")
        pending.append({**old, **fields})
    out = kept + pending
    if len(out) > MAX_TOTAL_MILESTONES:
        raise _invalid(f"A build has at most {MAX_TOTAL_MILESTONES} milestones")
    if not out:
        raise _invalid("A build needs at least one milestone")
    return out


def _set_milestones(build, milestones: list[dict]) -> None:
    """Replace the list, keeping `current` on the same milestone."""
    old = list(build.milestones or [])
    key = old[build.current].get("key") if 0 <= build.current < len(old) else None
    build.milestones = milestones
    if key is not None:
        idx = next((i for i, m in enumerate(milestones) if m.get("key") == key), None)
        build.current = -1 if idx is None else idx


def _find(build, key: str) -> tuple[int, dict]:
    for i, m in enumerate(build.milestones or []):
        if m.get("key") == key:
            return i, m
    raise BuildError(404, "Milestone not found")


def _put(build, i: int, m: dict) -> None:
    ms = list(build.milestones or [])
    ms[i] = m
    build.milestones = ms  # a new list, so the change is seen


def _folder_empty(directory: str | None) -> bool:
    """Nothing in the project folder but a .git folder (or no folder yet)."""
    try:
        names = os.listdir(directory or "")
    except OSError:
        return True
    return not [n for n in names if n not in (".git", ".DS_Store")]


def _left(build) -> float | None:
    if build.budget_usd is None:
        return None
    return max(0.0, build.budget_usd - (build.spent_usd or 0.0))


NO_INPUT = "This workflow never uses the run input ({{input}}), so a milestone's text would never reach it."
NOT_YOURS = "This workflow uses agents from a project you do not work on, so it cannot run in your build."


async def may_use(s, user, project_id: str, stages) -> bool:
    """Whether `user` may have a build on `project_id` run `stages` (a saved workflow's copy): what running that
    workflow needs, a contributor role on every project its agents belong to (checks run on the build's own
    project). An admin works on every project."""
    from ..access import project_role
    from ..auth import Principal
    from ..routers.workflows import stage_projects

    if user is None:
        return False
    agent_steps = [st for st in stages or [] if spec.stage_kind(st) == "agent"]
    for pid in set(await stage_projects(s, agent_steps)) - {project_id}:
        if await project_role(s, Principal(user), pid) not in ("contributor", "maintainer"):
            return False
    return True


async def build_may_use(s, user, build) -> bool:
    """may_use for a build: always true for a built-in build (its agents are on the build's project)."""
    if build.template != CUSTOM_TEMPLATE:
        return True
    return await may_use(s, user, build.project_id, build.source_stages)


async def _saved_workflow(s, workflow_id) -> Workflow:
    """A saved workflow (never a build's hidden row); 404 "Workflow not found" otherwise."""
    wf = await s.get(Workflow, workflow_id) if isinstance(workflow_id, str) and workflow_id else None
    if wf is None or wf.build_id is not None:
        raise BuildError(404, "Workflow not found")
    return wf


async def _source_description(s, build) -> str | None:
    """The description of the saved workflow a build was started from, while it still exists (for the planning
    prompt); None for a built-in build."""
    if build.template != CUSTOM_TEMPLATE or not build.source_workflow_id:
        return None
    wf = await s.get(Workflow, build.source_workflow_id)
    return wf.description if wf is not None and wf.build_id is None else None


async def _start_planning(s, build, user) -> Effects:
    """A new read-only planning task (the project's Planner) for the build."""
    agents = await ensure_agents(s, build.project_id, build.template, user)
    planner: Agent = agents["Planner"]
    cap = planner.max_budget_usd if planner.max_budget_usd is not None else settings.default_task_budget_usd
    left = _left(build)
    if left is not None:
        if left < 0.01:
            raise _conflict("The spending limit is reached; raise it first")
        cap = left if cap is None else min(cap, left)
    task = await build_task(
        s,
        prompt=plan_prompt(build, await _source_description(s, build)),
        title=f"[Build] Plan: {build.title}"[:200],
        project_id=build.project_id,
        model=await tiers.agent_model(s, planner),
        max_turns=planner.max_turns,
        max_budget_usd=cap,
        priority=planner.priority,
        tags=(planner.tags or []) + ["build"],
        agent_id=planner.id,
        system_prompt=planner.system_prompt or None,
        requires_approval=False,  # the critical-risk gate still applies to the idea text (risk_text)
        allow_remote=False,
        read_only=True,  # tool-enforced: no file edits, commits or pushes
        created_by=build.created_by,
        risk_text=build.goal,  # the fixed prompt's own "do not change" words never gate it
    )
    build.plan_task_id = task.id
    build.past_task_ids = list(build.past_task_ids or []) + [task.id]  # spec ruling 10
    return Effects(submit=[(task.id, task.priority, task.created_at, task.status)])


# ---- actions -------------------------------------------------------------------


async def start_build(s, user, project, *, title: str, goal: str, template: str = DEFAULT_TEMPLATE,
                      stop_mode: str = DEFAULT_STOP_MODE, budget_usd: float | None = None,
                      workflow_id: str | None = None) -> tuple[ProjectBuild, Effects]:
    """A new build on `project` acting as `user`: the project's agents, the hidden workflow (no test step until a
    test command is approved) and the planning task. Status planning. With `workflow_id` the build runs a copy of
    that saved workflow (template "custom"; `template` is ignored): 404 when it is not a saved workflow, 400 when
    no agent step uses {{input}} or its steps do not validate."""
    title, goal = _check_title(title), _check_goal(goal)
    source = pinned = None
    if workflow_id is not None:
        source = await _saved_workflow(s, workflow_id)
        if not spec.uses_input(source.stages):
            raise BuildError(400, NO_INPUT)
        try:
            pinned = await pin_agents(s, source.stages, project.id)
        except ValueError as e:
            raise BuildError(400, str(e)) from None
        if not await may_use(s, user, project.id, pinned):
            raise BuildError(403, NOT_YOURS)
        template = CUSTOM_TEMPLATE
    elif template not in TEMPLATES:
        raise _invalid("The workflow must be one of: " + ", ".join(TEMPLATES))
    stop_mode = _check_stop_mode(stop_mode)
    budget_usd = _check_budget(budget_usd)
    if getattr(project, "archived", False):
        raise _conflict("The project is archived")
    build = ProjectBuild(
        project_id=project.id, created_by=user.id, title=title, goal=goal, status=PLANNING, stop_mode=stop_mode,
        template=template, test_command="", started_empty=_folder_empty(project.directory), budget_usd=budget_usd,
        spent_usd=0.0, milestones=[], current=-1, log=[],
    )
    if source is not None:
        build.source_workflow_id = source.id
        build.source_name = source.name
        build.source_stages = pinned
        build.source_budget_usd = source.budget_usd
    s.add(build)
    await s.flush()
    await ensure_agents(s, project.id, template, user)
    try:
        await make_build_workflow(s, build, include_tests=False)
    except ValueError as e:
        if source is None:
            raise
        raise BuildError(400, str(e)) from None
    fx = await _start_planning(s, build, user)
    add_log(build, f"Started by {user_name(user)}; planning")
    await s.flush()
    return build, fx


async def replan(s, build, user) -> Effects:
    """Plan again: a new planning task; the old plan is dropped."""
    ok = build.status in (PLAN_READY, FAILED) or (build.status == WAITING and build.waiting_kind == W_PLAN_UNREADABLE)
    if not ok:
        raise _conflict(f"The build is {build.status.replace('_', ' ')}, so it cannot be planned again")
    _clear_waiting(build, PLANNING)
    build.milestones, build.current, build.plan_raw, build.finished_at = [], -1, None, None
    fx = await _start_planning(s, build, user)
    add_log(build, f"{user_name(user)} asked for a new plan")
    await s.flush()
    return fx


async def approve_plan(s, build, user, version, milestones: list | None = None,
                       test_command: str | None = None) -> Effects:
    """Approve the plan as written or edited (and the test command) → running. Also "Write the milestones
    myself" when the plan could not be read."""
    ok = build.status == PLAN_READY or (build.status == WAITING and build.waiting_kind == W_PLAN_UNREADABLE)
    if not ok:
        raise _conflict(f"The build is {build.status.replace('_', ' ')}, so there is no plan to approve")
    check_version(build, version)
    if milestones is not None:
        if not 1 <= len(milestones) <= MAX_MILESTONES:
            raise _invalid("A plan has 1 to 20 milestones")
        ms = _replace_pending(build, milestones)
    else:
        ms = list(build.milestones or [])
        if not ms:
            raise _invalid("Write at least one milestone")
    if test_command is not None:
        build.test_command = _check_test_command(test_command)
    build.milestones = [{**m, "status": M_PENDING} for m in ms]
    build.current = -1
    _clear_waiting(build, RUNNING)
    await _rebuild(s, build)
    tests = f"tests: {build.test_command}" if build.test_command else "no tests are run"
    add_log(build, f"Plan approved by {user_name(user)}: {len(ms)} milestone{'s' if len(ms) != 1 else ''}, {tests}")
    await s.flush()
    return Effects()


_UNSET = object()


async def _rebuild(s, build) -> str | None:
    """Bring the hidden workflow up to date after the plan or a setting changed; 422 when its steps do not validate.
    For a build from a saved workflow a failure here never blocks the person (an agent of the copy may have been
    deleted): the problem comes back (None when they check out) and the next milestone rebuilds it and fails with
    "Milestone N could not start: …"."""
    try:
        await make_build_workflow(s, build, include_tests=True)
    except ValueError as e:
        if build.template != CUSTOM_TEMPLATE:
            raise _invalid(str(e)) from None
        return str(e)
    return None


def _stage_hint(problem: str) -> str:
    """The build log's line when an edit leaves a saved workflow's steps failing the stage check."""
    return (f"The workflow's steps no longer check out: {problem.rstrip().rstrip('.')}. "
            "The next milestone will fail to start until this is fixed.")

# Where an edit of the pending milestones takes effect: not while planning (the plan would overwrite it), not in the
# final review (Accept would complete milestones that never ran; add them with add_milestones there).
MILESTONE_EDITABLE = frozenset({PLAN_READY, RUNNING, PAUSED, WAITING})
_NO_EDIT = {
    PLANNING: "The plan is still being written, so the milestones cannot be changed yet",
    FINAL_REVIEW: "The final review is running, so the milestones cannot be changed; add milestones after it",
    FINAL_READY: "The final review is done; use Add milestones to add more",
}


async def edit_build(s, build, user, version, *, title=_UNSET, stop_mode=_UNSET, budget_usd=_UNSET,
                     test_command=_UNSET, milestones=_UNSET) -> Effects:
    """Change the title, Stop for me, the spending limit, the test command, or the pending milestones (the full new
    list of pending ones, see _replace_pending). `version` must be the one the person read (else 409)."""
    _need_open(build, "be changed")
    check_version(build, version)
    said = []
    if title is not _UNSET:
        build.title = _check_title(title)
        said.append("the title")
    if stop_mode is not _UNSET:
        build.stop_mode = _check_stop_mode(stop_mode)
        said.append(f"Stop for me ({build.stop_mode})")
    if budget_usd is not _UNSET:
        build.budget_usd = _check_budget(budget_usd)
        said.append("the spending limit" + (f" (${build.budget_usd:.2f})" if build.budget_usd is not None
                                             else " (none)"))
    if test_command is not _UNSET:
        build.test_command = _check_test_command(test_command)
        said.append("the test command")
    if milestones is not _UNSET:
        if build.status not in MILESTONE_EDITABLE:
            raise _conflict(_NO_EDIT.get(build.status, "The milestones cannot be changed now"))
        if milestones is None:
            raise _invalid("milestones must be a list")
        _set_milestones(build, _replace_pending(build, milestones))
        said.append("the milestones")
    problem = None
    if test_command is not _UNSET or title is not _UNSET:
        problem = await _rebuild(s, build)
    if said:
        add_log(build, f"{user_name(user)} changed " + ", ".join(said))
    if problem:  # the edit still goes through; the person hears now, not at the next milestone
        add_log(build, _stage_hint(problem))
    await s.flush()
    return Effects()


def _running_run_id(build) -> str | None:
    """The run of the milestone at work, if any."""
    for m in build.milestones or []:
        if m.get("status") == M_RUNNING and m.get("run_id"):
            return m["run_id"]
    return None


async def pause(s, build, user) -> Effects:
    """No new milestone starts and the current run is paused."""
    _need(build, RUNNING, what="be paused")
    build.status = PAUSED
    add_log(build, f"Paused by {user_name(user)}")
    await s.flush()
    fx = Effects()
    rid = _running_run_id(build)
    if rid:
        fx.pause_runs.append((rid, user))
    return fx


async def resume(s, build, user) -> Effects:
    """The build carries on and the hold on its current run is cleared, whoever set it."""
    _need(build, PAUSED, what="be resumed")
    build.status = RUNNING
    add_log(build, f"Resumed by {user_name(user)}")
    await s.flush()
    fx = Effects()
    rid = _running_run_id(build)
    if rid:
        fx.resume_runs.append((rid, user))
    return fx


async def cancel(s, build, user) -> Effects:
    """Stop the build: its current run and any planning or final review task still running are cancelled."""
    _need_open(build, "be cancelled")
    fx = Effects()
    ms = list(build.milestones or [])
    for i, m in enumerate(ms):
        if m.get("status") == M_RUNNING:
            if m.get("run_id"):
                fx.cancel_runs.append(m["run_id"])
            ms[i] = {**m, "status": M_FAILED, "finished_at": _iso()}
    build.milestones = ms
    for tid in (build.plan_task_id, build.final_task_id):
        if not tid:
            continue
        task = await s.get(Task, tid)
        if task is None or task.status not in Status.ACTIVE:
            continue
        if task.status == Status.AWAITING_APPROVAL:
            task.status = Status.CANCELLED  # never queued, so nothing to stop
            task.completed_at = _now()
        else:
            fx.cancel_tasks.append(tid)
    _clear_waiting(build, CANCELLED)
    build.finished_at = _now()
    add_log(build, f"Cancelled by {user_name(user)}")
    await s.flush()
    return fx


async def continue_build(s, build, user) -> Effects:
    """Carry on after "Milestone N is done" or after the spending limit was raised."""
    if build.status != WAITING or build.waiting_kind not in CONTINUABLE:
        raise _conflict("The build is not waiting for a Continue")
    if build.waiting_kind == W_LIMIT and build.budget_usd is not None and (build.spent_usd or 0) >= build.budget_usd:
        raise _conflict("The spending limit is still reached; raise it first")
    _clear_waiting(build)
    add_log(build, f"Continued by {user_name(user)}")
    await s.flush()
    return Effects()


async def retry_milestone(s, build, user, key: str, edits: dict | None = None) -> Effects:
    """Try the failed milestone again (a new run), optionally with its title/goal/done when changed first."""
    i, m = _find(build, key)
    if build.status != WAITING or build.waiting_kind != W_MILESTONE_FAILED or m.get("status") != M_FAILED:
        raise _conflict("Only a failed milestone the build is waiting on can be tried again")
    fields = {}
    if edits:
        merged = {k: m.get(k) for k in ("title", "goal", "done_when")}
        merged.update({k: v for k, v in edits.items() if k in ("title", "goal", "done_when")})
        if set(edits) - {"title", "goal", "done_when"}:
            raise _invalid("Only title, goal and done_when can be changed")
        try:
            fields = clean_milestone(merged, f"Milestone {i + 1}")
        except ValueError as e:
            raise _invalid(str(e)) from None
    tries = list(m.get("tries") or []) + ([m["run_id"]] if m.get("run_id") else [])
    _put(build, i, {**m, **fields, "status": M_PENDING, "run_id": None, "summary": None, "started_at": None,
                    "finished_at": None, "tries": tries})
    _clear_waiting(build)
    add_log(build, f"{user_name(user)} asked to try milestone {i + 1} again" + (" with changes" if fields else ""))
    await s.flush()
    return Effects()


async def skip_milestone(s, build, user, key: str) -> Effects:
    """Skip the failed milestone the build waits on (the build carries on), or a pending one."""
    i, m = _find(build, key)
    st = m.get("status")
    if st == M_FAILED and build.status == WAITING and build.waiting_kind == W_MILESTONE_FAILED:
        _clear_waiting(build)
    elif st == M_PENDING and build.status not in FINISHED:
        pass
    else:
        raise _conflict("Only a pending milestone, or the failed one the build waits on, can be skipped")
    _put(build, i, {**m, "status": M_SKIPPED, "finished_at": _iso()})
    add_log(build, f"{user_name(user)} skipped milestone {i + 1}")
    await s.flush()
    return Effects()


async def accept(s, build, user) -> Effects:
    _need(build, FINAL_READY, what="be accepted")
    build.status = COMPLETED
    build.finished_at = _now()
    add_log(build, f"Accepted by {user_name(user)}")
    await s.flush()
    return Effects()


async def add_milestones(s, build, user, milestones: list) -> Effects:
    """After the final review: more milestones (from the review's list or by hand) → running again."""
    _need(build, FINAL_READY, what="take more milestones")
    if not isinstance(milestones, list) or not 1 <= len(milestones) <= MAX_MILESTONES:
        raise _invalid("Add 1 to 20 milestones")
    added = [new_milestone(fields) for _, fields in _clean(milestones)]
    ms = list(build.milestones or []) + added
    if len(ms) > MAX_TOTAL_MILESTONES:
        raise _invalid(f"A build has at most {MAX_TOTAL_MILESTONES} milestones")
    build.milestones = ms
    if build.final_task_id:
        add_log(build, f"Final review task {build.final_task_id} done; more milestones added")
    build.final_task_id = None
    build.status = RUNNING
    add_log(build, f"{user_name(user)} added {len(added)} milestone{'s' if len(added) != 1 else ''}")
    await s.flush()
    return Effects()


async def take_over(s, build, user) -> Effects:
    """The person who started the build can no longer work on the project: `user` becomes the acting user."""
    if build.status != WAITING or build.waiting_kind != W_CREATOR_LOST:
        raise _conflict("The build does not need someone to take it over")
    if not await build_may_use(s, user, build):
        raise BuildError(403, NOT_YOURS)
    old = build.created_by
    build.created_by = user.id
    wf = (await s.execute(select(Workflow).where(Workflow.build_id == build.id))).scalars().first()
    if wf is not None:
        wf.created_by = user.id
    _clear_waiting(build)
    add_log(build, f"{user_name(user)} took over the build (it was acting as user {old})")
    await s.flush()
    return Effects()


# ---- reads ---------------------------------------------------------------------


async def build_agents(s, build) -> list[dict]:
    """The project's agents this build uses: [{role, id, name}]."""
    from .setup import template_roles

    roles = template_roles(build.template)
    rows = (await s.execute(
        select(Agent).where(Agent.project_id == build.project_id, Agent.name.in_(roles)).order_by(Agent.created_at)
    )).scalars().all()
    first: dict[str, Agent] = {}
    for a in rows:
        first.setdefault(a.name, a)
    return [{"role": r, "id": first[r].id, "name": first[r].name} for r in roles if r in first]


async def hidden_workflow_id(s, build) -> str | None:
    return (await s.execute(
        select(Workflow.id).where(Workflow.build_id == build.id).order_by(Workflow.created_at)
    )).scalars().first()


__all__ = [
    "BuildError", "Effects", "apply_effects", "STALE", "set_waiting", "add_log", "check_version", "new_milestone",
    "start_build", "replan", "approve_plan", "edit_build", "pause", "resume", "cancel", "continue_build",
    "retry_milestone", "skip_milestone", "accept", "add_milestones", "take_over", "build_agents",
    "hidden_workflow_id", "user_name",
]
