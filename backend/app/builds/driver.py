"""The project build driver (phase 9a, spec "How it runs" and rulings 3-7): the workflow runner's tick calls
`tick_builds(runner)`, which advances every open build one step under its own lock (`build:<id>` in the runner's
lock map):

- planning: the planning task finished → the plan is read (plan_ready) or the build waits ("could not be read");
- running: the running milestone's run is watched (done → summary and spend; failed → the build waits); in `ends` /
  `milestone` mode an approval step its run reached is approved as the build's acting user; then the next pending
  milestone starts as a run of the build's hidden workflow, or the final review starts when none is left;
- final_review: the review task finished → final_ready.

A paused or waiting build still has its running milestone watched (the run keeps going), but nothing new starts.
Every tick checks the acting user can still work on the project, and the spending limit.

Restart-safe: a milestone's run is created in the same commit that writes its `run_id`, so a tick after a restart
sees the milestone running and never starts a second run. A person's edit racing a tick fails the tick's commit
(StaleDataError, the build's version counter): the tick is dropped and the next one starts from the new state."""

import logging
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.orm.exc import StaleDataError

from .. import tiers
from ..access import project_role
from ..auth import Principal
from ..config import settings
from ..constants import Status
from ..database import SessionLocal
from ..gates.spec import stage_kind
from ..models import ActionApproval, Agent, ProjectBuild, Task, User, Workflow, WorkflowRun
from ..task_service import build_task
from ..workflow_templates import extract_json_block
from . import (
    BUILD_APPROVES,
    FINAL_READY,
    FINAL_REVIEW,
    FAILED,
    FINISHED,
    M_DONE,
    M_FAILED,
    M_PENDING,
    M_RUNNING,
    M_SKIPPED,
    MAX_PLAN_RAW,
    MAX_SUMMARY,
    PAUSED,
    PLAN_READY,
    PLANNING,
    RUNNING,
    STOP_MILESTONE,
    W_CREATOR_LOST,
    W_LIMIT,
    W_MILESTONE_DONE,
    W_MILESTONE_FAILED,
    W_PLAN_UNREADABLE,
    WAITING,
)
from .plan import UNREADABLE, clean_milestone, milestone_input, parse_plan
from .service import Effects, add_log, apply_effects, new_milestone, set_waiting, user_name
from .setup import ensure_agents, make_build_workflow

log = logging.getLogger(__name__)

# Builds the driver looks at each tick. Paused and waiting ones only have their running milestone watched.
WATCHED = (PLANNING, RUNNING, PAUSED, WAITING, FINAL_REVIEW)
# The only statuses in which the build answers its runs' approval steps (never while it waits for a person, for any
# reason: the limit, the acting user, a failed milestone).
ANSWERS = frozenset({RUNNING, PAUSED})
# Statuses in which the build waits for a person: the spend is stored when the driver moves a build into one
# (spec ruling 11; otherwise it is worked out when read).
_PERSON_WAITS = frozenset({WAITING, PLAN_READY, FINAL_READY, FAILED})
# Where the acting user must still be able to work for the build to go on (paused: only while a run is at work).
ACTING = frozenset({PLANNING, RUNNING, PAUSED, FINAL_REVIEW})

CREATOR_LOST = "The person who started this build can no longer work on this project"
# The same wait when the role lost is on a project one of a saved workflow's agents belongs to (not the build's own).
AGENTS_LOST = ("The person who started this build can no longer use the agents this build's workflow needs (they "
               "need a contributor role on every project those agents belong to)")
LIMIT_REACHED = "The spending limit is reached"
BUDGET_MIN = 0.01  # below this remainder nothing new starts (the runner's rule)
THROUGH = "(through the project build)"

_RUN_ACTIVE = ("pending", "running", "paused")


def lock_key(build_id: str) -> str:
    return f"build:{build_id}"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return _now().isoformat()


# ---- reads ---------------------------------------------------------------------


