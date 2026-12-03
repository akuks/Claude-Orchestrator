"""POST /projects/{id}/builds with a saved workflow (workflow_id): the build output names it, refusals answer in
plain words, and a person cannot reach a project they do not work on through a workflow's agents."""

import asyncio
import uuid

from sqlalchemy import func, select

from app.database import SessionLocal
from app.models import Agent, ProjectBuild
from test_builds_api import _no_driver, _set, world  # noqa: F401 - fixtures

NO_INPUT = "This workflow never uses the run input ({{input}}), so a milestone's text would never reach it."


def _uid():
    return uuid.uuid4().hex[:8]


def _agent(project_id=None) -> dict:
    async def go():
        async with SessionLocal() as s:
            a = Agent(name=f"swa-{_uid()}", system_prompt="x", project_id=project_id)
            s.add(a)
            await s.commit()
            return {"id": a.id, "name": a.name}

    return asyncio.run(go())


def _workflow(admin, agent, prompt="Build: {{input}}", **kw) -> dict:
    body = {"name": f"Flow {_uid()}", "description": "Mine", "budget_usd": 3.0,
            "stages": [{"name": "Do", "items": [{"agent": agent, "prompt": prompt}]}], **kw}
    r = admin.post("/workflows", json=body)
    assert r.status_code == 201, r.text
    return r.json()


def _builds(pid) -> int:
    async def go():
        async with SessionLocal() as s:
            return (await s.execute(select(func.count()).select_from(ProjectBuild).where(
                ProjectBuild.project_id == pid))).scalar()

    return asyncio.run(go())


def _post(w, **body):
    return w["c"].post(f"/projects/{w['pid']}/builds", json={"title": "Todo app", "goal": "A todo app.", **body})


def test_start_from_a_saved_workflow(world):
    w = world
    a = _agent(w["pid"])
    wf = _workflow(w["admin"], a["name"])
    r = _post(w, workflow_id=wf["id"], template="ui")
    assert r.status_code == 201, r.text
    b = r.json()
    assert b["template"] == "custom" and b["source_workflow_id"] == wf["id"] and b["source_name"] == wf["name"]
    assert [x["role"] for x in b["agents"]] == ["Planner", "Reviewer"]
    listed = w["c"].get(f"/projects/{w['pid']}/builds").json()
    assert listed[0]["source_name"] == wf["name"] and listed[0]["source_workflow_id"] == wf["id"]
    # the saved workflow can still be deleted; the build keeps its name
    assert w["admin"].delete(f"/workflows/{wf['id']}").status_code == 204
    again = w["c"].get(f"/builds/{b['id']}").json()
    assert again["source_name"] == wf["name"] and again["source_workflow_id"] == wf["id"]
    # a built-in build names no source
    plain = _post(w, template="software").json()
    assert plain["source_workflow_id"] is None and plain["source_name"] is None


def test_start_refusals(world):
    w = world
    a = _agent(w["pid"])
    n = _builds(w["pid"])
    r = _post(w, workflow_id="missing")
    assert (r.status_code, r.json()["detail"]) == (404, "Workflow not found")
    quiet = _workflow(w["admin"], a["name"], prompt="Build it")
    r = _post(w, workflow_id=quiet["id"])
    assert (r.status_code, r.json()["detail"]) == (400, NO_INPUT)
    r = _post(w, template="custom")
    assert r.status_code == 422
    # a build's own hidden row cannot be picked
    ok = _workflow(w["admin"], a["name"])
    hidden = _post(w, workflow_id=ok["id"]).json()["workflow_id"]
    r = _post(w, workflow_id=hidden)
    assert (r.status_code, r.json()["detail"]) == (404, "Workflow not found")
    assert _builds(w["pid"]) == n + 1


def test_a_workflow_using_another_projects_agent_needs_a_role_there(world):
    w = world
    elsewhere = w["admin"].post("/projects", json={"name": f"swx-{_uid()}"}).json()["id"]
    a = _agent(elsewhere)
    wf = _workflow(w["admin"], a["id"])
    n = _builds(w["pid"])
    r = _post(w, workflow_id=wf["id"])
    assert r.status_code == 403
    assert r.json()["detail"] == ("This workflow uses agents from a project you do not work on, so it cannot run "
                                  "in your build.")
    assert _builds(w["pid"]) == n
    # an admin works on every project
    r = w["admin"].post(f"/projects/{w['pid']}/builds",
                        json={"title": "Todo app", "goal": "A todo app.", "workflow_id": wf["id"]})
    assert r.status_code == 201, r.text


def test_take_over_through_the_api_needs_a_role_on_the_workflows_projects(world):
    w = world
    elsewhere = w["admin"].post("/projects", json={"name": f"swt-{_uid()}"}).json()["id"]
    r = w["admin"].put(f"/projects/{elsewhere}/members", json=[
        {"subject_type": "user", "subject_id": w["c"].user_id, "role": "contributor"}])
    assert r.status_code == 200, r.text
    wf = _workflow(w["admin"], _agent(elsewhere)["id"])
    r = _post(w, workflow_id=wf["id"])
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    _set(bid, status="waiting", waiting_kind="creator_lost", resume_status="planning",
         waiting_reason="The person who started this build can no longer work on this project")
    r = w["other"].post(f"/builds/{bid}/take-over")
    assert (r.status_code, r.json()["detail"]) == (403, ("This workflow uses agents from a project you do not work "
                                                         "on, so it cannot run in your build."))
    assert w["c"].get(f"/builds/{bid}").json()["created_by"] == w["c"].user_id
