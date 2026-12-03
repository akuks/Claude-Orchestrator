"""Phase 9a Task 2: the project build driver — the runner's tick carries a build from its plan through one
workflow run per milestone to the final review. No real CLI: a fake worker takes the tasks and the tests finish
them by hand (the workflow runner tests' harness); gates run through the scripted executor."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
import tempfile
import uuid

import pytest
from sqlalchemy import delete, select

from app.builds import driver
from app.builds import service as svc
from app.builds.plan import milestone_input
from app.constants import Status
from app.database import SessionLocal
from app.models import ActionApproval, Agent, Project, ProjectBuild, ProjectMember, Task, User, Workflow, WorkflowRun
from app import workflow_runner as wr
from app.workflow_runner import WorkflowRunner
from test_gates_runner import FakeWorker, fakes, settle  # noqa: F401 - fixture

PLAN2 = ('Here is the plan.\n```json\n{"test_command": "pytest -q", "milestones": ['
         '{"title": "Set up", "goal": "lay out the project", "done_when": "pytest -q runs"}, '
         '{"title": "Add items", "goal": "a command to add items", "done_when": "items can be added"}]}\n```')
PLAN1 = ('```json\n{"test_command": "pytest -q", "milestones": ['
         '{"title": "Only one", "goal": "do it", "done_when": "it is done"}]}\n```')
CREATOR_LOST = "The person who started this build can no longer work on this project"


def _uid():
    return uuid.uuid4().hex[:8]


@pytest.fixture(autouse=True)
def _env(fakes):  # noqa: F811
    """The app's own runner is off (fakes); every build this test left open is cancelled and its runs ended, so
    no later tick picks them up."""
    yield

    async def end():
        async with SessionLocal() as s:
            for b in (await s.execute(select(ProjectBuild).where(
                    ProjectBuild.status.notin_(["completed", "failed", "cancelled"])))).scalars().all():
                b.status = "cancelled"
            ids = (await s.execute(select(Workflow.id).where(Workflow.build_id.is_not(None)))).scalars().all()
            for run in (await s.execute(select(WorkflowRun).where(
                    WorkflowRun.workflow_id.in_(ids), WorkflowRun.status.in_(list(wr.ACTIVE_RUN))))).scalars().all():
                run.status = "failed"
                wr.release_project_locks(run.id)
            await s.commit()

    asyncio.run(end())


async def _world(empty=False):
    """A project (its folder empty or not) with two contributors, Ann and Bob: (project id, ann id, bob id)."""
    d = tempfile.mkdtemp(prefix="bd-")
    if not empty:
        with open(os.path.join(d, "README.md"), "w") as f:
            f.write("hello\n")
    tag = _uid()
    async with SessionLocal() as s:
        p = Project(name=f"bd-{tag}", slug=f"bd-{tag}-{_uid()}", directory=d)
        ann = User(email=f"ann-{tag}@test.local", name="Ann", password_hash="x", role="member")
        bob = User(email=f"bob-{tag}@test.local", name="Bob", password_hash="x", role="member")
        s.add_all([p, ann, bob])
        await s.flush()
        for u in (ann, bob):
            s.add(ProjectMember(project_id=p.id, subject_type="user", subject_id=u.id, role="contributor"))
        await s.commit()
        return p.id, ann.id, bob.id


async def _start(r, pid, uid, **kw):
    kw.setdefault("template", "software")
    kw.setdefault("stop_mode", "ends")
    async with SessionLocal() as s:
        b, fx = await svc.start_build(s, await s.get(User, uid), await s.get(Project, pid), title="Todo",
                                      goal="A small todo app.", **kw)
        await s.commit()
        bid = b.id
    await svc.apply_effects(fx, r.worker, r)
    return bid


async def _b(bid) -> ProjectBuild:
    async with SessionLocal() as s:
        return await s.get(ProjectBuild, bid)


async def _act(bid, uid, fn, *a, **kw):
    """A person's action through the service, committed, effects applied with a fake runner."""
    async with SessionLocal() as s:
        b = await s.get(ProjectBuild, bid)
        fx = await fn(s, b, await s.get(User, uid), *a, **kw)
        await s.commit()
    return fx


async def _finish_task(tid, text="done", cost=0.1, status=Status.COMPLETED, error=None):
    async with SessionLocal() as s:
        t = await s.get(Task, tid)
        t.status, t.result_text, t.total_cost_usd, t.error = status, text, cost, error
        await s.commit()


async def _runs(bid) -> list[WorkflowRun]:
    async with SessionLocal() as s:
        wf = (await s.execute(select(Workflow.id).where(Workflow.build_id == bid))).scalars().all()
        return (await s.execute(select(WorkflowRun).where(WorkflowRun.workflow_id.in_(wf))
                                .order_by(WorkflowRun.created_at))).scalars().all()


async def _run_tasks(rid, statuses=tuple(Status.ACTIVE)) -> list[Task]:
    async with SessionLocal() as s:
        return (await s.execute(select(Task).where(Task.workflow_run_id == rid, Task.status.in_(list(statuses)))
                                .order_by(Task.created_at))).scalars().all()