async def _task_cost(s, task_id: str | None) -> float:
    if not task_id:
        return 0.0
    v = (await s.execute(select(Task.total_cost_usd).where(Task.id == task_id))).scalar()
    return float(v or 0.0)


async def _runs_cost(s, run_ids: list[str]) -> dict[str, float]:
    if not run_ids:
        return {}
    rows = (await s.execute(
        select(Task.workflow_run_id, func.coalesce(func.sum(Task.total_cost_usd), 0.0))
        .where(Task.workflow_run_id.in_(run_ids)).group_by(Task.workflow_run_id)
    )).all()
    return {rid: float(v or 0.0) for rid, v in rows}


def _milestone_runs(m: dict) -> list[str]:
    return [x for x in list(m.get("tries") or []) + [m.get("run_id")] if x]


async def build_spent(s, build) -> float:
    """What the build has spent, worked out live (spec rulings 6 and 10): every planning and final review task it
    ever started, and every run of every milestone (earlier tries included; the runner's own sum of task costs)."""
    ids = [rid for m in build.milestones or [] for rid in _milestone_runs(m)]
    runs = await _runs_cost(s, ids)
    total = sum(runs.get(rid, 0.0) for rid in ids)
    tasks = {t for t in [*(build.past_task_ids or []), build.plan_task_id, build.final_task_id] if t}
    if tasks:
        v = (await s.execute(select(func.coalesce(func.sum(Task.total_cost_usd), 0.0))
                             .where(Task.id.in_(tasks)))).scalar()
        total += float(v or 0.0)
    return round(total, 6)


async def live_spend(s, build) -> tuple[float, dict[str, float]]:
    """(the build's spend, {key: spend} of each running milestone), worked out now for a reader (ruling 11: the
    stored values are only written when the build finishes or waits)."""
    total = await build_spent(s, build)
    running = {m["key"]: m["run_id"] for m in build.milestones or [] if m.get("status") == M_RUNNING
               and m.get("run_id")}
    costs = await _runs_cost(s, list(running.values()))
    return total, {k: round(costs.get(rid, 0.0), 6) for k, rid in running.items()}


async def _actor(s, build) -> tuple[User | None, str]:
    """(the acting user, None's reason): the user when they are active and still at least contributor on the
    project, else None and CREATOR_LOST. A build from a saved workflow also needs them to work on every project its
    agents belong to (as at Start), else None and AGENTS_LOST."""
    from .service import build_may_use

    user = await s.get(User, build.created_by) if build.created_by else None
    if user is None or not user.active:
        return None, CREATOR_LOST
    if await project_role(s, Principal(user), build.project_id) is None:
        return None, CREATOR_LOST
    if not await build_may_use(s, user, build):
        return None, AGENTS_LOST
    return user, CREATOR_LOST


def _left(build, spent: float) -> float | None:
    if build.budget_usd is None:
        return None
    return round(float(build.budget_usd) - spent, 6)


def _over_limit(build, spent: float) -> bool:
    left = _left(build, spent)
    return left is not None and left < BUDGET_MIN


def _cap(own: float | None, left: float | None) -> float | None:
    if left is None:
        return own
    return left if own is None else min(own, left)


def _index(build, status: str) -> int | None:
    return next((i for i, m in enumerate(build.milestones or []) if m.get("status") == status), None)


def _put(build, i: int, m: dict) -> None:
    ms = list(build.milestones or [])
    ms[i] = m
    build.milestones = ms


PLAN_READY_WORDS = "The plan is ready — read it and approve it"
FINAL_READY_WORDS = "The final review is done — accept the build or add milestones"
STEP_NEEDS_YOU = "A step needs you"


def person_reason(build, needs: int = 0) -> str | None:
    """Why the build waits for a person, in plain words; None when it does not."""
    if build.status == WAITING:
        return build.waiting_reason or "The build is waiting for you"
    if build.status == PLAN_READY:
        return PLAN_READY_WORDS
    if build.status == FINAL_READY:
        return FINAL_READY_WORDS
    if build.status in (RUNNING, PAUSED) and needs:
        return STEP_NEEDS_YOU
    return None


