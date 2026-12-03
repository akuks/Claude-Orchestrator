"""Phase 9a Task 1: project build routes — start, plan approval, edits (version), actions and roles."""

import asyncio
import uuid

import pytest
from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import Agent, ProjectBuild, WorkflowRun
from conftest import login_as

STALE = "changed by someone else — reload"


def _uid():
    return uuid.uuid4().hex[:8]


def _run(coro):
    return asyncio.run(coro)


def _set(bid, **fields):
    async def go():
        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, bid)
            for k, v in fields.items():
                setattr(b, k, v)
            await s.commit()

    _run(go())


def _agents_in(pid) -> int:
    async def go():
        async with SessionLocal() as s:
            return (await s.execute(select(func.count()).select_from(Agent).where(Agent.project_id == pid))).scalar()

    return _run(go())


def _ms(n, **kw):
    return [{"title": f"Part {i}", "goal": f"make part {i}", "done_when": f"part {i} works", **kw}
            for i in range(1, n + 1)]


def _full(ms):
    """Milestone items as the driver writes them after the plan is read."""
    return [{"key": f"k{i}", "title": m["title"], "goal": m["goal"], "done_when": m["done_when"], "status": "pending",
             "run_id": None, "summary": None, "started_at": None, "finished_at": None, "spent_usd": 0.0}
            for i, m in enumerate(ms)]


@pytest.fixture(autouse=True)
def _no_driver(client, monkeypatch):
    """The app's runner must not drive these builds while a test sets their state by hand (Task 2's driver is
    tested in test_builds_driver.py); every build left open is cancelled so no later tick picks it up."""
    from app.builds import driver

    async def _off(runner):
        return None

    monkeypatch.setattr(driver, "tick_builds", _off)
    yield

    async def end():
        async with SessionLocal() as s:
            for b in (await s.execute(select(ProjectBuild).where(
                    ProjectBuild.status.notin_(["completed", "failed", "cancelled"])))).scalars().all():
                b.status = "cancelled"
            await s.commit()

    _run(end())


@pytest.fixture()
def world(client):
    pid = client.post("/projects", json={"name": f"bld-{_uid()}"}).json()["id"]
    contrib = login_as(f"bc-{_uid()}@test.local")
    other = login_as(f"bo-{_uid()}@test.local")
    maint = login_as(f"bm-{_uid()}@test.local")
    out = login_as(f"bx-{_uid()}@test.local")
    r = client.put(f"/projects/{pid}/members", json=[
        {"subject_type": "user", "subject_id": contrib.user_id, "role": "contributor"},
        {"subject_type": "user", "subject_id": other.user_id, "role": "contributor"},
        {"subject_type": "user", "subject_id": maint.user_id, "role": "maintainer"}])
    assert r.status_code == 200, r.text
    return {"pid": pid, "c": contrib, "other": other, "maint": maint, "out": out, "admin": client}