async def _work(r, rid, cost=0.1, person=True):
    """One round on a run: finish its tasks at work (text names the step), advance it, let its gates settle.
    With `person`, a task waiting for approval (a risky word in the idea or a milestone) is also set finished, as if
    a person approved it and it ran (the approval route itself is not exercised); the build never does that. Without
    it, such a task stays waiting and the run stalls."""
    statuses = tuple(Status.ACTIVE) if person else (Status.QUEUED, Status.RUNNING)
    for t in await _run_tasks(rid, statuses):
        await _finish_task(t.id, text=f"{t.title.split(']')[0][1:]} says done", cost=cost)
    await r._advance(rid)
    await settle(r)


async def _pump(r, bid, until, cost=0.1, rounds=40, person=True):
    """Work the build's active runs and drive the build until `until(build)` holds."""
    for _ in range(rounds):
        for run in await _runs(bid):
            if run.status in wr.ACTIVE_RUN:
                await _work(r, run.id, cost, person)
        await driver.tick_builds(r)
        b = await _b(bid)
        if until(b):
            return b
    runs = [(x.status, x.current_stage, x.stage_state, _texts(x)[-3:]) for x in await _runs(bid)]
    raise AssertionError(f"build never reached the state; it is {b.status} {b.waiting_kind}; runs {runs}")


async def _to_running(r, pid, uid, plan=PLAN2, plan_cost=0.3, **kw):
    bid = await _start(r, pid, uid, **kw)
    b = await _b(bid)
    await _finish_task(b.plan_task_id, text=plan, cost=plan_cost)
    await driver.tick_builds(r)
    b = await _b(bid)
    assert b.status == "plan_ready", (b.status, b.waiting_reason)
    await _act(bid, uid, svc.approve_plan, b.version)
    return bid


async def _spent(bid) -> float:
    async with SessionLocal() as s:
        return await driver.build_spent(s, await s.get(ProjectBuild, bid))


def _texts(x):
    return [e["text"] for e in x.log or []]


def _runner():
    return WorkflowRunner(FakeWorker(), 999)


# ---- planning -----------------------------------------------------------------


def test_plan_arrives_and_is_ready():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        b = await _b(bid)
        assert b.plan_task_id in r.worker.submitted
        await driver.tick_builds(r)
        assert (await _b(bid)).status == "planning"  # the task is still at work
        await _finish_task(b.plan_task_id, text=PLAN2, cost=0.3)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "plan_ready" and b.plan_raw == PLAN2 and b.test_command == "pytest -q"
        assert [m["title"] for m in b.milestones] == ["Set up", "Add items"]
        assert all(m["status"] == "pending" and m["key"] and m["run_id"] is None for m in b.milestones)
        assert b.spent_usd == pytest.approx(0.3)
        assert await _runs(bid) == []  # nothing is built before the plan is approved

    asyncio.run(go())


def test_unreadable_plan_waits():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        await _finish_task((await _b(bid)).plan_task_id, text="I think you should build it.")
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "plan_unreadable"
        assert b.waiting_reason == "The plan could not be read"
        assert b.plan_raw == "I think you should build it." and b.milestones == []
        assert any(t.startswith("The plan could not be read:") for t in _texts(b))
        # Write the milestones myself
        await _act(bid, ann, svc.approve_plan, b.version,
                   milestones=[{"title": "Mine", "goal": "g", "done_when": "d"}], test_command="")
        assert (await _b(bid)).status == "running"

    asyncio.run(go())


def test_planning_task_failed_fails_the_build():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        await _finish_task((await _b(bid)).plan_task_id, text="", status=Status.FAILED, error="boom")
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "failed" and b.finished_at is not None
        assert any("Planning could not run" in t and "boom" in t for t in _texts(b))

    asyncio.run(go())


# ---- milestones -----------------------------------------------------------------


def test_milestones_run_one_at_a_time_with_input_and_budget():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, budget_usd=10.0)
        await driver.tick_builds(r)
        runs = await _runs(bid)
        assert len(runs) == 1
        run, b = runs[0], await _b(bid)
        assert b.current == 0 and b.milestones[0]["status"] == "running" and b.milestones[0]["run_id"] == run.id
        assert b.milestones[1]["status"] == "pending"
        assert run.input == milestone_input(b, 0) and "Still to come" in run.input and "Add items" in run.input
        assert run.budget_usd == pytest.approx(10.0 - 0.3)  # min(template budget: none, what is left)
        assert run.created_by == ann and run.project_ids == [pid]
        assert run.workflow_id == (await _hidden(bid)).id
        assert any(st.get("kind") == "gate" for st in run.stages)  # the folder was not empty: tests run
        assert run.status in wr.ACTIVE_RUN
        # more ticks never start a second run while the first is at work
        await driver.tick_builds(r)
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1
        # finish milestone 1: its summary is the review's output; then milestone 2 starts with it in "Done so far"
        b = await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done")
        m = b.milestones[0]
        assert m["summary"] == "Review says done" and m["finished_at"] and m["spent_usd"] > 0
        runs = await _runs(bid)
        assert len(runs) == 2 and b.milestones[1]["run_id"] == runs[1].id and b.current == 1
        assert "Done so far" in runs[1].input and "Review says done" in runs[1].input
        spent = await _spent(bid)
        assert runs[1].budget_usd == pytest.approx(10.0 - spent)
        assert spent == pytest.approx(0.3 + m["spent_usd"])

    asyncio.run(go())


