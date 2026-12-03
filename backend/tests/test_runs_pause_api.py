"""Pause and resume a workflow run over the API."""

import asyncio
import uuid

from app.database import SessionLocal
from app.models import Project, Workflow, WorkflowRun
from app.workflow_runner import WorkflowRunner
from conftest import login_as
from _runs7a import (  # noqa: F401 - fixtures
    FakeWorker, _end_runs, agent, agents, fakes, make_run, use_runner,
)


def _project_row(tmp_path):
    async def go():
        async with SessionLocal() as s:
            p = Project(name=(n := f"r7a-{uuid.uuid4().hex[:8]}"), slug=n, directory=str(tmp_path))
            s.add(p)
            await s.commit()
            return p.id

    return asyncio.run(go())


def _running(agents, monkeypatch, pids=(), status="running"):
    use_runner(monkeypatch, WorkflowRunner(FakeWorker(), 999))
    return asyncio.run(make_run([agent("Plan", agents[0])], pids, status=status,
                                state={"0": {"attempt": 0, "status": "running"}}))


def test_pause_then_resume(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch)
    r = client.post(f"/workflows/runs/{rid}/pause")
    assert r.status_code == 200, r.text
    assert r.json()["held_by_name"] and r.json()["held_at"]
    r = client.post(f"/workflows/runs/{rid}/resume")
    assert r.status_code == 200, r.text
    assert r.json()["held_at"] is None and r.json()["held_by_id"] is None


def test_pause_twice_is_409(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch)
    assert client.post(f"/workflows/runs/{rid}/pause").status_code == 200
    r = client.post(f"/workflows/runs/{rid}/pause")
    assert r.status_code == 409 and r.json()["detail"] == "This run is already paused."


def test_pause_finished_is_409(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch, status="completed")
    r = client.post(f"/workflows/runs/{rid}/pause")
    assert r.status_code == 409 and r.json()["detail"] == "This run has already finished."


def test_resume_not_paused_is_409(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch)
    r = client.post(f"/workflows/runs/{rid}/resume")
    assert r.status_code == 409 and r.json()["detail"] == "This run is not paused."


def test_viewer_without_manage_gets_403(client, fakes, agents, monkeypatch, tmp_path):
    from test_gates_api import _grant

    pid = _project_row(tmp_path)
    rid = _running(agents, monkeypatch, [pid])
    viewer = login_as(f"r7a-{uuid.uuid4().hex[:8]}@test.local")
    _grant(client, pid, viewer.user_id, "contributor")
    assert viewer.post(f"/workflows/runs/{rid}/pause").status_code == 403
    assert viewer.post(f"/workflows/runs/{rid}/resume").status_code == 403
    stranger = login_as(f"r7a-{uuid.uuid4().hex[:8]}@test.local")
    assert stranger.post(f"/workflows/runs/{rid}/pause").status_code == 404


def test_unknown_run_is_404(client, fakes, agents, monkeypatch):
    use_runner(monkeypatch, WorkflowRunner(FakeWorker(), 999))
    assert client.post("/workflows/runs/nope/pause").status_code == 404
    assert client.post("/workflows/runs/nope/resume").status_code == 404


def test_a_build_run_can_be_paused_directly(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch)

    async def mark():
        async with SessionLocal() as s:
            wf = Workflow(name=f"b-{uuid.uuid4().hex[:6]}", stages=[], build_id="b" * 32)
            s.add(wf)
            await s.flush()
            (await s.get(WorkflowRun, rid)).workflow_id = wf.id
            await s.commit()

    asyncio.run(mark())
    assert client.post(f"/workflows/runs/{rid}/pause").status_code == 200
    assert client.post(f"/workflows/runs/{rid}/resume").status_code == 200


def test_runs_list_shows_the_hold(client, fakes, agents, monkeypatch):
    rid = _running(agents, monkeypatch)
    me = client.post(f"/workflows/runs/{rid}/pause").json()["held_by_id"]
    assert me
    row = next(x for x in client.get("/workflows/runs").json() if x["id"] == rid)
    assert row["held_by_id"] == me


def test_live_list_shows_the_hold(client, fakes, agents, monkeypatch):
    """M4: Home's live list carries who paused the run (the same "Paused by ..." tag as the runs list)."""
    rid = _running(agents, monkeypatch)
    held = client.post(f"/workflows/runs/{rid}/pause").json()
    live = next(x for x in client.get("/workflows/runs/live").json() if x["id"] == rid)
    assert live["held_by_id"] == held["held_by_id"] and live["held_by_name"] == held["held_by_name"]
    assert live["held_at"]