def review_suggestions(text: str | None) -> list[dict]:
    """The milestones the final review says are missing ({title, goal, done_when} each), from its one ```json
    block; [] when there is none or it cannot be read (a person then writes them by hand)."""
    try:
        data = extract_json_block(text or "")
    except ValueError:
        return []
    items = data.get("milestones") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    out = []
    for i, item in enumerate(items[:20]):
        try:
            out.append(clean_milestone({k: item.get(k) for k in ("title", "goal", "done_when")}
                                       if isinstance(item, dict) else item, f"Milestone {i + 1}"))
        except ValueError:
            continue
    return out


def final_prompt(build) -> str:
    """The final review task's prompt (Reviewer, read-only)."""
    lines = []
    for n, m in enumerate(build.milestones or [], start=1):
        st = m.get("status")
        tag = " (skipped)" if st == M_SKIPPED else "" if st == M_DONE else f" ({st})"
        lines.append(f"{n}. {m.get('title')}{tag}\n   Done when: {m.get('done_when') or 'the goal is met'}")
    return (
        "Review a whole project against the idea it was built from. Do not change any files: read the project "
        "folder, run nothing that changes it, and answer in your reply only.\n\n"
        f"The idea:\n{build.goal}\n\n"
        "It was built as these milestones; check each \"done when\" against the project as it is now:\n"
        + "\n".join(lines) + "\n\n"
        "Say plainly what works, what does not, and what is missing to meet the idea.\n"
        "End your answer with exactly one fenced ```json block listing the work still missing as milestones "
        "(an empty list when nothing is missing), shaped like this:\n"
        "```json\n"
        "{\"milestones\": [{\"title\": \"...\", \"goal\": \"...\", \"done_when\": \"...\"}]}\n"
        "```"
    )


async def needs_you(s, build) -> list[dict]:
    """What in the build waits for a person and that the build never answers itself (spec ruling 3), so the build
    page can say "A step needs you" and link to it: [{kind, run_id, stage_index, task_id, text}].
    kind: approval_step (an approval step the build does not answer: every_approval mode, or the acting user lost
    access), task_approval (a task waiting for approval), allow (a check waiting for "Allow and run"), run_limit
    (the milestone run is held by its own spending limit, fixed at its start: raise it on the run). Nothing of the
    run is listed while a person has paused it: the build page shows that hold instead (run_hold)."""
    out: list[dict] = []
    if build.status in FINISHED:
        return out
    own: dict[str, tuple] = {}  # task id -> (run id, stage index) of the build's tasks still at work
    for tid in (build.plan_task_id, build.final_task_id):
        task = await s.get(Task, tid) if tid else None
        if task is not None and task.status == Status.AWAITING_APPROVAL:
            out.append({"kind": "task_approval", "run_id": None, "stage_index": None, "task_id": task.id,
                        "text": task.title})
        if task is not None and task.status in Status.ACTIVE:
            own[task.id] = (None, None)
    i = _index(build, M_RUNNING)
    run_id = build.milestones[i].get("run_id") if i is not None else None
    run = await s.get(WorkflowRun, run_id) if run_id else None
    from ..workflow_runner import is_held

    if run is None or run.status not in _RUN_ACTIVE or is_held(run):  # a held run: the page shows the hold
        out += await _guard_asks(s, own)
        return out
    answered = build.stop_mode in BUILD_APPROVES and build.status in ANSWERS
    state = run.stage_state or {}
    for j, stage in enumerate(run.stages or []):
        st = state.get(str(j)) or {}
        name = stage.get("name") or f"Step {j + 1}"
        if st.get("status") == "waiting_approval" and stage_kind(stage) == "approval" and not answered:
            out.append({"kind": "approval_step", "run_id": run.id, "stage_index": j, "task_id": None, "text": name})
        elif st.get("status") == "needs_approval":
            out.append({"kind": "allow", "run_id": run.id, "stage_index": j, "task_id": None, "text": name})
        elif st.get("status") == "budget":
            out.append({"kind": "run_limit", "run_id": run.id, "stage_index": j, "task_id": None, "text": name})
    tasks = (await s.execute(
        select(Task).where(Task.workflow_run_id == run.id, Task.status == Status.AWAITING_APPROVAL)
        .order_by(Task.created_at)
    )).scalars().all()
    for t in tasks:
        out.append({"kind": "task_approval", "run_id": run.id, "stage_index": t.stage_index, "task_id": t.id,
                    "text": t.title})
    at_work = (await s.execute(
        select(Task.id, Task.stage_index).where(Task.workflow_run_id == run.id, Task.status.in_(list(Status.ACTIVE)))
    )).all()
    own.update({tid: (run.id, j) for tid, j in at_work})
    out += await _guard_asks(s, own)
    return out