def _start(w, who="c", **kw):
    body = {"title": "Todo app", "goal": "A small todo app with a command line.", **kw}
    r = w[who].post(f"/projects/{w['pid']}/builds", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _plan_ready(w, ms=None, test_command="pytest -q"):
    b = _start(w)
    _set(b["id"], status="plan_ready", milestones=_full(ms or _ms(3)), test_command=test_command,
         plan_raw="the planner's text")
    return w["c"].get(f"/builds/{b['id']}").json()


# ---- start ------------------------------------------------------------------


def test_start_makes_agents_planning_task_and_hidden_workflow(world):
    w = world
    b = _start(w, template="planned", stop_mode="ends", budget_usd=12.5)
    assert b["status"] == "planning" and b["stop_mode"] == "ends" and b["template"] == "planned"
    assert b["budget_usd"] == 12.5 and b["spent_usd"] == 0 and b["current"] == -1 and b["milestones"] == []
    assert b["created_by"] == w["c"].user_id and b["version"] >= 1
    roles = {a["role"]: a for a in b["agents"]}
    assert {"Planner", "Builder", "Reviewer"} <= set(roles)
    task = w["admin"].get(f"/tasks/{b['plan_task_id']}").json()
    assert task["project_id"] == w["pid"] and task["read_only"] is True
    assert task["agent_id"] == roles["Planner"]["id"]
    assert task["created_by"] == w["c"].user_id
    assert "```json" in task["prompt"] and "A small todo app with a command line." in task["prompt"]
    assert b["workflow_id"]
    n = _agents_in(w["pid"])
    b2 = _start(w, who="other", template="software")
    assert _agents_in(w["pid"]) == n  # the project's agents are reused, never duplicated
    assert {a["id"] for a in b2["agents"]} <= {a["id"] for a in b["agents"]}


def test_start_checks_its_input(world):
    w = world
    base = f"/projects/{w['pid']}/builds"
    for body in [
        {"title": "", "goal": "g"},
        {"title": "x" * 121, "goal": "g"},
        {"title": "t", "goal": ""},
        {"title": "t", "goal": "g" * 20001},
        {"title": "t", "goal": "g", "template": "documents"},
        {"title": "t", "goal": "g", "stop_mode": "never"},
        {"title": "t", "goal": "g", "budget_usd": 0},
        {"title": "t", "goal": "g", "budget_usd": 10001},
    ]:
        assert w["c"].post(base, json=body).status_code == 422, body
    assert _start(w)["stop_mode"] == "milestone" and _start(w)["template"] == "planned"


def test_list_newest_first(world):
    w = world
    a, b = _start(w), _start(w, title="Second")
    rows = w["other"].get(f"/projects/{w['pid']}/builds").json()
    assert [r["id"] for r in rows][:2] == [b["id"], a["id"]]


# ---- approve the plan -------------------------------------------------------


def test_approve_plan_with_edits_and_test_command(world):
    w = world
    b = _plan_ready(w)
    keep = b["milestones"][1]
    edited = [{"key": keep["key"], "title": "Renamed", "goal": "new goal", "done_when": "it runs"},
              {"title": "Brand new", "goal": "g", "done_when": "d"}]
    r = w["c"].post(f"/builds/{b['id']}/approve-plan",
                    json={"version": b["version"], "milestones": edited, "test_command": "npm test"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "running" and got["test_command"] == "npm test" and got["current"] == -1
    assert [m["title"] for m in got["milestones"]] == ["Renamed", "Brand new"]
    assert got["milestones"][0]["key"] == keep["key"] and got["milestones"][1]["key"]
    assert all(m["status"] == "pending" and m["run_id"] is None for m in got["milestones"])
    assert got["version"] > b["version"]
    # the hidden workflow now runs the new test command on the build's project
    wf = _hidden(got["workflow_id"])
    gates = [st for st in wf if st.get("kind") == "gate"]
    assert gates and all(g["run"] == ["npm test"] and g["project"] == w["pid"] for g in gates)
    # approving again is a state conflict
    again = w["c"].post(f"/builds/{b['id']}/approve-plan", json={"version": got["version"]})
    assert again.status_code == 409


def test_approve_plan_as_written_and_refusals(world):
    w = world
    b = _plan_ready(w)
    url = f"/builds/{b['id']}/approve-plan"
    assert w["c"].post(url, json={"version": b["version"], "milestones": []}).status_code == 422
    assert w["c"].post(url, json={"version": b["version"], "milestones": [{"title": " "}]}).status_code == 422
    assert w["c"].post(url, json={"version": b["version"], "milestones": _ms(21)}).status_code == 422
    assert w["c"].post(url, json={"version": b["version"], "test_command": "a && b"}).status_code == 422
    stale = w["c"].post(url, json={"version": b["version"] - 1})
    assert stale.status_code == 409 and stale.json()["detail"] == STALE
    ok = w["c"].post(url, json={"version": b["version"]})
    assert ok.status_code == 200 and [m["title"] for m in ok.json()["milestones"]] == ["Part 1", "Part 2", "Part 3"]
    assert ok.json()["test_command"] == "pytest -q"


def test_approve_plan_refused_while_planning(world):
    w = world
    b = _start(w)
    r = w["c"].post(f"/builds/{b['id']}/approve-plan", json={"version": b["version"], "milestones": _ms(1)})
    assert r.status_code == 409


def test_write_the_milestones_myself_when_the_plan_was_unreadable(world):
    w = world
    b = _start(w)
    _set(b["id"], status="waiting", waiting_kind="plan_unreadable", waiting_reason="The plan could not be read")
    b = w["c"].get(f"/builds/{b['id']}").json()
    r = w["c"].post(f"/builds/{b['id']}/approve-plan", json={"version": b["version"], "milestones": _ms(2),
                                                             "test_command": ""})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "running" and got["waiting_reason"] is None and got["waiting_kind"] is None
    assert not [st for st in _hidden(got["workflow_id"]) if st.get("kind") == "gate"]  # no tests are run


def test_replan_starts_a_new_planning_task(world):
    w = world
    b = _plan_ready(w)
    r = w["c"].post(f"/builds/{b['id']}/replan")
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "planning" and got["plan_task_id"] != b["plan_task_id"] and got["milestones"] == []
    assert w["c"].post(f"/builds/{b['id']}/replan").status_code == 409  # already planning


# ---- edits ------------------------------------------------------------------


def test_patch_version_conflict(world):
    w = world
    b = _plan_ready(w)
    first = w["c"].patch(f"/builds/{b['id']}", json={"version": b["version"], "title": "Mine"})
    assert first.status_code == 200 and first.json()["title"] == "Mine"
    second = w["other"].patch(f"/builds/{b['id']}", json={"version": b["version"], "title": "Theirs"})
    assert second.status_code == 409 and second.json()["detail"] == STALE
    assert w["c"].get(f"/builds/{b['id']}").json()["title"] == "Mine"
    assert w["c"].patch(f"/builds/{b['id']}", json={"title": "no version"}).status_code == 422


def test_patch_settings(world):
    w = world
    b = _plan_ready(w)
    r = w["c"].patch(f"/builds/{b['id']}", json={"version": b["version"], "stop_mode": "every_approval",
                                                 "budget_usd": 40, "test_command": "make check"})
    assert r.status_code == 200, r.text
    got = r.json()
    assert (got["stop_mode"], got["budget_usd"], got["test_command"]) == ("every_approval", 40, "make check")
    r = w["c"].patch(f"/builds/{b['id']}", json={"version": got["version"], "budget_usd": None})
    assert r.status_code == 200 and r.json()["budget_usd"] is None
    for bad in ({"stop_mode": "x"}, {"budget_usd": -1}, {"title": ""}, {"test_command": "a | b"}):
        v = w["c"].get(f"/builds/{b['id']}").json()["version"]
        assert w["c"].patch(f"/builds/{b['id']}", json={"version": v, **bad}).status_code == 422, bad


def test_edit_pending_milestones_reorder_add_remove(world):
    w = world
    b = _plan_ready(w, ms=_ms(4))
    m = b["milestones"]
    new = [{"key": m[2]["key"], "title": "Third first", "goal": "g", "done_when": "d"},
           {"key": m[0]["key"], "title": m[0]["title"], "goal": m[0]["goal"], "done_when": m[0]["done_when"]},
           {"title": "Added", "goal": "", "done_when": ""}]
    r = w["c"].patch(f"/builds/{b['id']}", json={"version": b["version"], "milestones": new})
    assert r.status_code == 200, r.text
    got = r.json()["milestones"]
    assert [x["title"] for x in got] == ["Third first", "Part 1", "Added"]  # Parts 2 and 4 removed
    assert got[0]["key"] == m[2]["key"] and got[1]["key"] == m[0]["key"] and got[2]["key"] not in {x["key"] for x in m}


def test_editing_a_started_milestone_is_refused(world):
    w = world
    b = _plan_ready(w)
    ms = b["milestones"]
    ms[0] = {**ms[0], "status": "running", "run_id": "r1"}
    _set(b["id"], status="running", milestones=ms, current=0)
    b = w["c"].get(f"/builds/{b['id']}").json()
    url = f"/builds/{b['id']}"
    touch_started = [{"key": ms[0]["key"], "title": "Changed", "goal": "", "done_when": ""}]
    r = w["c"].patch(url, json={"version": b["version"], "milestones": touch_started})
    assert r.status_code == 409 and "started" in r.json()["detail"]
    # Leaving the started one out keeps it; the pending ones are edited.
    r = w["c"].patch(url, json={"version": b["version"], "milestones": [{"key": ms[2]["key"], "title": "Last",
                                                                         "goal": "", "done_when": ""}]})
    assert r.status_code == 200, r.text
    got = r.json()["milestones"]
    assert [(x["title"], x["status"]) for x in got] == [("Part 1", "running"), ("Last", "pending")]
    assert got[0]["run_id"] == "r1"
    # unknown key
    v = r.json()["version"]
    assert w["c"].patch(url, json={"version": v, "milestones": [{"key": "nope", "title": "x"}]}).status_code == 409


def test_edit_refused_once_finished(world):
    w = world
    b = _plan_ready(w)
    _set(b["id"], status="completed")
    b = w["c"].get(f"/builds/{b['id']}").json()
    assert w["c"].patch(f"/builds/{b['id']}", json={"version": b["version"], "title": "x"}).status_code == 409


# ---- actions ----------------------------------------------------------------


def _approved(w):
    b = _plan_ready(w)
    return w["c"].post(f"/builds/{b['id']}/approve-plan", json={"version": b["version"]}).json()


class _Worker:
    async def submit(self, tid, prio, created):
        pass

    async def cancel(self, tid):
        pass

    async def pause(self, tid):
        pass

    async def resume_paused(self, tid):
        return False


@pytest.fixture()
def run_at_work(client, monkeypatch):
    """Builds' runs are served by a runner with a do-nothing worker; the app's own runner never ticks them.
    Returns put(build) -> run id: the build's first milestone is running with a run waiting at an approval step."""
    from app.main import app
    from app.workflow_runner import WorkflowRunner

    async def _no_tick():
        return None

    monkeypatch.setattr(app.state.workflow_runner, "_tick", _no_tick)
    monkeypatch.setitem(app.state._state, "workflow_runner", WorkflowRunner(_Worker(), 999))
    made = []

    def put(b, **fields):
        async def go():
            async with SessionLocal() as s:
                run = WorkflowRun(workflow_id="w", name="bld", input="x", project_ids=[], status="paused",
                                  current_stage=0, stage_state={"0": {"status": "waiting_approval"}},
                                  stages=[{"name": "Approve", "kind": "approval", "message": "ok?", "before": []}])
                s.add(run)
                await s.commit()
                return run.id

        rid = _run(go())
        made.append(rid)
        ms = b["milestones"]
        ms[0] = {**ms[0], "status": "running", "run_id": rid}
        _set(b["id"], milestones=ms, current=0, **fields)
        return rid

    yield put

    async def end():
        async with SessionLocal() as s:
            for rid in made:
                (await s.get(WorkflowRun, rid)).status = "failed"
            await s.commit()

    _run(end())


def _run_row(rid) -> WorkflowRun:
    async def go():
        async with SessionLocal() as s:
            return await s.get(WorkflowRun, rid)

    return _run(go())


def test_pause_resume(world, run_at_work):
    w = world
    b = _approved(w)
    rid = run_at_work(b)
    got = w["other"].post(f"/builds/{b['id']}/pause").json()
    assert got["status"] == "paused"
    run = _run_row(rid)
    assert run.held_by_id == w["other"].user_id and run.held_by_name and run.held_at is not None
    assert got["run_hold"]["run_id"] == rid and got["run_hold"]["by_id"] == w["other"].user_id
    assert got["run_hold"]["by_name"] == run.held_by_name and got["run_hold"]["at"]
    assert w["other"].post(f"/builds/{b['id']}/pause").status_code == 409
    got = w["c"].post(f"/builds/{b['id']}/resume").json()
    assert got["status"] == "running" and got["run_hold"] is None
    assert _run_row(rid).held_at is None
    assert w["c"].post(f"/builds/{b['id']}/resume").status_code == 409


def test_pause_resume_without_a_run_at_work(world):
    w = world
    b = _approved(w)
    got = w["other"].post(f"/builds/{b['id']}/pause").json()
    assert got["status"] == "paused" and got["run_hold"] is None
    assert w["c"].post(f"/builds/{b['id']}/resume").json()["status"] == "running"


def test_resume_build_clears_a_hold_someone_else_set(world, run_at_work):
    w = world
    b = _approved(w)
    rid = run_at_work(b)
    assert w["admin"].post(f"/workflows/runs/{rid}/pause").status_code == 200
    got = w["c"].get(f"/builds/{b['id']}").json()
    assert got["status"] == "running"  # pausing the run directly never changes the build's status
    held = _run_row(rid)
    assert got["run_hold"] == {"run_id": rid, "by_id": held.held_by_id, "by_name": held.held_by_name,
                               "at": held.held_at.isoformat()}
    assert w["c"].post(f"/builds/{b['id']}/pause").json()["status"] == "paused"
    assert _run_row(rid).held_by_id == held.held_by_id  # the hold stays the first person's
    got = w["c"].post(f"/builds/{b['id']}/resume").json()
    assert got["status"] == "running" and got["run_hold"] is None and _run_row(rid).held_at is None


def test_pausing_a_waiting_build_is_refused_but_its_run_can_be_paused(world, run_at_work):
    w = world
    b = _approved(w)
    rid = run_at_work(b, status="waiting", waiting_kind="limit", waiting_reason="The spending limit is reached",
                      resume_status="running")
    assert w["c"].post(f"/builds/{b['id']}/pause").status_code == 409
    assert _run_row(rid).held_at is None
    assert w["admin"].post(f"/workflows/runs/{rid}/pause").status_code == 200
    got = w["c"].get(f"/builds/{b['id']}").json()
    assert got["status"] == "waiting" and got["run_hold"]["run_id"] == rid


def test_continue_after_a_milestone(world):
    w = world
    b = _approved(w)
    assert w["c"].post(f"/builds/{b['id']}/continue").status_code == 409  # not waiting
    _set(b["id"], status="waiting", waiting_kind="milestone_done", waiting_reason="Milestone 1 is done",
         resume_status="running")
    got = w["c"].post(f"/builds/{b['id']}/continue").json()
    assert got["status"] == "running" and got["waiting_reason"] is None and got["waiting_kind"] is None


def test_retry_and_skip_a_failed_milestone(world):
    w = world
    b = _approved(w)
    ms = b["milestones"]
    ms[0] = {**ms[0], "status": "failed", "run_id": "old-run"}
    _set(b["id"], status="waiting", waiting_kind="milestone_failed", waiting_reason="Milestone 1 failed",
         resume_status="running", milestones=ms, current=0)
    url = f"/builds/{b['id']}/milestones"
    assert w["c"].post(f"{url}/{ms[1]['key']}/retry", json={}).status_code == 409  # not the failed one
    r = w["c"].post(f"{url}/{ms[0]['key']}/retry", json={"goal": "try it another way"})
    assert r.status_code == 200, r.text
    got = r.json()
    m0 = got["milestones"][0]
    assert got["status"] == "running" and m0["status"] == "pending" and m0["run_id"] is None
    assert m0["goal"] == "try it another way" and m0["tries"] == ["old-run"]
    # fail it again, then skip it
    ms = got["milestones"]
    ms[0] = {**ms[0], "status": "failed", "run_id": "run-2"}
    _set(b["id"], status="waiting", waiting_kind="milestone_failed", waiting_reason="x", resume_status="running",
         milestones=ms)
    got = w["c"].post(f"{url}/{ms[0]['key']}/skip").json()
    assert got["status"] == "running" and got["milestones"][0]["status"] == "skipped"
    # a pending milestone can be skipped too; a skipped one cannot be retried
    got = w["c"].post(f"{url}/{ms[2]['key']}/skip").json()
    assert got["milestones"][2]["status"] == "skipped"
    assert w["c"].post(f"{url}/{ms[0]['key']}/retry", json={}).status_code == 409
    assert w["c"].post(f"{url}/nope/skip").status_code == 404


def test_final_review_accept_and_add_milestones(world):
    w = world
    b = _approved(w)
    assert w["c"].post(f"/builds/{b['id']}/accept").status_code == 409
    ms = [{**m, "status": "done"} for m in b["milestones"]]
    _set(b["id"], status="final_ready", milestones=ms, current=2)
    r = w["c"].post(f"/builds/{b['id']}/add-milestones", json={"milestones": [{"title": "Missing bit", "goal": "g",
                                                                                "done_when": "d"}]})
    assert r.status_code == 200, r.text
    got = r.json()
    assert got["status"] == "running" and got["milestones"][-1]["title"] == "Missing bit"
    assert got["milestones"][-1]["status"] == "pending" and len(got["milestones"]) == 4
    assert w["c"].post(f"/builds/{b['id']}/add-milestones", json={"milestones": []}).status_code in (409, 422)
    _set(b["id"], status="final_ready")
    assert w["c"].post(f"/builds/{b['id']}/add-milestones", json={"milestones": []}).status_code == 422
    got = w["c"].post(f"/builds/{b['id']}/accept").json()
    assert got["status"] == "completed" and got["finished_at"]


def test_take_over(world):
    w = world
    b = _approved(w)
    assert w["other"].post(f"/builds/{b['id']}/take-over").status_code == 409  # creator still fine
    _set(b["id"], status="waiting", waiting_kind="creator_lost", resume_status="running",
         waiting_reason="The person who started this build can no longer work on this project")
    got = w["other"].post(f"/builds/{b['id']}/take-over").json()
    assert got["created_by"] == w["other"].user_id and got["status"] == "running"
    assert any("took over" in line["text"] for line in got["log"])
    assert w["out"].post(f"/builds/{b['id']}/take-over").status_code == 404


def test_cancel_roles(world):
    w = world
    b = _approved(w)
    # another contributor may pause but not cancel someone else's build
    assert w["other"].post(f"/builds/{b['id']}/cancel").status_code == 403
    got = w["c"].post(f"/builds/{b['id']}/cancel").json()  # the build's owner
    assert got["status"] == "cancelled" and got["finished_at"]
    assert w["c"].post(f"/builds/{b['id']}/cancel").status_code == 409
    b2 = _approved(w)
    assert w["maint"].post(f"/builds/{b2['id']}/cancel").json()["status"] == "cancelled"
    # nothing acts on a cancelled build
    for path in ("pause", "resume", "continue", "accept", "replan"):
        assert w["c"].post(f"/builds/{b2['id']}/{path}").status_code == 409, path


def test_can_cancel_flag(world):
    w = world
    b = _start(w)
    assert w["c"].get(f"/builds/{b['id']}").json()["can_cancel"] is True
    assert w["other"].get(f"/builds/{b['id']}").json()["can_cancel"] is False
    assert w["maint"].get(f"/builds/{b['id']}").json()["can_cancel"] is True


def test_outsider_sees_and_does_nothing(world):
    w = world
    b = _approved(w)
    o = w["out"]
    assert o.get(f"/projects/{w['pid']}/builds").status_code == 404
    assert o.post(f"/projects/{w['pid']}/builds", json={"title": "t", "goal": "g"}).status_code == 404
    assert o.get(f"/builds/{b['id']}").status_code == 404
    assert o.patch(f"/builds/{b['id']}", json={"version": b["version"], "title": "x"}).status_code == 404
    for path in ("pause", "resume", "cancel", "continue", "accept", "replan", "take-over"):
        assert o.post(f"/builds/{b['id']}/{path}").status_code == 404, path
    assert w["c"].get(f"/builds/{b['id']}").json()["status"] == "running"


def test_missing_build_is_404(world):
    assert world["c"].get("/builds/nope").status_code == 404
    assert world["c"].post("/builds/nope/pause").status_code == 404


# ---- the hidden workflow stays hidden ---------------------------------------


def _hidden(wid):
    async def go():
        from app.models import Workflow

        async with SessionLocal() as s:
            return (await s.get(Workflow, wid)).stages

    return _run(go())


def test_hidden_workflow_not_in_list_or_export(world):
    w = world
    b = _start(w)
    admin = w["admin"]
    assert b["workflow_id"] not in {x["id"] for x in admin.get("/workflows").json()}
    assert admin.get(f"/workflows/{b['workflow_id']}/export").status_code == 404
    assert admin.patch(f"/workflows/{b['workflow_id']}", json={"description": "x"}).status_code == 404
    assert admin.delete(f"/workflows/{b['workflow_id']}").status_code == 404
    assert admin.post(f"/workflows/{b['workflow_id']}/run", json={"input": "x"}).status_code == 404


def test_project_delete_removes_its_builds(world):
    w = world
    b = _start(w)
    assert w["admin"].delete(f"/projects/{w['pid']}").status_code == 204

    async def go():
        async with SessionLocal() as s:
            return await s.get(ProjectBuild, b["id"])

    assert _run(go()) is None


@pytest.mark.parametrize("status", ["planning", "final_review", "final_ready"])
def test_milestone_edits_refused_when_they_cannot_take_effect(world, status):
    """While planning the plan would overwrite the edit; in final review Accept would complete milestones that never
    ran (adding goes through add-milestones there). Other settings stay editable."""
    w = world
    b = _plan_ready(w)
    _set(b["id"], status=status)
    b = w["c"].get(f"/builds/{b['id']}").json()
    url = f"/builds/{b['id']}"
    r = w["c"].patch(url, json={"version": b["version"], "milestones": [{"title": "Sneaked in"}]})
    assert r.status_code == 409 and "milestones" in r.json()["detail"]
    got = w["c"].get(url).json()
    assert [m["title"] for m in got["milestones"]] == ["Part 1", "Part 2", "Part 3"] and got["version"] == b["version"]
    r = w["c"].patch(url, json={"version": b["version"], "title": "Renamed", "stop_mode": "ends", "budget_usd": 9})
    assert r.status_code == 200, r.text
    assert (r.json()["title"], r.json()["stop_mode"], r.json()["budget_usd"]) == ("Renamed", "ends", 9)


@pytest.mark.parametrize("status, kind", [("plan_ready", None), ("running", None), ("paused", None),
                                          ("waiting", "milestone_done")])
def test_milestone_edits_allowed_where_they_take_effect(world, status, kind):
    w = world
    b = _plan_ready(w)
    _set(b["id"], status=status, waiting_kind=kind)
    b = w["c"].get(f"/builds/{b['id']}").json()
    r = w["c"].patch(f"/builds/{b['id']}", json={"version": b["version"], "milestones": [{"title": "Only"}]})
    assert r.status_code == 200, r.text
    assert [m["title"] for m in r.json()["milestones"]] == ["Only"]


# ---- builds that wait for a person (Home "Waiting for you") -------------------------------------------------


def _plan_task_awaiting(bid):
    """The build's planning task is a fresh row waiting for approval (never handed to the worker)."""
    async def go():
        from app.models import Task

        async with SessionLocal() as s:
            b = await s.get(ProjectBuild, bid)
            t = Task(title="[Build] Plan", prompt="p", project_id=b.project_id, status="awaiting_approval",
                     created_by=b.created_by)
            s.add(t)
            await s.flush()
            b.plan_task_id = t.id
            await s.commit()

    _run(go())


def test_waiting_builds_list(world):
    w = world
    waiting = _start(w)
    _set(waiting["id"], status="waiting", waiting_kind="limit", waiting_reason="The spending limit is reached")
    ready = _start(w, title="Ready")
    _set(ready["id"], status="plan_ready")
    final = _start(w, title="Final")
    _set(final["id"], status="final_ready")
    needs = _start(w, title="Needs")
    _set(needs["id"], status="running")
    _plan_task_awaiting(needs["id"])  # a step needs a person while the build runs
    quiet = _start(w, title="Quiet")
    _set(quiet["id"], status="running")
    done = _start(w, title="Done")
    _set(done["id"], status="completed")
    _set(needs["id"], title="Needs you")  # the newest change

    r = w["other"].get("/builds/waiting")
    assert r.status_code == 200, r.text
    rows = [x for x in r.json() if x["project_id"] == w["pid"]]
    assert [x["id"] for x in rows] == [needs["id"], final["id"], ready["id"], waiting["id"]]
    by = {x["id"]: x for x in rows}
    assert set(by[waiting["id"]]) == {"id", "title", "project_id", "project_name", "status", "waiting_kind",
                                      "waiting_reason", "needs_you", "updated_at"}
    assert by[waiting["id"]]["waiting_kind"] == "limit"
    assert by[waiting["id"]]["waiting_reason"] == "The spending limit is reached"
    assert by[ready["id"]]["waiting_reason"] == "The plan is ready — read it and approve it"
    assert by[final["id"]]["waiting_reason"] == "The final review is done — accept the build or add milestones"
    assert by[needs["id"]]["status"] == "running" and by[needs["id"]]["needs_you"] == 1
    assert by[needs["id"]]["waiting_reason"] == "A step needs you"
    assert by[needs["id"]]["project_name"].startswith("bld-")
    # an outsider sees none of them; an admin sees them all
    assert not [x for x in w["out"].get("/builds/waiting").json() if x["project_id"] == w["pid"]]
    assert {x["id"] for x in w["admin"].get("/builds/waiting").json()} >= set(by)


def test_waiting_builds_list_is_capped_at_50(world, monkeypatch):
    from app.routers import builds as router

    monkeypatch.setattr(router, "WAITING_MAX", 2)
    w = world
    for t in ("A", "B", "C"):
        _set(_start(w, title=t)["id"], status="plan_ready")
    assert len(w["c"].get("/builds/waiting").json()) == 2


def test_waiting_builds_cap_is_50():
    from app.routers import builds as router

    assert router.WAITING_MAX == 50
