"""Pause and resume a workflow run (task 3): a person's hold stops every step in flight (no failure, no
attempt), keeps the run still while held (decisions recorded, nothing started) and Resume carries on."""

import asyncio
import dataclasses
import tempfile
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import workflow_runner as wr
from app.builds import driver as build_driver
from app.constants import Status
from app.database import SessionLocal
from app.gates import codestate, executor, preflight
from app.gates.test_results import TestResult
from app.main import app
from app.models import Agent, Project, Task, WorkflowGateRun, WorkflowRun
from app.workflow_runner import LOCK_WORDS, WorkflowRunner, is_held

ANN = SimpleNamespace(id="u-ann", name="Ann", email="ann@test.local")
NAME = "rp"


class FakeWorker:
    """Mirrors the real worker's pause contract (app/worker.py): `pause` makes a queued row paused at once
    and a running one paused when its process ends (at once here, unless `wind_down`); `resume_paused`
    moves a paused row back to queued (False when it is not paused yet); `cancel` ends a paused row."""

    def __init__(self, wind_down=False):
        self.submitted, self.cancelled, self.paused, self.resumed = [], [], [], []
        self.wind_down = wind_down
        self.run_note = None

    async def submit(self, tid, prio, created):
        self.submitted.append(tid)

    async def cancel(self, tid):
        self.cancelled.append(tid)
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t is not None and t.status == Status.PAUSED:
                t.status = Status.CANCELLED
                await s.commit()

    async def pause(self, tid):
        self.paused.append(tid)
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t is not None and (t.status == Status.QUEUED
                                  or (t.status == Status.RUNNING and not self.wind_down)):
                t.status = Status.PAUSED
                await s.commit()

    async def resume_paused(self, tid):
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t is None or t.status != Status.PAUSED:
                return False
            t.status = Status.QUEUED
            await s.commit()
        self.resumed.append(tid)
        return True


def oc(outcome="passed", code=0):
    now = datetime.now(timezone.utc)
    return executor.Outcome(outcome, code, now, now, 1, TestResult(None, None, None, None, None, ()))


class Fakes:
    """Scripted executor: `script` maps a command to outcomes, "block" (forever) or an Event (wait, pass)."""

    def __init__(self):
        self.script: dict[str, list] = {}
        self.calls: list[str] = []
        self.guard: dict[str, tuple] = {}

    async def run_command(self, cmd, *, cwd, env, log_path, timeout_s, on_spawn=None):
        self.calls.append(cmd)
        queue = self.script.get(cmd) or [oc()]
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if item == "block":
            await asyncio.Event().wait()
        if isinstance(item, asyncio.Event):
            await item.wait()
            item = oc()
        now = datetime.now(timezone.utc)
        return dataclasses.replace(item, started_at=now, finished_at=now)

    async def guard_verdict(self, s, project, cmd):
        d, hits = self.guard.get(cmd, ("allow", []))
        return SimpleNamespace(decision=d, hits=[SimpleNamespace(reason=h) for h in hits])

    async def check(self, lines):
        return None

    async def code_state(self, directory):
        return "X"


@pytest.fixture
def fakes(client, monkeypatch):
    async def _no_tick():
        return None

    async def _no_builds(runner):
        return None

    monkeypatch.setattr(app.state.workflow_runner, "_tick", _no_tick)
    monkeypatch.setattr(build_driver, "tick_builds", _no_builds)
    f = Fakes()
    monkeypatch.setattr(executor, "run_command", f.run_command)
    monkeypatch.setattr(executor, "guard_verdict", f.guard_verdict)
    monkeypatch.setattr(preflight, "check", f.check)
    monkeypatch.setattr(codestate, "code_state", f.code_state)
    yield f

    async def end():  # runs this file left active never linger (nor their project locks)
        async with SessionLocal() as s:
            rows = (await s.execute(select(WorkflowRun).where(
                WorkflowRun.name == NAME, WorkflowRun.status.in_(list(wr.ACTIVE_RUN))))).scalars().all()
            for run in rows:
                run.status = "failed"
                wr._clear_hold(run)
                wr.release_project_locks(run.id)
            await s.commit()

    asyncio.run(end())