async def _hidden(bid) -> Workflow:
    async with SessionLocal() as s:
        return (await s.execute(select(Workflow).where(Workflow.build_id == bid))).scalars().first()


def test_milestone_mode_waits_after_each():
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, stop_mode="milestone")
        b = await _pump(r, bid, lambda b: b.status == "waiting")
        assert b.waiting_kind == "milestone_done"
        assert b.waiting_reason == "Milestone 1 is done — check it and continue"
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1  # waits: milestone 2 does not start
        await _act(bid, bob, svc.continue_build)
        await driver.tick_builds(r)
        runs = await _runs(bid)
        assert len(runs) == 2 and (await _b(bid)).milestones[1]["status"] == "running"

    asyncio.run(go())


def test_milestone_1_runs_without_the_test_step_on_an_empty_folder():
    async def go():
        r = _runner()
        pid, ann, _ = await _world(empty=True)
        bid = await _to_running(r, pid, ann)
        assert (await _b(bid)).started_empty is True
        await driver.tick_builds(r)
        first = (await _runs(bid))[0]
        assert not any(st.get("kind") == "gate" for st in first.stages)
        await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done")
        second = (await _runs(bid))[1]
        gates = [st for st in second.stages if st.get("kind") == "gate"]
        assert gates and gates[0]["run"] == ["pytest -q"] and gates[0]["project"] == pid

    asyncio.run(go())


# ---- approval steps --------------------------------------------------------------


def _waiting_approval(run) -> list[int]:
    return [int(k) for k, v in (run.stage_state or {}).items() if v.get("status") == "waiting_approval"]


def test_ends_mode_approves_approval_steps_when_reached(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid)  # the Plan step finishes; the run reaches "Approve plan"
        run = (await _runs(bid))[0]
        assert _waiting_approval(run) == [1] and run.status == "paused"
        # Home leaves it out of "Waiting for you": the build answers it
        live = next(x for x in client.get("/workflows/runs/live").json() if x["id"] == rid)
        assert live["status"] == "running" and live["stages"][1]["state"] != "waiting_approval"
        b = await _pump(r, bid, lambda b: b.status in ("final_review", "waiting"))
        assert b.status == "final_review", (b.status, b.waiting_reason)
        run = (await _runs(bid))[0]
        assert run.status == "completed"
        lines = _texts(run)
        assert any("Approve plan" in t and "approved by Ann (through the project build)" in t for t in lines)
        # "Approve release" cannot be approved ahead: it is approved when reached, the same way
        assert any("Approve release" in t and "approved by Ann (through the project build)" in t for t in lines)
        assert any("Ann (through the project build)" in t for t in _texts(b))

    asyncio.run(go())


def test_every_approval_leaves_them_to_a_person(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="every_approval")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid)
        for _ in range(3):
            await driver.tick_builds(r)
            await r._advance(rid)
        run = (await _runs(bid))[0]
        assert _waiting_approval(run) == [1] and run.status == "paused"
        b = await _b(bid)
        assert b.status == "running" and b.milestones[0]["status"] == "running"
        live = next(x for x in client.get("/workflows/runs/live").json() if x["id"] == rid)
        assert live["status"] == "paused" and live["stages"][1]["state"] == "waiting_approval"
        got = client.get(f"/builds/{bid}").json()
        assert got["needs_you"] == [{"kind": "approval_step", "run_id": rid, "stage_index": 1, "task_id": None,
                                     "text": "Approve plan"}]

    asyncio.run(go())


def test_a_task_awaiting_approval_is_never_approved_by_the_build(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, stop_mode="ends")
        async with SessionLocal() as s:
            builder = (await s.execute(select(Agent).where(Agent.project_id == pid, Agent.name == "Builder")))
            builder.scalars().first().requires_approval = True
            await s.commit()
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        for _ in range(4):
            await driver.tick_builds(r)
            await r._advance(rid)
        waiting = await _run_tasks(rid, (Status.AWAITING_APPROVAL,))
        assert len(waiting) == 1
        b = await _b(bid)
        assert b.status == "running" and b.milestones[0]["status"] == "running"
        got = client.get(f"/builds/{bid}").json()
        assert [(n["kind"], n["task_id"]) for n in got["needs_you"]] == [("task_approval", waiting[0].id)]

    asyncio.run(go())


# ---- a failed milestone ------------------------------------------------------------


def test_failed_run_waits_then_try_again_or_skip():
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        first = (await _runs(bid))[0]
        for t in await _run_tasks(first.id):
            await _finish_task(t.id, text="", status=Status.FAILED, error="it broke")
        await r._advance(first.id)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "milestone_failed"
        assert b.waiting_reason.startswith("Milestone 1 did not finish")
        assert b.milestones[0]["status"] == "failed" and b.milestones[1]["status"] == "pending"
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1  # nothing more starts on its own
        # Try again: a new run; the old one is kept in tries
        await _act(bid, bob, svc.retry_milestone, b.milestones[0]["key"])
        await driver.tick_builds(r)
        runs = await _runs(bid)
        b = await _b(bid)
        assert len(runs) == 2 and b.milestones[0]["run_id"] == runs[1].id and b.milestones[0]["tries"] == [first.id]
        # it fails again: Skip it, and milestone 2 starts
        for t in await _run_tasks(runs[1].id):
            await _finish_task(t.id, text="", status=Status.FAILED, error="again")
        await r._advance(runs[1].id)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.waiting_kind == "milestone_failed"
        await _act(bid, bob, svc.skip_milestone, b.milestones[0]["key"])
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.milestones[0]["status"] == "skipped" and b.milestones[1]["status"] == "running"
        assert len(await _runs(bid)) == 3
        assert "Set up (skipped)" in (await _runs(bid))[2].input

    asyncio.run(go())