async def run_hold(s, build) -> dict | None:
    """The person's hold on the running milestone's run (spec C2): {run_id, by_id, by_name, at}, or None."""
    from ..workflow_runner import is_held

    i = _index(build, M_RUNNING)
    run_id = build.milestones[i].get("run_id") if i is not None else None
    run = await s.get(WorkflowRun, run_id) if run_id else None
    if run is None or run.status not in _RUN_ACTIVE or not is_held(run):
        return None
    return {"run_id": run.id, "by_id": run.held_by_id, "by_name": run.held_by_name, "at": run.held_at.isoformat()}


async def _guard_asks(s, own: dict[str, tuple]) -> list[dict]:
    """co-guard asks (pending, not expired) of the build's tasks at work: kind "guard" (never answered by the
    build, spec ruling 3)."""
    if not own:
        return []
    rows = (await s.execute(
        select(ActionApproval).where(ActionApproval.task_id.in_(list(own)), ActionApproval.status == "pending",
                                     ActionApproval.expires_at > _now()).order_by(ActionApproval.created_at)
    )).scalars().all()
    out = []
    for a in rows:
        rid, j = own[a.task_id]
        text = f"{a.tool}: {a.summary}" if a.tool else (a.summary or "")
        out.append({"kind": "guard", "run_id": rid, "stage_index": j, "task_id": a.task_id, "text": text[:300]})
    return out


async def answered_workflows(s, workflow_ids) -> set[str]:
    """Of these workflow ids, the hidden workflows of open builds that answer their runs' approval steps themselves
    (Stop for me `ends` / `milestone`, acting user not lost). Home leaves those runs' approval steps out of
    "Waiting for you" (spec ruling 4)."""
    ids = [w for w in set(workflow_ids or []) if w]
    if not ids:
        return set()
    rows = (await s.execute(
        select(Workflow.id, ProjectBuild.stop_mode, ProjectBuild.status, ProjectBuild.waiting_kind)
        .join(ProjectBuild, ProjectBuild.id == Workflow.build_id).where(Workflow.id.in_(ids))
    )).all()
    return {wid for wid, mode, status, kind in rows if mode in BUILD_APPROVES and status in ANSWERS}


# ---- the tick ------------------------------------------------------------------


async def tick_builds(runner) -> None:
    """Advance every open build one step. One build failing (or racing a person's edit) never stops the others."""
    async with SessionLocal() as s:
        ids = (await s.execute(
            select(ProjectBuild.id).where(ProjectBuild.status.in_(WATCHED)).order_by(ProjectBuild.created_at)
        )).scalars().all()
    for bid in ids:
        try:
            await drive(runner, bid)
        except StaleDataError:
            log.info("build %s changed while the driver worked on it; trying again next tick", bid)
        except Exception:  # noqa: BLE001 - one bad build must not starve the others
            log.exception("build driver: advancing build %s failed", bid)
    keep = {lock_key(b) for b in ids}
    for key in [k for k in list(runner._locks) if k.startswith("build:")]:
        if key not in keep and not runner._locks[key].locked():
            runner._locks.pop(key, None)
            runner._lock_loops.pop(key, None)