@pytest.fixture(scope="module")
def agents(client):
    tag = uuid.uuid4().hex[:8]
    names = []
    for n in ("A", "B"):
        name = f"rp-{n}-{tag}"
        r = client.post("/agents", json={"name": name, "system_prompt": "x", "default_prompt": "x"})
        assert r.status_code == 201, r.text
        names.append(name)
    return names


async def _project() -> str:
    async with SessionLocal() as s:
        p = Project(name="rp-" + uuid.uuid4().hex[:8], slug=uuid.uuid4().hex,
                    directory=tempfile.mkdtemp(prefix="rp-proj-"))
        s.add(p)
        await s.commit()
        return p.id


def gate(pid, run=("pytest -q",), name="Test"):
    return {"name": name, "kind": "gate", "project": pid, "run": list(run), "retry": None,
            "before": [], "timeout_min": 1}


def dev(a, name="Dev", after=None):
    st = {"name": name, "items": [{"agent": a, "prompt": "do {{input}}"}]}
    if after is not None:
        st["after"] = list(after)
    return st


def sign(name="Sign", after=None):
    st = {"name": name, "kind": "approval", "message": "ok?", "before": []}
    if after is not None:
        st["after"] = list(after)
    return st


async def _make_run(stages, pids=(), budget=None) -> str:
    async with SessionLocal() as s:
        run = WorkflowRun(workflow_id="w", name=NAME, input="the input", stages=stages,
                          project_ids=list(pids), status="pending", current_stage=0, budget_usd=budget)
        s.add(run)
        await s.commit()
        return run.id


async def _run(rid) -> WorkflowRun:
    async with SessionLocal() as s:
        return await s.get(WorkflowRun, rid)


async def _rows(rid) -> list:
    async with SessionLocal() as s:
        return (await s.execute(select(WorkflowGateRun).where(WorkflowGateRun.run_id == rid))).scalars().all()


async def _tasks(rid, stage=None) -> list:
    async with SessionLocal() as s:
        q = select(Task).where(Task.workflow_run_id == rid)
        if stage is not None:
            q = q.where(Task.stage_index == stage)
        return (await s.execute(q.order_by(Task.created_at))).scalars().all()


async def _set_tasks(rid, stage, status, **kw):
    async with SessionLocal() as s:
        for t in (await s.execute(select(Task).where(Task.workflow_run_id == rid,
                                                     Task.stage_index == stage))).scalars().all():
            t.status = status
            for k, v in kw.items():
                setattr(t, k, v)
        await s.commit()


async def _finish_tasks(rid, stage, **kw):
    await _set_tasks(rid, stage, Status.COMPLETED, result_text="out", **kw)


