"""A project build driven by one of the person's saved workflows (template "custom"): the build keeps a copy of the
workflow's stages at Start, and every milestone runs that copy with the build's project, test command and budget.
Driven through the service and the driver with a fake worker (the build driver tests' harness)."""

import asyncio
import tempfile
import uuid

import pytest
from sqlalchemy import func, select

from app.builds import driver
from app.builds import service as svc
from app.builds.plan import milestone_input
from app.database import SessionLocal
from app.models import Agent, Project, ProjectBuild, ProjectMember, Task, User, Workflow
from app.workflow_templates import COMMIT_NOTE
from test_builds_driver import (  # noqa: F401 - _env is an autouse fixture
    PLAN2,
    _act,
    _b,
    _env,
    _finish_task,
    _hidden,
    _pump,
    _runner,
    _runs,
    _world,
)
from test_gates_runner import fakes  # noqa: F401 - fixture

NO_INPUT = "This workflow never uses the run input ({{input}}), so a milestone's text would never reach it."


def _uid():
    return uuid.uuid4().hex[:8]


async def _saved(who, budget=2.0, description="Write it, then check it", **over) -> dict:
    """Two agents (one in another project, where `who` is a contributor) and a saved workflow using them: an agent
    step by name, a Test gate, a Lint gate (both on the other project) and a check step by id.
    {wf, writer, checker, other}."""
    tag = _uid()
    async with SessionLocal() as s:
        other = Project(name=f"sw-{tag}", slug=f"sw-{tag}", directory=tempfile.mkdtemp(prefix="sw-"))
        s.add(other)
        await s.flush()
        if who:
            s.add(ProjectMember(project_id=other.id, subject_type="user", subject_id=who, role="contributor"))
        writer = Agent(name=f"Writer-{tag}", system_prompt="x", project_id=other.id)
        checker = Agent(name=f"Checker-{tag}", system_prompt="x", project_id=None)
        s.add_all([writer, checker])
        await s.flush()
        stages = [
            {"name": "Write", "items": [{"agent": writer.name, "prompt": f"Build this: {{{{input}}}}\n{COMMIT_NOTE}"}]},
            {"name": "Test", "kind": "gate", "run": ["make test"], "project": other.id, "before": [], "retry": None,
             "timeout_min": 60},
            {"name": "Lint", "kind": "gate", "run": ["ruff check"], "project": other.id, "before": [],
             "retry": None, "timeout_min": 60},
            {"name": "Check", "items": [{"agent": checker.id, "prompt": "Check {{prev}}"}]},
        ]
        wf = Workflow(name=f"My flow {tag}", description=description, stages=over.get("stages", stages),
                      budget_usd=budget)
        s.add(wf)
        await s.commit()
        return {"wf": wf.id, "name": wf.name, "writer": writer, "checker": checker, "other": other.id}


async def _start(r, pid, uid, workflow_id, **kw):
    kw.setdefault("stop_mode", "ends")
    async with SessionLocal() as s:
        b, fx = await svc.start_build(s, await s.get(User, uid), await s.get(Project, pid), title="Todo",
                                      goal="A small todo app.", workflow_id=workflow_id, **kw)
        await s.commit()
        bid = b.id
    await svc.apply_effects(fx, r.worker, r)
    return bid


async def _start_error(pid, uid, **kw) -> svc.BuildError:
    async with SessionLocal() as s:
        with pytest.raises(svc.BuildError) as e:
            await svc.start_build(s, await s.get(User, uid), await s.get(Project, pid), title="Todo",
                                  goal="A small todo app.", **kw)
        await s.rollback()
    return e.value


async def _to_running(r, pid, uid, workflow_id, plan=PLAN2, **kw):
    bid = await _start(r, pid, uid, workflow_id, **kw)
    await _finish_task((await _b(bid)).plan_task_id, text=plan, cost=0.3)
    await driver.tick_builds(r)
    b = await _b(bid)
    assert b.status == "plan_ready", (b.status, b.waiting_reason)
    await _act(bid, uid, svc.approve_plan, b.version)
    return bid


async def _agent_names(pid) -> set[str]:
    async with SessionLocal() as s:
        return set((await s.execute(select(Agent.name).where(Agent.project_id == pid))).scalars().all())