# ---- spending limit (Review Focus 5) -------------------------------------------------


def test_spending_limit_crossed_during_a_milestone(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, budget_usd=1.0, plan_cost=0.1)
        await driver.tick_builds(r)
        run = (await _runs(bid))[0]
        assert run.budget_usd == pytest.approx(0.9)
        for t in await _run_tasks(run.id):  # the Build step costs more than what was left
            await _finish_task(t.id, text="built", cost=0.95)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "limit"
        assert b.waiting_reason == "The spending limit is reached" and b.spent_usd == pytest.approx(1.05)
        assert b.milestones[0]["status"] == "running"  # the run itself is held by its own limit
        for _ in range(3):  # the Test step passes; the Review step is held by the run's own limit
            await r._advance(run.id)
            await settle(r)
        got = client.get(f"/builds/{bid}").json()
        assert [(n["kind"], n["run_id"]) for n in got["needs_you"]] == [("run_limit", run.id)]
        # the run finishes once a person raises the run's own limit; the build still waits
        await r.raise_budget(run.id, 2.0, type("U", (), {"name": "Bob"})())
        b = await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done", cost=0.05)
        assert b.status == "waiting" and b.waiting_kind == "limit"
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1  # the next milestone does not start
        with pytest.raises(svc.BuildError):
            await _act(bid, bob, svc.continue_build)  # still reached
        await _act(bid, bob, svc.edit_build, (await _b(bid)).version, budget_usd=5.0)
        await _act(bid, bob, svc.continue_build)
        await driver.tick_builds(r)
        runs, b = await _runs(bid), await _b(bid)
        assert len(runs) == 2 and runs[1].budget_usd == pytest.approx(5.0 - await _spent(bid))

    asyncio.run(go())


def test_limit_reached_before_a_milestone_starts():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, budget_usd=0.3, plan_cost=0.3)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "limit" and await _runs(bid) == []

    asyncio.run(go())


# ---- restart (Review Focus 1) and concurrent edits ------------------------------------


def test_restart_never_starts_a_second_run(monkeypatch):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann)

        async def crash(run_id):
            raise RuntimeError("the server stopped")

        monkeypatch.setattr(r, "start_run", crash)
        await driver.tick_builds(r)  # the run row and the milestone's run_id were committed together
        runs = await _runs(bid)
        assert len(runs) == 1 and runs[0].status == "pending"
        assert (await _b(bid)).milestones[0]["run_id"] == runs[0].id
        r2 = _runner()  # after the restart
        await driver.tick_builds(r2)
        await driver.tick_builds(r2)
        assert len(await _runs(bid)) == 1
        await r2._advance(runs[0].id)  # the runner's own tick picks up the pending run
        assert (await _runs(bid))[0].status == "running"
        b = await _pump(r2, bid, lambda b: b.milestones[0]["status"] == "done")
        assert len(await _runs(bid)) == 2 and b.milestones[1]["status"] == "running"

    asyncio.run(go())


def test_a_concurrent_edit_makes_the_driver_retry_next_tick(monkeypatch):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann)
        real = driver.build_spent
        calls = []

        async def racing(s, build):
            if not calls:  # a person's edit lands while the driver works
                calls.append(1)
                async with SessionLocal() as s2:
                    other = await s2.get(ProjectBuild, bid)
                    other.title = "Renamed"
                    await s2.commit()
            return await real(s, build)

        monkeypatch.setattr(driver, "build_spent", racing)
        await driver.tick_builds(r)  # StaleDataError: nothing is lost, nothing starts
        b = await _b(bid)
        assert b.title == "Renamed" and await _runs(bid) == []
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1

    asyncio.run(go())


# ---- the acting user (Review Focus 4) ---------------------------------------------------


@pytest.mark.parametrize("how", ["removed", "disabled"])
def test_creator_loses_access_and_another_takes_over(how):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        async with SessionLocal() as s:
            if how == "removed":
                await s.execute(delete(ProjectMember).where(ProjectMember.subject_id == ann))
            else:
                (await s.get(User, ann)).active = False
            await s.commit()
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "creator_lost" and b.waiting_reason == CREATOR_LOST
        assert await _runs(bid) == []
        await _act(bid, bob, svc.take_over)
        await driver.tick_builds(r)
        runs, b = await _runs(bid), await _b(bid)
        assert b.created_by == bob and len(runs) == 1 and runs[0].created_by == bob

    asyncio.run(go())