async def settle(runner, timeout=10.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while True:
        live = [t for t in runner._gates.values() if not t.done()]
        if not live:
            await asyncio.sleep(0)
            if not [t for t in runner._gates.values() if not t.done()]:
                return
            continue
        left = end - loop.time()
        assert left > 0, "gate did not settle"
        await asyncio.wait(live, timeout=left)


async def wait_for(pred, timeout=5.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        assert loop.time() < end, "condition not met in time"
        await asyncio.sleep(0.01)


def has(run, s):
    return any(s in x["text"] for x in run.log or [])


def line(run, s):
    return next(x for x in run.log or [] if s in x["text"])


def only_runs(runner, rids):
    """`_tick` advances only these runs (other files' runs are not this test's business)."""
    orig = runner._advance

    async def adv(rid, first=False):
        if rid in rids:
            return await orig(rid, first)

    runner._advance = adv


# ---------------------------------------------------------------------------


def test_pause_kills_gate_without_a_row_and_resume_reruns_it(fakes):
    fakes.script["slow"] = ["block", oc()]

    async def go():
        pid = await _project()
        rid = await _make_run([gate(pid, run=("slow",))], [pid])
        r = WorkflowRunner(FakeWorker(), 999)
        await r.start_run(rid)
        await wait_for(lambda: (rid, 0) in r._procs)
        before = await _run(rid)
        before_attempt = before.stage_state["0"].get("attempt", 0)
        old_handout = before.stage_state["0"]["handout"]
        await r.pause_run(rid, ANN)
        assert r._gates == {} and await _rows(rid) == []
        assert wr._PROJECT_LOCKS == {} or all(o[0] != rid for o in wr._PROJECT_LOCKS.values())
        run = await _run(rid)
        st = run.stage_state["0"]
        assert st["status"] == "waiting" and st.get("attempt", 0) == before_attempt
        assert st["handout"] != old_handout and st.get("reason") is None
        assert run.status == "running" and is_held(run)
        assert run.held_by_id == "u-ann" and run.held_by_name == "Ann" and run.held_at is not None
        assert has(run, "Paused by Ann") and "Test" in (line(run, "Paused by Ann").get("details") or "")
        await r._advance(rid)  # a tick while held starts nothing
        await settle(r)
        assert fakes.calls == ["slow"]
        await r.resume_run(rid, ANN)
        await settle(r)
        run = await _run(rid)
        assert fakes.calls == ["slow", "slow"] and run.status == "completed"
        assert has(run, "Resumed by Ann") and not is_held(run)
        assert [x.outcome for x in await _rows(rid)] == ["passed"]

    asyncio.run(go())


def test_pause_stops_agent_tasks_and_resume_queues_them_again(fakes, agents):
    a, b = agents

    async def go():
        rid = await _make_run([{"name": "Dev", "items": [{"agent": a, "prompt": "x"}, {"agent": b, "prompt": "y"}]}])
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        await r.start_run(rid)
        task_ids = [t.id for t in await _tasks(rid, 0)]
        assert len(task_ids) == 2
        await _set_tasks(rid, 0, Status.RUNNING)  # running when the pause lands
        await r.pause_run(rid, ANN)
        run = await _run(rid)
        assert sorted(w.paused) == sorted(task_ids) and w.cancelled == [] and run.status != "failed"
        assert {t.status for t in await _tasks(rid, 0)} == {Status.PAUSED}
        assert run.stage_state["0"]["status"] == "running" and run.stage_state["0"].get("attempt", 0) == 0
        assert all(tid in (line(run, "Paused by Ann").get("details") or "") for tid in task_ids)
        submitted = list(w.submitted)
        await r._advance(rid)
        assert w.submitted == submitted and w.resumed == []
        await r.resume_run(rid, ANN)
        assert sorted(w.resumed) == sorted(task_ids)
        assert {t.status for t in await _tasks(rid, 0)} == {Status.QUEUED}
        assert len(await _tasks(rid, 0)) == 2  # the same steps carry on, none created again
        await _finish_tasks(rid, 0)
        await r._advance(rid)
        assert (await _run(rid)).status == "completed"

    asyncio.run(go())


def test_resume_right_after_pause_waits_for_the_pause_to_finish(fakes, agents):
    """Backlog D: Resume landing while Pause's after-lock part (stopping tasks) is still at work waits for it:
    the pause never stops a task of the resumed run, so every step ends queued again with the run not held."""
    a, b = agents

    class SlowPause(FakeWorker):
        def __init__(self):
            super().__init__()
            self.gate = asyncio.Event()
            self.in_pause = asyncio.Event()

        async def pause(self, tid):
            self.in_pause.set()
            await self.gate.wait()
            await super().pause(tid)

    async def go():
        rid = await _make_run([{"name": "Dev", "items": [{"agent": a, "prompt": "x"}, {"agent": b, "prompt": "y"}]}])
        w = SlowPause()
        r = WorkflowRunner(w, 999)
        await r.start_run(rid)
        task_ids = [t.id for t in await _tasks(rid, 0)]
        await _set_tasks(rid, 0, Status.RUNNING)
        pausing = asyncio.create_task(r.pause_run(rid, ANN))
        await asyncio.wait_for(w.in_pause.wait(), 5)
        resuming = asyncio.create_task(r.resume_run(rid, ANN))
        for _ in range(20):
            await asyncio.sleep(0.01)
        assert is_held(await _run(rid)) and not resuming.done()  # Resume waits for Pause
        w.gate.set()
        await asyncio.wait_for(asyncio.gather(pausing, resuming), 5)
        assert not is_held(await _run(rid))
        assert sorted(w.resumed) == sorted(task_ids)
        assert {t.status for t in await _tasks(rid, 0)} == {Status.QUEUED}

    asyncio.run(go())


def test_tick_forgets_pause_resume_locks_of_runs_no_longer_active(fakes, agents):
    """Fix round 1: the per-run Pause / Resume locks are pruned like the run locks (a held one is kept)."""

    async def go():
        r = WorkflowRunner(FakeWorker(), 999)

        async def no_advance(rid, first=False):
            return None

        r._advance = no_advance
        live = await _make_run([dev(agents[0])])
        async with SessionLocal() as s:
            (await s.get(WorkflowRun, live)).status = "running"
            await s.commit()
        gone, busy = uuid.uuid4().hex, uuid.uuid4().hex
        for rid in (live, gone, busy):
            r._hold_lock(rid)
        await r._hold_lock(busy).acquire()
        await r._tick()
        assert gone not in r._hold_locks and gone not in r._hold_lock_loops
        assert live in r._hold_locks and busy in r._hold_locks and busy in r._hold_lock_loops
        r._hold_lock(busy).release()
        await r._tick()
        assert busy not in r._hold_locks

    asyncio.run(go())


def test_pause_twice_and_pause_finished_are_refused(fakes, agents):
    async def go():
        r = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        with pytest.raises(ValueError, match="not paused"):
            await r.resume_run(rid, ANN)
        await r.pause_run(rid, ANN)
        with pytest.raises(ValueError, match="already paused"):
            await r.pause_run(rid, ANN)
        done = await _make_run([])
        await r.start_run(done)
        assert (await _run(done)).status == "completed"
        with pytest.raises(ValueError, match="already finished"):
            await r.pause_run(done, ANN)
        with pytest.raises(ValueError, match="already finished"):
            await r.resume_run(done, ANN)
        with pytest.raises(LookupError):
            await r.pause_run("nope", ANN)
        with pytest.raises(LookupError):
            await r.resume_run("nope", ANN)

    asyncio.run(go())


def test_decisions_on_a_held_run_are_recorded_but_start_nothing(fakes, agents):
    a, b = agents
    fakes.guard["x"] = ("approve", ["touches the network"])

    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        # approval waiting, then an agent step
        rid = await _make_run([sign(), dev(a, "Build")])
        await r.start_run(rid)
        assert (await _run(rid)).stage_state["0"]["status"] == "waiting_approval"
        await r.pause_run(rid, ANN)
        await r.approve_stage(rid, 0, ANN)
        run = await _run(rid)
        assert run.stage_state["0"]["status"] == "approved" and has(run, "approved by Ann")
        assert w.submitted == [] and await _tasks(rid, 1) == [] and is_held(run)
        # a run held on its spending limit
        rb = await _make_run([dev(a), dev(b, "Two")], budget=1.0)
        await r.start_run(rb)
        await _finish_tasks(rb, 0, total_cost_usd=1.0)
        await r._advance(rb)
        assert (await _run(rb)).stage_state["1"]["status"] == "budget"
        await r.pause_run(rb, ANN)
        n = len(w.submitted)
        await r.raise_budget(rb, 5.0, ANN)
        run = await _run(rb)
        assert run.budget_usd == 5.0 and len(w.submitted) == n and await _tasks(rb, 1) == []
        # a gate waiting for "Allow and run"
        pid = await _project()
        rg = await _make_run([gate(pid, run=("x",))], [pid])
        await r.start_run(rg)
        await settle(r)
        assert (await _run(rg)).stage_state["0"]["status"] == "needs_approval"
        await r.pause_run(rg, ANN)
        await r.allow_gate(rg, 0, ANN)
        await settle(r)
        run = await _run(rg)
        assert run.stage_state["0"]["status"] == "waiting" and run.stage_state["0"]["allowed"] is True
        assert (rg, 0) not in r._gates and fakes.calls == []
        # ticks start nothing either
        only_runs(r, {rid, rb, rg})
        await r._tick()
        await settle(r)
        assert w.submitted[n:] == [] and fakes.calls == [] and await _tasks(rid, 1) == []
        # Resume: the work carries on
        await r.resume_run(rid, ANN)
        t1 = await _tasks(rid, 1)
        assert len(t1) == 1 and t1[0].id in w.submitted
        await r.resume_run(rb, ANN)
        t2 = await _tasks(rb, 1)
        assert len(t2) == 1 and t2[0].id in w.submitted
        await r.resume_run(rg, ANN)
        await settle(r)
        assert fakes.calls == ["x"] and (await _run(rg)).status == "completed"

    asyncio.run(go())


def test_completed_task_at_resume_marks_step_done(fakes, agents):
    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        await r.pause_run(rid, ANN)
        await _finish_tasks(rid, 0)  # it finished just as the pause landed: it keeps its result
        await r.resume_run(rid, ANN)
        run = await _run(rid)
        assert w.resumed == [] and run.stage_state["0"]["status"] == "done" and run.status == "completed"

    asyncio.run(go())


def test_step_still_winding_down_at_resume_is_queued_once_it_parks(fakes, agents):
    async def go():
        w = FakeWorker(wind_down=True)
        r = WorkflowRunner(w, 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        [t] = await _tasks(rid, 0)
        await _set_tasks(rid, 0, Status.RUNNING)
        await r.pause_run(rid, ANN)
        assert w.paused == [t.id] and (await _tasks(rid, 0))[0].status == Status.RUNNING  # still stopping
        await r.resume_run(rid, ANN)  # resume_paused answers False: not an error
        assert w.resumed == [] and not is_held(await _run(rid))
        await _set_tasks(rid, 0, Status.PAUSED)  # the worker parks it once its process ended
        await r._advance(rid)  # the next tick queues it again: never left stranded
        assert w.resumed == [t.id] and (await _tasks(rid, 0))[0].status == Status.QUEUED
        await r._advance(rid)
        assert w.resumed == [t.id]
        assert (await _run(rid)).status == "running"

    asyncio.run(go())


def test_resume_waits_for_a_lock_another_run_took(fakes):
    fakes.script["slow"] = ["block", oc()]

    async def go():
        ev = asyncio.Event()  # B's command ends when this is set
        fakes.script["other"] = [ev]
        pid = await _project()
        r = WorkflowRunner(FakeWorker(), 999)
        a = await _make_run([gate(pid, run=("slow",))], [pid])
        b = await _make_run([gate(pid, run=("other",))], [pid])
        await r.start_run(a)
        await wait_for(lambda: (a, 0) in r._procs)
        await r.pause_run(a, ANN)
        await r.start_run(b)
        await wait_for(lambda: (b, 0) in r._procs)  # B took the folder A let go of
        await r.resume_run(a, ANN)
        await settle_one(r, a)
        run = await _run(a)
        st = run.stage_state["0"]
        assert st["status"] == "held" and st["reason"] == LOCK_WORDS and run.status != "failed"
        ev.set()
        await settle(r)
        assert (await _run(b)).status == "completed"
        await r._advance(a)
        await settle(r)
        run = await _run(a)
        assert run.status == "completed" and fakes.calls == ["slow", "other", "slow"]

    asyncio.run(go())


async def settle_one(r, rid):
    t = r._gates.get((rid, 0))
    if t is not None:
        await asyncio.wait([t], timeout=5)


def test_held_run_stays_put_after_a_fresh_runner(fakes, agents):
    fakes.script["slow"] = ["block", oc()]

    async def go():
        pid = await _project()
        r1 = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([dev(agents[0], after=[]), gate(pid, run=("slow",)) | {"after": []}], [pid])
        await r1.start_run(rid)
        await wait_for(lambda: (rid, 1) in r1._procs)
        await r1.pause_run(rid, ANN)
        r2 = WorkflowRunner(FakeWorker(), 999)  # a server restart: nothing live, the hold kept
        only_runs(r2, {rid})
        await r2._tick()
        await settle(r2)
        assert r2._gates == {} and r2.worker.submitted == [] and r2.worker.resumed == []
        run = await _run(rid)
        assert is_held(run) and fakes.calls == ["slow"]
        assert {t.status for t in await _tasks(rid, 0)} == {Status.PAUSED}

    asyncio.run(go())


def test_cancel_a_held_run_ends_it_and_its_paused_tasks(fakes, agents):
    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        tids = [t.id for t in await _tasks(rid, 0)]
        await r.pause_run(rid, ANN)
        assert await r.cancel_run(rid)
        run = await _run(rid)
        assert run.status == "failed" and run.held_at is None and run.held_by_id is None
        assert w.cancelled == tids and {t.status for t in await _tasks(rid, 0)} == {Status.CANCELLED}

    asyncio.run(go())


def test_reject_on_a_held_run_ends_the_hold_and_the_paused_branch(fakes, agents):
    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        rid = await _make_run([dev(agents[0], after=[]), sign(after=[])])
        await r.start_run(rid)
        tids = [t.id for t in await _tasks(rid, 0)]
        assert len(tids) == 1 and (await _run(rid)).stage_state["1"]["status"] == "waiting_approval"
        await r.pause_run(rid, ANN)
        await r.reject_stage(rid, 1, ANN, "not now")
        run = await _run(rid)
        assert run.status == "failed" and not is_held(run)
        assert w.cancelled == tids and (await _tasks(rid, 0))[0].status == Status.CANCELLED

    asyncio.run(go())


def test_approve_with_refuse_held_raises_on_a_held_run(fakes, agents):
    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        rid = await _make_run([sign(), dev(agents[0])])
        await r.start_run(rid)
        await r.pause_run(rid, ANN)
        with pytest.raises(ValueError, match="paused by a person"):
            await r.approve_stage(rid, 0, ANN, refuse_held=True)
        assert (await _run(rid)).stage_state["0"]["status"] == "waiting_approval"
        await r.resume_run(rid, ANN)
        await r.approve_stage(rid, 0, ANN, refuse_held=True)
        assert (await _run(rid)).stage_state["0"]["status"] == "approved" and len(await _tasks(rid, 1)) == 1

    asyncio.run(go())


def test_runner_wires_the_worker_run_note(fakes, agents):
    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        assert w.run_note == r.note
        rid = await _make_run([dev(agents[0])])
        await r.note(rid, "Dev: started a new conversation", "no session to continue")
        run = await _run(rid)
        assert line(run, "started a new conversation")["details"] == "no session to continue"
        await r.note("nope", "x")  # an unknown run: nothing, no error

    asyncio.run(go())


async def settle_all(runner, timeout=10.0):
    """The live gates and the advance a gate task runs after it ends (it creates the fix task)."""
    await settle(runner, timeout)
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    me = asyncio.current_task()
    while True:
        others = [t for t in asyncio.all_tasks() if t is not me and not t.done()]
        if not others:
            return
        assert loop.time() < end, "tasks did not settle"
        await asyncio.wait(others, timeout=end - loop.time())


def owners(rid):
    return sorted(o for o in wr._PROJECT_LOCKS.values() if o[0] == rid)


def test_resumed_fix_task_waits_for_the_folder_another_run_took(fakes):
    fakes.script["chk"] = [oc("failed", 1), oc()]

    async def go():
        ev = asyncio.Event()  # B's command ends when this is set
        fakes.script["other"] = [ev]
        pid = await _project()
        async with SessionLocal() as s:
            fixer = Agent(name=f"rp-fix-{uuid.uuid4().hex[:8]}", system_prompt="x", default_prompt="x",
                          project_id=pid)
            s.add(fixer)
            await s.commit()
            fixer_name = fixer.name
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        a = await _make_run([gate(pid, run=("chk",)) | {"fix": {"agent": fixer_name, "rounds": 2}}], [pid])
        b = await _make_run([gate(pid, run=("other",))], [pid])
        await r.start_run(a)
        await settle_all(r)
        st = (await _run(a)).stage_state["0"]
        [t] = await _tasks(a, 0)
        assert st["status"] == "fixing" and st["fix_task"] == t.id and owners(a) == [(a, 0)]
        fail_reason = st.get("reason")
        await _set_tasks(a, 0, Status.RUNNING)
        await r.pause_run(a, ANN)
        assert w.paused == [t.id] and owners(a) == []
        await r.start_run(b)
        await wait_for(lambda: (b, 0) in r._procs)  # B took the folder while A was paused
        await r.resume_run(a, ANN)
        run = await _run(a)
        st = run.stage_state["0"]
        assert w.resumed == [] and (await _tasks(a, 0))[0].status == Status.PAUSED  # the fixer stays parked
        assert st["status"] == "held" and st["reason"] == LOCK_WORDS and st["lock_wait"] and st["fix_task"] == t.id
        assert run.status == "running" and not is_held(run) and owners(a) == []
        await r._advance(a)  # still busy: still parked, no new fix task, no gate run
        assert w.resumed == [] and len(await _tasks(a, 0)) == 1 and fakes.calls == ["chk", "other"]
        ev.set()
        await settle_all(r)
        assert (await _run(b)).status == "completed"
        await r._advance(a)  # the folder is free: the same fixer carries on, holding the lock
        st = (await _run(a)).stage_state["0"]
        assert w.resumed == [t.id] and (await _tasks(a, 0))[0].status == Status.QUEUED
        assert st["status"] == "fixing" and st.get("reason") == fail_reason and "lock_wait" not in st
        assert owners(a) == [(a, 0)] and len(await _tasks(a, 0)) == 1
        await _finish_tasks(a, 0)
        await r._advance(a)
        await settle_all(r)
        run = await _run(a)
        assert run.status == "completed" and fakes.calls == ["chk", "other", "chk"]

    asyncio.run(go())


# ---- fix wave (final review) -------------------------------------------------------------------------


def test_spent_counts_a_paused_steps_cost(fakes, agents):
    """I3: what a paused (or resumed, still running) step's stopped segments cost counts for the run's
    budget; once the step ended it is in its total_cost_usd (counted there, once)."""

    async def go():
        r = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([dev(agents[0])], budget=5.0)
        await r.start_run(rid)
        await _set_tasks(rid, 0, Status.PAUSED, recovery={"paused": True, "spent_before": 0.3})
        async with SessionLocal() as s:
            assert abs(await wr._spent(s, await s.get(WorkflowRun, rid)) - 0.3) < 1e-9
        await _set_tasks(rid, 0, Status.RUNNING)
        async with SessionLocal() as s:
            assert abs(await wr._spent(s, await s.get(WorkflowRun, rid)) - 0.3) < 1e-9
        await _set_tasks(rid, 0, Status.COMPLETED, total_cost_usd=0.5, recovery={"paused": True, "spent_before": 0.0})
        async with SessionLocal() as s:
            assert abs(await wr._spent(s, await s.get(WorkflowRun, rid)) - 0.5) < 1e-9

    asyncio.run(go())


def test_reserved_counts_a_paused_or_resumed_steps_remaining_cap(fakes, agents):
    """Backlog B: a paused step (and a resumed one, running again) holds what is left of its cap (cap minus
    its paused segments' cost, which _spent already counts) for side-by-side steps' budget."""

    async def go():
        r = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([dev(agents[0])], budget=5.0)
        await r.start_run(rid)
        for st in (Status.PAUSED, Status.RUNNING, Status.QUEUED):
            await _set_tasks(rid, 0, st, max_budget_usd=1.0, total_cost_usd=None,
                             recovery={"paused": True, "spent_before": 0.3})
            async with SessionLocal() as s:
                assert abs(await wr._reserved(s, await s.get(WorkflowRun, rid)) - 0.7) < 1e-9, st
        await _set_tasks(rid, 0, Status.PAUSED, recovery={"paused": True, "spent_before": 1.2})
        async with SessionLocal() as s:  # nothing left of its cap: it holds nothing
            assert await wr._reserved(s, await s.get(WorkflowRun, rid)) == 0.0
        await _set_tasks(rid, 0, Status.RUNNING, recovery=None)
        async with SessionLocal() as s:  # a step never paused: its whole cap
            assert abs(await wr._reserved(s, await s.get(WorkflowRun, rid)) - 1.0) < 1e-9

    asyncio.run(go())


def test_resume_queues_only_the_current_attempts_paused_steps(fakes, agents):
    """M2: a paused task of an older attempt of the step is not queued again at the next tick."""

    async def go():
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        [t] = await _tasks(rid, 0)
        await _set_tasks(rid, 0, Status.PAUSED, stage_attempt=0)
        async with SessionLocal() as s:  # the step moved on to attempt 1 (its new task runs)
            run = await s.get(WorkflowRun, rid)
            wr._put_state(run, 0, {**wr.get_state(run, 0), "attempt": 1})
            await s.commit()
        await r._advance(rid)
        assert t.id not in w.resumed

    asyncio.run(go())


def test_auto_retry_waits_for_a_paused_sibling(fakes, agents):
    """M2: a failed task with a paused sibling: the step's auto-retry waits (the paused one is in flight)."""
    a, b = agents

    async def go():
        r = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([{"name": "Dev", "auto_retry": True,
                                "items": [{"agent": a, "prompt": "x"}, {"agent": b, "prompt": "y"}]}])
        await r.start_run(rid)
        t1, t2 = await _tasks(rid, 0)
        async with SessionLocal() as s:
            for tid, st in ((t1.id, Status.FAILED), (t2.id, Status.PAUSED)):
                (await s.get(Task, tid)).status = st
            await s.commit()
        async with SessionLocal() as s:
            run = await s.get(WorkflowRun, rid)
            assert r._auto_retry_due(run, 0, wr.get_state(run, 0), [Status.FAILED, Status.PAUSED])
            await r._watch(s, run, 0, wr._Post())
            assert wr._attempt(run, 0) == 0 and run.status != "failed"  # waits for the paused sibling

    asyncio.run(go())


def test_held_by_name_is_cut_to_the_column(fakes, agents):
    """M5: a long email as the name fits held_by_name (200)."""
    long_email = "x" * 300 + "@test.local"

    async def go():
        r = WorkflowRunner(FakeWorker(), 999)
        rid = await _make_run([dev(agents[0])])
        await r.start_run(rid)
        await r.pause_run(rid, SimpleNamespace(id="u-long", email=long_email))
        run = await _run(rid)
        assert run.held_by_name == long_email[:200]

    asyncio.run(go())