async def drive(runner, build_id: str) -> None:
    """One step of one build under its lock: read, decide, commit; then start the new run, approve the reached
    approval steps and hand new tasks to the worker (all after the commit, still under the build's lock)."""
    async with runner._lock(lock_key(build_id)):
        out = await _step(build_id)
        if out is None:
            return
        fx, starts, approvals, note = out
        if note is not None:  # after the commit that made the build wait: once per change, never per tick
            from .. import notifications

            try:
                notifications.notify_build_waiting(*note)
            except Exception:  # noqa: BLE001 - a notification never stops the build
                log.warning("build %s: notification failed", build_id, exc_info=True)
        await apply_effects(fx, runner.worker, runner)
        for rid in starts:
            try:
                await runner.start_run(rid)
            except Exception:  # noqa: BLE001 - the run is committed; the runner's own tick starts it
                log.warning("build %s: starting run %s failed; the runner's tick will", build_id, rid, exc_info=True)
        for rid, j, who, line in approvals:
            try:
                await runner.approve_stage(rid, j, who, refuse_held=True)
            except ValueError:
                continue  # decided meanwhile (a person approved, rejected or paused it, or the run ended)
            await _log_only(build_id, line)


async def _log_only(build_id: str, line: str) -> None:
    """A build log line after the fact (an approval that really happened). Lost only if a person's edit races it."""
    try:
        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, build_id)
            if b is not None:
                add_log(b, line)
                await s.commit()
    except StaleDataError:
        log.info("build %s: log line dropped (changed meanwhile): %s", build_id, line)


async def _step(build_id: str):
    fx = Effects()
    starts: list[str] = []
    approvals: list[tuple] = []
    async with SessionLocal() as s:
        b = await s.get(ProjectBuild, build_id)
        if b is None or b.status not in WATCHED:
            return None
        before = (b.status, b.waiting_kind)
        # Worked out, not stored each tick (spec ruling 11): a build row is written only when its state changes.
        spent = await build_spent(s, b)
        actor, lost = await _actor(s, b)
        # The acting user is checked while the build works, and whenever a milestone run is at work (waiting
        # included), so a step is never left "answered by the build" when the build cannot answer it.
        acting = b.status in ACTING or _index(b, M_RUNNING) is not None
        if b.status == PAUSED and _index(b, M_RUNNING) is None:
            acting = False
        # (a build already waiting on its actor takes the new reason when the cause changes)
        if actor is None and acting and (b.waiting_kind, b.waiting_reason) != (W_CREATOR_LOST, lost):
            set_waiting(b, W_CREATOR_LOST, lost)
        if b.status == RUNNING and _over_limit(b, spent):
            set_waiting(b, W_LIMIT, LIMIT_REACHED)  # before any approval: nothing is decided past the limit
        if b.status == PLANNING:
            await _watch_plan(s, b)
        elif b.status == FINAL_REVIEW:
            await _watch_final(s, b, actor, fx, spent)
        else:
            await _watch_milestone(s, b, actor, approvals)
            if b.status == RUNNING and _index(b, M_RUNNING) is None:
                await _next(s, b, actor, fx, starts, spent)
        note = None
        if (b.status, b.waiting_kind) != before and b.status in _PERSON_WAITS:
            b.spent_usd = await build_spent(s, b)
            reason = person_reason(b)
            if reason:
                note = (b.id, b.title, reason)
        await s.commit()
    return fx, starts, approvals, note