def test_creator_lost_while_a_run_waits_for_approval_is_not_approved():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        for t in await _run_tasks(rid):
            await _finish_task(t.id)
        async with SessionLocal() as s:
            (await s.get(User, ann)).active = False
            await s.commit()
        await r._advance(rid)
        await driver.tick_builds(r)
        await r._advance(rid)
        assert _waiting_approval((await _runs(bid))[0]) == [1]
        assert (await _b(bid)).waiting_kind == "creator_lost"

    asyncio.run(go())


# ---- final review, accept, add milestones, pause, cancel -----------------------------------


REVIEW = ('Mostly there.\n```json\n{"milestones": [{"title": "Add delete", "goal": "a delete command", '
          '"done_when": "items can be deleted"}]}\n```')


def test_final_review_accept_and_add_milestones(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1)
        b = await _pump(r, bid, lambda b: b.status == "final_review")
        async with SessionLocal() as s:
            task = await s.get(Task, b.final_task_id)
            reviewer = await s.get(Agent, task.agent_id)
        assert task.read_only and reviewer.name == "Reviewer" and task.created_by == ann and task.project_id == pid
        assert "A small todo app." in task.prompt and "it is done" in task.prompt
        assert task.id in r.worker.submitted
        await driver.tick_builds(r)
        assert (await _b(bid)).status == "final_review"
        await _finish_task(task.id, text=REVIEW, cost=0.2)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "final_ready"
        got = client.get(f"/builds/{bid}").json()
        assert got["final_review"]["task_id"] == task.id and got["final_review"]["text"] == REVIEW
        assert got["final_review"]["missing"] == [
            {"title": "Add delete", "goal": "a delete command", "done_when": "items can be deleted"}]
        # Add milestones → running → a new run, then a new final review
        await _act(bid, bob, svc.add_milestones, got["final_review"]["missing"])
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "running" and b.milestones[1]["status"] == "running" and len(await _runs(bid)) == 2
        b = await _pump(r, bid, lambda b: b.status == "final_review")
        assert b.final_task_id and b.final_task_id != task.id
        await _finish_task(b.final_task_id, text="All done.")
        await driver.tick_builds(r)
        await _act(bid, bob, svc.accept)
        b = await _b(bid)
        assert b.status == "completed" and b.finished_at is not None

    asyncio.run(go())


def test_paused_build_records_the_run_but_starts_nothing():
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        await _act(bid, bob, svc.pause)
        b = await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done")
        assert b.status == "paused" and len(await _runs(bid)) == 1
        await _act(bid, bob, svc.resume)
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 2

    asyncio.run(go())


# ---- a person's pause on the milestone run (spec C2/C3) ----------------------------------


class HoldWorker(FakeWorker):
    """FakeWorker that pauses and resumes tasks the way the real worker's rows end up."""

    def __init__(self):
        super().__init__()
        self.paused = []

    async def pause(self, tid):
        self.paused.append(tid)
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t.status in (Status.QUEUED, Status.RUNNING):
                t.status = Status.PAUSED
            await s.commit()

    async def resume_paused(self, tid):
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t.status != Status.PAUSED:
                return False
            t.status = Status.QUEUED
            await s.commit()
        await self.submit(tid, 0, None)
        return True


def _hold_runner():
    return WorkflowRunner(HoldWorker(), 999)


async def _user(uid):
    async with SessionLocal() as s:
        return await s.get(User, uid)


async def _run(rid) -> WorkflowRun:
    async with SessionLocal() as s:
        return await s.get(WorkflowRun, rid)


def test_driver_never_approves_a_held_run(client):
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid)  # the run reaches "Approve plan"
        assert _waiting_approval(await _run(rid)) == [1]
        await r.pause_run(rid, await _user(bob))
        for _ in range(3):
            await driver.tick_builds(r)
        run, b = await _run(rid), await _b(bid)
        assert _waiting_approval(run) == [1] and wr.is_held(run)
        assert not any("Approve plan" in t and "approved by" in t for t in _texts(b) + _texts(run))
        assert b.status == "running"

    asyncio.run(go())


def test_driver_approval_racing_a_hold_is_refused(client):
    """The approval the driver collected is refused when the run is held before it is sent."""
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid)
        real = driver._step

        async def step_then_hold(build_id):
            out = await real(build_id)
            await r.pause_run(rid, await _user(bob))
            return out

        driver._step = step_then_hold
        try:
            await driver.drive(r, bid)
        finally:
            driver._step = real
        run, b = await _run(rid), await _b(bid)
        assert _waiting_approval(run) == [1] and not any("Approve plan" in t and "approved by" in t for t in _texts(b))

    asyncio.run(go())


def test_run_paused_directly_keeps_the_build_running_and_starts_nothing_new(client):
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        assert await _run_tasks(rid)
        await r.pause_run(rid, await _user(bob))
        for _ in range(3):
            await driver.tick_builds(r)
            await r._advance(rid)
        b = await _b(bid)
        assert b.status == "running" and b.milestones[0]["status"] == "running" and b.milestones[0]["run_id"] == rid
        assert [x.id for x in await _runs(bid)] == [rid] and not await _run_tasks(rid)
        assert wr.is_held(await _run(rid))

    asyncio.run(go())