def test_start_keeps_a_copy_and_makes_only_the_build_roles(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _start(r, pid, ann, w["wf"], template="ui")  # the template is ignored
        b = await _b(bid)
        async with SessionLocal() as s:
            saved = await s.get(Workflow, w["wf"])
            assert b.template == "custom" and b.source_workflow_id == w["wf"] and b.source_name == w["name"]
            pinned = [dict(st) for st in saved.stages]
            pinned[0] = {**pinned[0], "items": [{**pinned[0]["items"][0], "agent": w["writer"].id}]}
            assert b.source_stages == pinned and b.source_budget_usd == 2.0  # the copy names agents by id
            plan = await s.get(Task, b.plan_task_id)
        assert await _agent_names(pid) == {"Planner", "Reviewer"}  # no copies of the workflow's agents
        assert f"\"{w['name']}\" run (Write it, then check it)" in plan.prompt
        hidden = await _hidden(bid)
        assert hidden.name == f"{w['name']} (build: Todo)" and hidden.budget_usd == 2.0
        names = [st["name"] for st in hidden.stages]
        assert names == ["Write", "Lint", "Check"]  # no test command yet: the Test gate is left out
        write, lint, check = hidden.stages
        assert write["items"][0]["agent"] == w["writer"].id and check["items"][0]["agent"] == w["checker"].id
        assert write["items"][0]["prompt"] == f"Build this: {{{{input}}}}\n{COMMIT_NOTE}"  # as written
        assert lint["project"] == pid and lint["run"] == ["ruff check"]
        async with SessionLocal() as s:
            out = await svc.build_agents(s, await s.get(ProjectBuild, bid))
        assert [a["role"] for a in out] == ["Planner", "Reviewer"]

    asyncio.run(go())


def test_planning_prompt_without_a_description_says_a_saved_workflow(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann, description=None)
        b = await _b(await _start(r, pid, ann, w["wf"]))
        async with SessionLocal() as s:
            plan = await s.get(Task, b.plan_task_id)
        assert f"\"{w['name']}\" run (a saved workflow)" in plan.prompt

    asyncio.run(go())


def test_milestones_run_the_copy_even_after_the_workflow_is_edited_and_deleted(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann, budget=2.0)
        bid = await _to_running(r, pid, ann, w["wf"], budget_usd=10.0)
        async with SessionLocal() as s:
            saved = await s.get(Workflow, w["wf"])
            saved.stages = [{"name": "Other", "items": [{"agent": w["checker"].id, "prompt": "{{input}}"}]}]
            saved.budget_usd = 50.0
            await s.commit()
            await s.delete(await s.get(Workflow, w["wf"]))
            await s.commit()
        await driver.tick_builds(r)
        runs = await _runs(bid)
        assert len(runs) == 1
        run, b = runs[0], await _b(bid)
        assert [st["name"] for st in run.stages] == ["Write", "Test", "Lint", "Check"]
        test, lint = run.stages[1], run.stages[2]
        assert test["run"] == ["pytest -q"] and test["project"] == pid
        assert lint["run"] == ["ruff check"] and lint["project"] == pid
        assert run.stages[0]["items"][0]["agent"] == w["writer"].id
        assert run.input == milestone_input(b, 0)
        assert run.budget_usd == pytest.approx(2.0)  # the smaller of the workflow's 2.00 and what is left
        assert set(run.project_ids) >= {pid}
        b = await _pump(r, bid, lambda b: b.milestones[0]["status"] == "done")
        assert len(await _runs(bid)) == 2
        assert (await _b(bid)).source_name == w["name"]

    asyncio.run(go())


def test_milestone_run_budget_is_capped_by_what_is_left(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann, budget=5.0)
        bid = await _to_running(r, pid, ann, w["wf"], budget_usd=1.0)
        await driver.tick_builds(r)
        assert (await _runs(bid))[0].budget_usd == pytest.approx(1.0 - 0.3)

    asyncio.run(go())


def test_a_deleted_agent_makes_the_milestone_fail_to_start(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        async with SessionLocal() as s:
            await s.delete(await s.get(Agent, w["writer"].id))
            await s.commit()
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "milestone_failed"
        assert b.waiting_reason == f"Milestone 1 could not start: Unknown agent in stage 'Write': {w['writer'].id}"
        assert b.milestones[0]["status"] == "failed" and await _runs(bid) == []

    asyncio.run(go())


def test_final_review_uses_the_projects_reviewer(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"],
                                plan='```json\n{"test_command": "", "milestones": [{"title": "One", "goal": "g", '
                                     '"done_when": "d"}]}\n```')
        b = await _pump(r, bid, lambda b: b.status == "final_review")
        async with SessionLocal() as s:
            task = await s.get(Task, b.final_task_id)
            reviewer = await s.get(Agent, task.agent_id)
        assert reviewer.name == "Reviewer" and reviewer.project_id == pid
        run = (await _runs(bid))[0]
        assert [st["name"] for st in run.stages] == ["Write", "Lint", "Check"]  # no test command: no Test gate

    asyncio.run(go())


def test_start_refusals(client):
    async def go():
        pid, ann, _ = await _world()
        e = await _start_error(pid, ann, workflow_id="nope")
        assert (e.status_code, e.detail) == (404, "Workflow not found")
        # a build's own hidden row is not a saved workflow
        r = _runner()
        w = await _saved(ann)
        hidden = (await _hidden(await _start(r, pid, ann, w["wf"]))).id
        e = await _start_error(pid, ann, workflow_id=hidden)
        assert (e.status_code, e.detail) == (404, "Workflow not found")
        # never uses {{input}} (a gate's command or {{prev}} does not count)
        quiet = await _saved(ann, stages=[{"name": "Write", "items": [{"agent": w["checker"].id, "prompt": "Go {{prev}}"}]}])
        e = await _start_error(pid, ann, workflow_id=quiet["wf"])
        assert (e.status_code, e.detail) == (400, NO_INPUT)
        # its stages do not validate
        bad = await _saved(ann, stages=[
            {"name": "A", "items": [{"agent": w["checker"].id, "prompt": "{{input}}"}]},
            {"name": "B", "items": [{"agent": w["checker"].id, "prompt": "x"}], "after": [5]}])
        e = await _start_error(pid, ann, workflow_id=bad["wf"])
        assert e.status_code == 400 and "Step 2 waits for step 6, which does not exist." in e.detail
        gone = await _saved(ann, stages=[{"name": "A", "items": [{"agent": "No-such-agent-x", "prompt": "{{input}}"}]}])
        e = await _start_error(pid, ann, workflow_id=gone["wf"])
        assert (e.status_code, e.detail) == (400, "Unknown agent in stage 'A': No-such-agent-x")
        # "custom" is never a template by itself
        e = await _start_error(pid, ann, template="custom")
        assert e.status_code == 422
        async with SessionLocal() as s:
            n = (await s.execute(select(func.count()).select_from(ProjectBuild).where(
                ProjectBuild.project_id == pid))).scalar()
        assert n == 1  # only the build that started

    asyncio.run(go())


def test_dropping_the_test_gate_keeps_the_step_order_of_a_workflow_with_waits(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        cid = w["checker"].id
        stages = [
            {"name": "Write", "items": [{"agent": cid, "prompt": "{{input}}"}], "max_parallel": 3},
            {"name": "Docs", "items": [{"agent": cid, "prompt": "docs"}], "after": [0]},
            {"name": "Test", "kind": "gate", "run": ["make test"], "project": w["other"], "after": [0]},
            {"name": "Check", "items": [{"agent": cid, "prompt": "check"}], "after": [1, 2]},
            {"name": "Ship", "items": [{"agent": cid, "prompt": "ship"}]},
        ]
        flow = await _saved(ann, stages=stages)
        hidden = await _hidden(await _start(r, pid, ann, flow["wf"]))
        assert [st["name"] for st in hidden.stages] == ["Write", "Docs", "Check", "Ship"]
        assert [st.get("after") for st in hidden.stages] == [None, [0], [0, 1], None]
        assert hidden.stages[0]["max_parallel"] == 3

    asyncio.run(go())


def test_uses_input_looks_at_agent_prompts_only():
    from app.gates.spec import uses_input

    assert uses_input([{"name": "A", "items": [{"agent": "x", "prompt": "Do {{input}} now"}]}])
    assert not uses_input([{"name": "A", "items": [{"agent": "x", "prompt": "Do {{input.x}} {{prev}}"}]}])
    assert not uses_input([{"name": "{{input}}", "kind": "gate", "run": ["echo {{input}}"]},
                           {"name": "A", "kind": "approval", "message": "{{input}}"}])
    assert not uses_input([]) and not uses_input(None)


# ---- stage references when the Test step is left out (fix round 1) -------------------------------------------------


GONE = "(no test step in this run)"


def _builtin_expected(key: str, include: bool) -> list[str]:
    """The prompts a built-in build had before references were renumbered: the template's, commit note replaced,
    the Test step left out without tests."""
    from app.builds.setup import BUILD_COMMIT_NOTE
    from app.workflow_templates import TEMPLATES as WF

    out = []
    for st in WF[key]["stages"]:
        if st.get("kind") == "gate" and st["name"] == "Test" and not include:
            continue
        out += [i["prompt"].replace(COMMIT_NOTE, BUILD_COMMIT_NOTE) for i in st.get("items") or []]
    return out


def _prompts(stages) -> list[str]:
    return [i["prompt"] for st in stages for i in st.get("items") or []]


@pytest.mark.parametrize("key", ["planned", "software", "ui"])
@pytest.mark.parametrize("include", [True, False])
def test_builtin_prompts_render_exactly_as_before(key, include):
    from types import SimpleNamespace

    from app.builds.setup import build_stages, template_roles

    agents = {r: SimpleNamespace(id=f"id-{r}") for r in template_roles(key)}
    got = build_stages(key, agents, "p1", "pytest -q", include)
    assert _prompts(got) == _builtin_expected(key, include)


def test_builtin_references_after_the_test_step_are_renumbered(monkeypatch):
    from types import SimpleNamespace

    from app.builds.setup import build_stages
    from app.workflow_templates import TEMPLATES as WF

    fake = {"name": "Fake", "description": "d", "stages": [
        {"name": "Build", "items": [{"agent": "Builder", "prompt": "{{input}}"}]},
        {"name": "Test", "kind": "gate", "run": ["npm test"], "timeout_min": 60, "before": []},
        {"name": "Review", "items": [{"agent": "Reviewer", "prompt": "{{stage1}} {{stage2}} {{stage3}}"}]},
        {"name": "Again", "items": [{"agent": "Reviewer", "prompt": "{{stage3}} {{stage3.notes}} {{stage4}}"}]},
    ]}
    monkeypatch.setitem(WF, "software", fake)
    agents = {r: SimpleNamespace(id=f"id-{r}") for r in ("Builder", "Reviewer")}
    assert _prompts(build_stages("software", agents, "p1", "", False)) == [
        "{{input}}", f"{{{{stage1}}}} {GONE} {{{{stage2}}}}", "{{stage2}} {{stage2.notes}} {{stage3}}"]
    assert _prompts(build_stages("software", agents, "p1", "npm test", True)) == [
        "{{input}}", "{{stage1}} {{stage2}} {{stage3}}", "{{stage3}} {{stage3.notes}} {{stage4}}"]


def test_custom_references_follow_the_left_out_test_step(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        cid = w["checker"].id
        check = "{{stage1}} {{stage2}} {{stage2.why}} {{stage3}} {{stage4.x}} {{prev}} {{input}} {{input.x}}"
        flow = await _saved(ann, stages=[
            {"name": "Write", "items": [{"agent": cid, "prompt": "{{input}}"}]},
            {"name": "Test", "kind": "gate", "run": ["make test"], "project": w["other"]},
            {"name": "Lint", "kind": "gate", "run": ["ruff check"], "project": w["other"]},
            {"name": "Check", "items": [{"agent": cid, "prompt": check}]},
            {"name": "Last", "items": [{"agent": cid, "prompt": "{{stage4}}"}]},
        ])
        bid = await _start(r, pid, ann, flow["wf"])
        hidden = await _hidden(bid)
        assert _prompts(hidden.stages) == [
            "{{input}}",
            f"{{{{stage1}}}} {GONE} {GONE} {{{{stage2}}}} {{{{stage3.x}}}} {{{{prev}}}} {{{{input}}}} {{{{input.x}}}}",
            "{{stage3}}"]
        # once there is a test command the Test step is back and nothing is renumbered
        await _finish_task((await _b(bid)).plan_task_id, text=PLAN2, cost=0.3)
        await driver.tick_builds(r)
        await _act(bid, ann, svc.approve_plan, (await _b(bid)).version)
        assert _prompts((await _hidden(bid)).stages) == ["{{input}}", check, "{{stage4}}"]

    asyncio.run(go())


# ---- fix wave: access, approval after a deleted agent, pinned agent ids, waits ------------------------------------


NOT_YOURS = "This workflow uses agents from a project you do not work on, so it cannot run in your build."
AGENTS_LOST = ("The person who started this build can no longer use the agents this build's workflow needs (they "
               "need a contributor role on every project those agents belong to)")


async def _drop_member(pid, uid):
    from sqlalchemy import delete

    async with SessionLocal() as s:
        await s.execute(delete(ProjectMember).where(ProjectMember.project_id == pid, ProjectMember.subject_id == uid))
        await s.commit()


def test_start_needs_a_role_on_the_projects_of_the_workflows_agents(client):
    async def go():
        pid, ann, bob = await _world()
        w = await _saved(ann)  # ann works on the writer's project, bob does not
        e = await _start_error(pid, bob, workflow_id=w["wf"])
        assert (e.status_code, e.detail) == (403, NOT_YOURS)
        async with SessionLocal() as s:
            n = (await s.execute(select(func.count()).select_from(ProjectBuild).where(
                ProjectBuild.project_id == pid))).scalar()
        assert n == 0

    asyncio.run(go())


def test_take_over_needs_a_role_on_the_workflows_projects(client):
    async def go():
        r = _runner()
        pid, ann, bob = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, bid)
            svc.set_waiting(b, "creator_lost", driver.CREATOR_LOST)
            await s.commit()
        async with SessionLocal() as s:
            with pytest.raises(svc.BuildError) as e:
                await svc.take_over(s, await s.get(ProjectBuild, bid), await s.get(User, bob))
        assert (e.value.status_code, e.value.detail) == (403, NOT_YOURS)
        assert (await _b(bid)).created_by == ann
        async with SessionLocal() as s:  # with a role there too, bob can take over
            s.add(ProjectMember(project_id=w["other"], subject_type="user", subject_id=bob, role="contributor"))
            await s.commit()
        await _act(bid, bob, svc.take_over)
        assert (await _b(bid)).created_by == bob

    asyncio.run(go())


def test_the_actor_losing_the_agents_project_makes_the_build_wait(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        await _drop_member(w["other"], ann)
        await driver.tick_builds(r)
        b = await _b(bid)
        # the role lost is on the agents' project, not the build's: the reason says so
        assert b.status == "waiting" and b.waiting_kind == "creator_lost" and b.waiting_reason == AGENTS_LOST
        assert driver.AGENTS_LOST == AGENTS_LOST
        assert await _runs(bid) == []  # no milestone started for someone who cannot act

    asyncio.run(go())


def test_the_actor_losing_the_builds_own_project_keeps_the_creator_lost_words(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        await _drop_member(pid, ann)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.status == "waiting" and b.waiting_kind == "creator_lost" and b.waiting_reason == driver.CREATOR_LOST

    asyncio.run(go())


def test_a_build_waiting_on_the_actor_takes_the_new_reason_when_the_cause_changes(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        await driver.tick_builds(r)
        assert len(await _runs(bid)) == 1  # a milestone at work: the actor is checked while waiting too
        await _drop_member(w["other"], ann)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.waiting_kind == "creator_lost" and b.waiting_reason == AGENTS_LOST
        await _drop_member(pid, ann)
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.waiting_kind == "creator_lost" and b.waiting_reason == driver.CREATOR_LOST
        await driver.tick_builds(r)  # the same cause: no new log line
        texts = [e["text"] for e in (await _b(bid)).log]
        assert texts.count(f"Waiting: {driver.CREATOR_LOST}") == 1 and texts.count(f"Waiting: {AGENTS_LOST}") == 1

    asyncio.run(go())


def test_the_per_tick_access_check_selects_only_the_pinned_agents(client):
    """Every agent of a pinned copy is named by id: the check reads those agents, never every agent that has a
    project."""
    from sqlalchemy import event as sa_event

    from app.database import engine

    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _start(r, pid, ann, w["wf"])
        seen = []

        def spy(conn, cursor, statement, *a):
            seen.append(statement)

        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, bid)
            user = await s.get(User, ann)
            sa_event.listen(engine.sync_engine, "before_cursor_execute", spy)
            try:
                assert await svc.build_may_use(s, user, b) is True
            finally:
                sa_event.remove(engine.sync_engine, "before_cursor_execute", spy)
        reads = [st for st in seen if "FROM agents" in st]
        assert reads and all("agents.id IN" in st for st in reads), reads
        assert not any("agents.project_id IS NOT NULL" in st for st in reads), reads

    asyncio.run(go())


def test_an_edit_that_fails_the_stage_check_says_so_in_the_log(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        async with SessionLocal() as s:
            await s.delete(await s.get(Agent, w["writer"].id))
            await s.commit()
        problem = f"Unknown agent in stage 'Write': {w['writer'].id}"
        hint = (f"The workflow's steps no longer check out: {problem}. "
                "The next milestone will fail to start until this is fixed.")
        await _act(bid, ann, svc.edit_build, (await _b(bid)).version, title="Todo, renamed")
        b = await _b(bid)
        assert b.title == "Todo, renamed"  # the edit still goes through
        assert [e["text"] for e in b.log].count(hint) == 1
        await _act(bid, ann, svc.edit_build, b.version, test_command="make test")
        b = await _b(bid)
        assert b.test_command == "make test" and [e["text"] for e in b.log].count(hint) == 2

    asyncio.run(go())


def test_an_edit_that_passes_the_stage_check_adds_no_hint(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _to_running(r, pid, ann, w["wf"])
        await _act(bid, ann, svc.edit_build, (await _b(bid)).version, title="Todo, renamed")
        assert not any("no longer check out" in e["text"] for e in (await _b(bid)).log)

    asyncio.run(go())


def test_approving_after_an_agent_was_deleted_lets_the_milestone_say_so(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        bid = await _start(r, pid, ann, w["wf"])
        await _finish_task((await _b(bid)).plan_task_id, text=PLAN2, cost=0.3)
        await driver.tick_builds(r)
        async with SessionLocal() as s:
            await s.delete(await s.get(Agent, w["writer"].id))
            await s.commit()
        b = await _b(bid)
        assert b.status == "plan_ready"
        await _act(bid, ann, svc.approve_plan, b.version)  # no 422
        b = await _b(bid)
        assert b.status == "running"
        await _act(bid, ann, svc.edit_build, b.version, title="Todo, renamed")  # an edit is not blocked either
        await driver.tick_builds(r)
        b = await _b(bid)
        assert b.waiting_kind == "milestone_failed"
        assert b.waiting_reason == f"Milestone 1 could not start: Unknown agent in stage 'Write': {w['writer'].id}"

    asyncio.run(go())


def test_agents_are_pinned_by_id_at_start(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        async with SessionLocal() as s:
            fixer = Agent(name=f"Fixer-{_uid()}", system_prompt="x", project_id=pid)
            s.add(fixer)
            await s.commit()
        stages = [
            {"name": "Write", "items": [{"agent": w["writer"].name, "prompt": "{{input}}"}]},
            {"name": "Lint", "kind": "gate", "run": ["ruff check"], "project": pid,
             "fix": {"agent": fixer.name, "rounds": 1}},
        ]
        flow = await _saved(ann, stages=stages)
        bid = await _start(r, pid, ann, flow["wf"])
        b = await _b(bid)
        assert b.source_stages[0]["items"][0]["agent"] == w["writer"].id
        assert b.source_stages[1]["fix"]["agent"] == fixer.id
        # a later agent with the same name (in another project) never takes its place
        async with SessionLocal() as s:
            s.add(Agent(name=w["writer"].name, system_prompt="x", project_id=w["other"]))
            await s.commit()
        await _finish_task(b.plan_task_id, text=PLAN2, cost=0.3)
        await driver.tick_builds(r)
        await _act(bid, ann, svc.approve_plan, (await _b(bid)).version)
        await driver.tick_builds(r)
        run = (await _runs(bid))[0]
        assert run.stages[0]["items"][0]["agent"] == w["writer"].id
        assert run.stages[1]["fix"]["agent"] == fixer.id

    asyncio.run(go())


def test_a_step_without_waits_keeps_its_prev_behind_an_approval(client):
    async def go():
        r = _runner()
        pid, ann, _ = await _world()
        w = await _saved(ann)
        cid = w["checker"].id
        flow = await _saved(ann, stages=[
            {"name": "Plan", "items": [{"agent": cid, "prompt": "{{input}}"}]},
            {"name": "Approve", "kind": "approval", "message": "ok?"},
            {"name": "Build", "items": [{"agent": cid, "prompt": "{{prev}}"}]},
            {"name": "Test", "kind": "gate", "run": ["make test"], "project": pid},
            {"name": "Docs", "items": [{"agent": cid, "prompt": "docs"}], "after": [0]},
            {"name": "Review", "items": [{"agent": cid, "prompt": "{{prev}}"}]},
        ])
        hidden = await _hidden(await _start(r, pid, ann, flow["wf"]))
        assert [st["name"] for st in hidden.stages] == ["Plan", "Approve", "Build", "Docs", "Review"]
        assert [("after" in st) for st in hidden.stages] == [False, False, False, True, False]
        assert hidden.stages[3]["after"] == [0]

    asyncio.run(go())