async def _watch_plan(s, b) -> None:
    task = await s.get(Task, b.plan_task_id) if b.plan_task_id else None
    if task is None:
        b.status, b.finished_at = FAILED, _now()
        add_log(b, "Planning could not run: the planning task is missing")
        return
    if task.status == Status.COMPLETED:
        text = task.result_text or ""
        b.plan_raw = text[:MAX_PLAN_RAW]
        plan, err = parse_plan(text)
        if err:
            set_waiting(b, W_PLAN_UNREADABLE, UNREADABLE)
            add_log(b, err)
            return
        b.milestones = [new_milestone(m) for m in plan["milestones"]]
        b.test_command = plan["test_command"]
        b.current = -1
        b.status = PLAN_READY
        n = len(b.milestones)
        add_log(b, f"The plan is ready: {n} milestone{'s' if n != 1 else ''}; waiting for approval")
    elif task.status in (Status.FAILED, Status.CANCELLED):
        b.status, b.finished_at = FAILED, _now()
        why = (task.error or task.status).strip()
        add_log(b, f"Planning could not run: {why}"[:500])


async def _watch_final(s, b, actor, fx: Effects, spent: float) -> None:
    task = await s.get(Task, b.final_task_id) if b.final_task_id else None
    if task is None:
        if actor is not None:
            await _start_final(s, b, actor, fx, spent)
        return
    if task.status == Status.COMPLETED:
        b.status = FINAL_READY
        add_log(b, "The final review is done; waiting for you to accept the build or add milestones")
    elif task.status in (Status.FAILED, Status.CANCELLED):
        b.status = FINAL_READY
        add_log(b, f"The final review could not run ({(task.error or task.status).strip()}); accept the build "
                   "or add milestones"[:500])


async def _summary(s, run) -> str:
    """The milestone's summary: the output of the run's last agent step that wrote one (the review step in the
    built-in templates), cut to 4,000 characters."""
    from ..workflow_runner import _stage_outputs

    outputs = await _stage_outputs(s, run, len(run.stages or []))
    for j in sorted(outputs, reverse=True):
        if stage_kind((run.stages or [])[j]) == "agent" and (outputs[j] or "").strip():
            return outputs[j].strip()[:MAX_SUMMARY]
    return ""


def _why(run) -> str:
    for e in reversed(run.log or []):
        text = (e.get("text") or "").strip() if isinstance(e, dict) else ""
        if text:
            return text[:300]
    return "the run failed"


async def _watch_milestone(s, b, actor, approvals: list) -> None:
    i = _index(b, M_RUNNING)
    if i is None:
        return
    m = dict(b.milestones[i])
    n = i + 1
    run = await s.get(WorkflowRun, m["run_id"]) if m.get("run_id") else None
    if run is None:
        _put(b, i, {**m, "status": M_FAILED, "finished_at": _iso()})
        b.current = -1
        set_waiting(b, W_MILESTONE_FAILED, f"Milestone {n} did not finish: its run is missing")
        return
    from ..workflow_runner import _spent, is_held

    spent = round(await _spent(s, run), 6)
    if run.status == "completed":
        _put(b, i, {**m, "status": M_DONE, "summary": await _summary(s, run) or None, "finished_at": _iso(),
                    "spent_usd": spent})
        b.current = -1
        add_log(b, f"Milestone {n} is done: {m.get('title')}")
        if b.status == RUNNING and b.stop_mode == STOP_MILESTONE:
            set_waiting(b, W_MILESTONE_DONE, f"Milestone {n} is done — check it and continue")
        return
    if run.status not in _RUN_ACTIVE:  # failed (or cancelled, which fails the run)
        _put(b, i, {**m, "status": M_FAILED, "finished_at": _iso(), "spent_usd": spent})
        b.current = -1
        set_waiting(b, W_MILESTONE_FAILED, f"Milestone {n} did not finish: {_why(run)}")
        return
    # Approval steps the run has reached: the build answers them in ends / milestone mode (ruling 3, 4), as its
    # acting user, never when that user lost access. Tasks awaiting approval, co-guard asks and "Allow and run"
    # are never touched; nor is a run a person paused (spec C2).
    if run.status != "paused" or b.stop_mode not in BUILD_APPROVES or actor is None or b.status not in ANSWERS:
        return
    if is_held(run):
        return
    who = SimpleNamespace(id=actor.id, name=f"{user_name(actor)} {THROUGH}")
    for j, stage in enumerate(run.stages or []):
        st = (run.stage_state or {}).get(str(j)) or {}
        if stage_kind(stage) == "approval" and st.get("status") == "waiting_approval":
            line = f"Milestone {n}: step \"{stage.get('name') or j + 1}\" approved by {who.name}"
            approvals.append((run.id, j, who, line))