def test_build_pause_holds_the_run_and_resume_lets_it_go():
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        tasks = await _run_tasks(rid)
        await svc.apply_effects(await _act(bid, bob, svc.pause), r.worker, r)
        run = await _run(rid)
        assert wr.is_held(run) and run.held_by_id == bob and set(t.id for t in tasks) <= set(r.worker.paused)
        await svc.apply_effects(await _act(bid, ann, svc.resume), r.worker, r)
        assert not wr.is_held(await _run(rid)) and (await _b(bid)).status == "running"

    asyncio.run(go())


def test_run_resumed_while_build_paused_does_not_start_the_next_milestone():
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await svc.apply_effects(await _act(bid, bob, svc.pause), r.worker, r)
        assert wr.is_held(await _run(rid))
        await r.resume_run(rid, await _user(ann))
        b = await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done")
        assert b.status == "paused" and b.milestones[1]["status"] == "pending"
        assert [x.id for x in await _runs(bid)] == [rid]

    asyncio.run(go())


def test_needs_you_is_empty_for_a_held_run(client):
    async def go():
        r = _hold_runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="every_approval")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid)
        await driver.tick_builds(r)
        assert [x["kind"] for x in client.get(f"/builds/{bid}").json()["needs_you"]] == ["approval_step"]
        await r.pause_run(rid, await _user(bob))
        got = client.get(f"/builds/{bid}").json()
        assert got["needs_you"] == []
        assert got["run_hold"]["run_id"] == rid and got["run_hold"]["by_id"] == bob
        assert got["run_hold"]["by_name"] == "Bob"

    asyncio.run(go())


def test_cancel_cancels_the_active_run():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        run = (await _runs(bid))[0]
        tasks = await _run_tasks(run.id)
        fx = await _act(bid, ann, svc.cancel)
        await svc.apply_effects(fx, r.worker, r)
        b, run = await _b(bid), (await _runs(bid))[0]
        assert b.status == "cancelled" and b.milestones[0]["status"] == "failed"
        assert run.status == "failed" and set(t.id for t in tasks) <= set(r.worker.cancelled)
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1 and (await _b(bid)).status == "cancelled"

    asyncio.run(go())


def test_build_spent_counts_plan_runs_and_final_review():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, plan_cost=0.3)
        b = await _pump(r, bid, lambda b: b.status == "final_review", cost=0.2)
        await _finish_task(b.final_task_id, text="ok", cost=0.4)
        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, bid)
            run_spend = b.milestones[0]["spent_usd"]
            assert run_spend > 0
            assert await driver.build_spent(s, b) == pytest.approx(0.3 + run_spend + 0.4)

    asyncio.run(go())


# ---- fix round 1 ------------------------------------------------------------------------------------------------


def test_the_apps_background_runner_is_off_in_these_tests():
    """The `fakes` fixture (autouse here through _env) replaces the app runner's _tick, which the runner's loop
    calls as self._tick(); so the app never drives these builds or runs behind a test's back."""
    from app.main import app

    tick = app.state.workflow_runner._tick
    assert getattr(tick, "__name__", "") == "_no_tick" and asyncio.run(tick()) is None


def test_hands_off_in_ends_mode_when_nothing_is_risky():
    """Spec ruling 9: the build's steps carry no "Do not merge or push", so with an idea and milestones without risky
    words, a planned build in ends mode runs to the final review with no person at all."""
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        prompts = [it["prompt"] for st in (await _hidden(bid)).stages for it in st.get("items") or []]
        assert not any("Do not merge" in p for p in prompts)
        assert any("Commit on the current branch. A person publishes the work later." in p for p in prompts)
        b = await _pump(r, bid, lambda b: b.status == "final_review", person=False)
        assert b.milestones[0]["status"] == "done"
        async with SessionLocal() as s:
            risky = (await s.execute(select(Task).where(Task.workflow_run_id == b.milestones[0]["run_id"],
                                                        Task.requires_approval.is_(True)))).scalars().all()
        assert risky == []

    asyncio.run(go())


def test_planning_prompt_leaves_publishing_out():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        async with SessionLocal() as s:
            task = await s.get(Task, (await s.get(ProjectBuild, bid)).plan_task_id)
        assert "building and testing the project only" in task.prompt and task.status == Status.QUEUED

    asyncio.run(go())


def test_the_worker_denies_push_and_merge_to_build_tasks(client):
    """Every task a build starts carries Bash(git push:*), Bash(git merge:*) and Bash(gh pr merge:*) in --disallowedTools: a milestone run
    step (not read-only) and the planning task; an ordinary task does not."""
    from app.main import app
    from conftest import env_probe_key, read_probe_args, wait_task

    async def setup():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        step = (await _run_tasks((await _runs(bid))[0].id))[0]
        async with SessionLocal() as s:
            plan = await s.get(Task, (await s.get(ProjectBuild, bid)).plan_task_id)
            plan_copy = Task(title="plan copy", prompt="p", project_id=pid, tags=["build"], status=Status.QUEUED,
                             max_turns=1, workspace_dir=plan.workspace_dir, created_by=ann)
            s.add(plan_copy)
            await s.flush()
            # the build's planning task is plan_copy now (so the copy counts as the build's planning task)
            (await s.get(ProjectBuild, bid)).plan_task_id = plan_copy.id
            await s.commit()
            return step.id, plan_copy.id

    step_id, plan_id = asyncio.run(setup())
    keys = {}
    for tid in (step_id, plan_id):
        keys[tid] = env_probe_key()

        async def mark(tid=tid):
            async with SessionLocal() as s:
                t = await s.get(Task, tid)
                t.prompt = f"{t.prompt}\n[env-probe:{keys[tid]}]"
                t.status = Status.QUEUED
                await s.commit()
                await app.state.worker.submit(t.id, t.priority, t.created_at)

        asyncio.run(mark())
        done = wait_task(client, tid)
        assert done["status"] == "completed", (tid, done.get("status"), done.get("error"))
    for tid in (step_id, plan_id):
        args = read_probe_args(keys[tid])
        assert args, tid
        denied = args[args.index("--disallowedTools") + 1:]
        assert "Bash(git push:*)" in denied and "Bash(git merge:*)" in denied, tid
        assert "Bash(gh pr merge:*)" in denied, tid
    plain = env_probe_key()
    r = client.post("/tasks", json={"prompt": f"x [env-probe:{plain}]"})
    wait_task(client, r.json()["id"])
    args = read_probe_args(plain)
    assert "Bash(git push:*)" not in args and "Bash(gh pr merge:*)" not in args