async def _next(s, b, actor, fx: Effects, starts: list, spent: float) -> None:
    """Start the next pending milestone's run, or the final review when none is left."""
    if actor is None:
        return
    j = _index(b, M_PENDING)
    if j is None:
        if any(m.get("status") == M_FAILED for m in b.milestones or []):
            return  # a failed milestone the build is not waiting on (cannot happen; never pass it by)
        await _start_final(s, b, actor, fx, spent)
        return
    from ..routers.workflows import workflow_projects

    m = dict(b.milestones[j])
    n = j + 1
    include_tests = not (j == 0 and b.started_empty)
    try:
        wf = await make_build_workflow(s, b, include_tests=include_tests)
    except ValueError as e:
        _put(b, j, {**m, "status": M_FAILED, "finished_at": _iso()})
        set_waiting(b, W_MILESTONE_FAILED, f"Milestone {n} could not start: {e}"[:500])
        return
    run = WorkflowRun(
        workflow_id=wf.id,
        name=f"{b.title} — milestone {n}: {m.get('title')}"[:200],
        input=milestone_input(b, j),
        stages=wf.stages,
        budget_usd=_cap(wf.budget_usd, _left(b, spent)),
        status="pending",
        current_stage=0,
        created_by=b.created_by,
        project_ids=await workflow_projects(s, wf),
    )
    s.add(run)
    await s.flush()
    # The run and the milestone's run_id are written in the same commit (Review Focus 1).
    _put(b, j, {**m, "status": M_RUNNING, "run_id": run.id, "summary": None, "started_at": _iso(),
                "finished_at": None, "spent_usd": 0.0})
    b.current = j
    tests = "" if include_tests and b.test_command else " (no test step)"
    add_log(b, f"Milestone {n} started: {m.get('title')}{tests}")
    starts.append(run.id)


async def _start_final(s, b, actor, fx: Effects, spent: float) -> None:
    """The final review: a read-only task of the project's Reviewer, as the acting user."""
    agents = await ensure_agents(s, b.project_id, b.template, actor)
    reviewer: Agent = agents["Reviewer"]
    own = reviewer.max_budget_usd if reviewer.max_budget_usd is not None else settings.default_task_budget_usd
    task = await build_task(
        s,
        prompt=final_prompt(b),
        title=f"[Build] Final review: {b.title}"[:200],
        project_id=b.project_id,
        model=await tiers.agent_model(s, reviewer),
        max_turns=reviewer.max_turns,
        max_budget_usd=_cap(own, _left(b, spent)),
        priority=reviewer.priority,
        tags=(reviewer.tags or []) + ["build"],
        agent_id=reviewer.id,
        system_prompt=reviewer.system_prompt or None,
        requires_approval=False,  # the critical-risk gate still applies to the idea text
        allow_remote=False,
        read_only=True,
        created_by=b.created_by,
        risk_text=b.goal,
    )
    b.final_task_id = task.id
    b.past_task_ids = list(b.past_task_ids or []) + [task.id]  # spec ruling 10
    b.status = FINAL_REVIEW
    b.current = -1
    add_log(b, "Every milestone is finished; the final review started")
    fx.submit.append((task.id, task.priority, task.created_at, task.status))


__all__ = ["tick_builds", "drive", "person_reason", "build_spent", "live_spend", "needs_you", "answered_workflows", "review_suggestions",
           "final_prompt", "lock_key", "CREATOR_LOST", "AGENTS_LOST", "LIMIT_REACHED"]