def test_spend_of_a_replaced_planning_task_is_kept():
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        first = (await _b(bid)).plan_task_id
        await _finish_task(first, text="no plan here", cost=0.3)
        await driver.tick_builds(r)
        await _act(bid, ann, svc.replan)
        b = await _b(bid)
        assert b.plan_task_id != first and b.past_task_ids == [first, b.plan_task_id]
        await _finish_task(b.plan_task_id, text=PLAN2, cost=0.2)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "plan_ready" and await _spent(bid) == pytest.approx(0.5)
        assert b.spent_usd == pytest.approx(0.5)  # stored: the build waits for a person

    asyncio.run(go())


def test_ticks_during_a_milestone_never_bump_the_version(client):
    """Spec ruling 11: spend is worked out, not written each tick; a person's edit made with the version read
    before those ticks still goes through."""
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, budget_usd=50.0)
        await driver.tick_builds(r)
        v0 = (await _b(bid)).version
        task = (await _run_tasks((await _runs(bid))[0].id))[0]
        for cost in (0.1, 0.2, 0.4):
            async with SessionLocal() as s:
                (await s.get(Task, task.id)).total_cost_usd = cost
                await s.commit()
            await driver.tick_builds(r)
        assert (await _b(bid)).version == v0
        got = client.get(f"/builds/{bid}").json()
        assert got["spent_usd"] == pytest.approx(0.3 + 0.4) and got["milestones"][0]["spent_usd"] == pytest.approx(0.4)
        await _act(bid, bob, svc.edit_build, v0, title="Renamed")
        assert (await _b(bid)).title == "Renamed"

    asyncio.run(go())


def test_guard_asks_of_the_builds_tasks_need_you(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _start(r, pid, ann)
        plan_id = (await _b(bid)).plan_task_id
        exp = datetime.now(timezone.utc) + timedelta(minutes=5)
        async with SessionLocal() as s:
            s.add(ActionApproval(task_id=plan_id, tool="Bash", summary="curl example.com", status="pending",
                                 expires_at=exp))
            s.add(ActionApproval(task_id=plan_id, tool="Bash", summary="old", status="pending",
                                 expires_at=datetime.now(timezone.utc) - timedelta(minutes=5)))
            await s.commit()
        got = client.get(f"/builds/{bid}").json()["needs_you"]
        assert got == [{"kind": "guard", "run_id": None, "stage_index": None, "task_id": plan_id,
                        "text": "Bash: curl example.com"}]
        await _finish_task(plan_id, text=PLAN1)
        await driver.tick_builds(r)
        await _act(bid, ann, svc.approve_plan, (await _b(bid)).version)
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        step = (await _run_tasks(rid))[0]
        async with SessionLocal() as s:
            s.add(ActionApproval(task_id=step.id, tool="Bash", summary="rm build", status="pending", expires_at=exp))
            await s.commit()
        got = client.get(f"/builds/{bid}").json()["needs_you"]
        assert {"kind": "guard", "run_id": rid, "stage_index": 0, "task_id": step.id, "text": "Bash: rm build"} in got

    asyncio.run(go())


def test_no_approval_while_waiting_on_the_limit_and_a_person_sees_it(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends", budget_usd=10.0,
                                plan_cost=0.3)
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        await _work(r, rid, cost=0.1)  # the Plan step finishes; the run reaches "Approve plan"
        assert _waiting_approval((await _runs(bid))[0]) == [1]
        await _act(bid, bob, svc.edit_build, (await _b(bid)).version, budget_usd=0.35)  # lowered mid-run
        for _ in range(2):
            await driver.tick_builds(r)
            await r._advance(rid)
        b, run = await _b(bid), (await _runs(bid))[0]
        assert b.status == "waiting" and b.waiting_kind == "limit"
        assert _waiting_approval(run) == [1] and not any("through the project build" in t for t in _texts(run))
        got = client.get(f"/builds/{bid}").json()
        assert {"kind": "approval_step", "run_id": rid, "stage_index": 1, "task_id": None,
                "text": "Approve plan"} in got["needs_you"]
        live = next(x for x in client.get("/workflows/runs/live").json() if x["id"] == rid)
        assert live["status"] == "paused" and live["stages"][1]["state"] == "waiting_approval"

    asyncio.run(go())


def test_creator_lost_mid_run_then_take_over_approves_as_the_new_user(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _to_running(r, pid, ann, plan=PLAN1, template="planned", stop_mode="ends")
        await driver.tick_builds(r)
        rid = (await _runs(bid))[0].id
        for t in await _run_tasks(rid):
            await _finish_task(t.id)
        async with SessionLocal() as s:
            await s.execute(delete(ProjectMember).where(ProjectMember.subject_id == ann))
            await s.commit()
        await r._advance(rid)
        await driver.tick_builds(r)
        assert (await _b(bid)).waiting_kind == "creator_lost"
        got = client.get(f"/builds/{bid}").json()
        assert [n["kind"] for n in got["needs_you"]] == ["approval_step"]
        await _act(bid, bob, svc.take_over)
        await driver.tick_builds(r)
        run = (await _runs(bid))[0]
        assert run.stage_state["1"]["status"] == "approved"
        assert any("approved by Bob (through the project build)" in t for t in _texts(run))
        assert any("approved by Bob (through the project build)" in t for t in _texts(await _b(bid)))

    asyncio.run(go())


# ---- notifications --------------------------------------------------------------------------------------------


@pytest.fixture()
def sent(monkeypatch):
    from app import notifications
    from app.config import settings

    out = []
    monkeypatch.setattr(notifications, "post_in_background", lambda url, text: out.append((url, text)))
    monkeypatch.setattr(settings, "notify_webhook", "https://hooks.example/T0")
    monkeypatch.setattr(settings, "public_url", "https://co.example")
    return out


def test_a_build_that_starts_waiting_notifies_once(sent):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        bid = await _start(r, pid, ann, stop_mode="milestone")
        await driver.tick_builds(r)
        assert sent == []  # still planning
        await _finish_task((await _b(bid)).plan_task_id, text=PLAN2 + "\nSECRET-PLANNER-TEXT")
        await driver.tick_builds(r)
        await driver.tick_builds(r)
        assert sent == [("https://hooks.example/T0", 'Build "Todo" needs you: The plan is ready — read it and '
                         f"approve it\nhttps://co.example/#/builds/{bid}")]
        await _act(bid, ann, svc.approve_plan, (await _b(bid)).version)
        b = await _pump(r, bid, lambda b: b.status == "waiting")
        for _ in range(3):
            await driver.tick_builds(r)
        assert len(sent) == 2 and "Milestone 1 is done — check it and continue" in sent[1][1]
        assert not any("SECRET-PLANNER-TEXT" in t for _, t in sent)
        assert b.waiting_kind == "milestone_done"

    asyncio.run(go())


def test_no_webhook_no_notification_and_no_link_without_public_url(sent, monkeypatch):
    from app.config import settings

    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        monkeypatch.setattr(settings, "public_url", "")
        bid = await _start(r, pid, ann)
        await _finish_task((await _b(bid)).plan_task_id, text="no plan")
        await driver.tick_builds(r)
        assert sent[-1][1] == f'Build "Todo" needs you: The plan could not be read\nBuild page: #/builds/{bid}'
        monkeypatch.setattr(settings, "notify_webhook", "")
        await _act(bid, ann, svc.replan)
        await _finish_task((await _b(bid)).plan_task_id, text="still none")
        await driver.tick_builds(r)
        assert len(sent) == 1

    asyncio.run(go())


# ---- a build's runs are retried from the build ------------------------------------------------------------------

BUILD_RUN = "This run belongs to a project build. Use Try again on the build page."


async def _failed_build_run():
    r = _runner()
    pid, ann, _ = await _world()
    bid = await _to_running(r, pid, ann)
    await driver.tick_builds(r)
    run = (await _runs(bid))[0]
    for t in await _run_tasks(run.id):
        await _finish_task(t.id, text="", status=Status.FAILED, error="it broke")
    await r._advance(run.id)
    assert (await _runs(bid))[0].status == "failed"
    return bid, run.id


def test_retry_of_a_build_run_is_refused(client):
    bid, rid = asyncio.run(_failed_build_run())
    r = client.post(f"/workflows/runs/{rid}/retry")
    assert r.status_code == 409 and r.json()["detail"] == BUILD_RUN
    assert asyncio.run(_runs(bid))[0].status == "failed"


def test_retry_of_a_running_build_run_says_build_first(client):
    """A build's run not failed (still running): the build's 409 comes before "Only a failed run…" (400)."""

    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        bid = await _to_running(r, pid, ann)
        await driver.tick_builds(r)
        run = (await _runs(bid))[0]
        assert run.status != "failed"
        return run.id

    rid = asyncio.run(go())
    r = client.post(f"/workflows/runs/{rid}/retry")
    assert r.status_code == 409 and r.json()["detail"] == BUILD_RUN


def test_run_again_from_a_step_of_a_build_run_is_refused(client):
    bid, rid = asyncio.run(_failed_build_run())
    r = client.post(f"/workflows/runs/{rid}/stages/0/rerun")
    assert r.status_code == 409 and r.json()["detail"] == BUILD_RUN
    assert asyncio.run(_runs(bid))[0].status == "failed"
