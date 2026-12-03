"""Phase 5a task 7: run detail, approvals, gate allow and the log tail."""

import asyncio
import pathlib
import uuid

import pytest
from datetime import datetime, timezone

from sqlalchemy import select

from app.database import SessionLocal
from app.gates import executor
from app.main import app
from app.models import Project, WorkflowGateRun, WorkflowRun
from conftest import login_as

FIX = next(pathlib.Path(__file__).parent.glob('fixtures/**/pytest_cutoff.txt'))


def _uid():
    return uuid.uuid4().hex[:8]


def _project(client):
    r = client.post("/projects", json={"name": f"ga-{_uid()}"})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _grant(client, pid, user_id, role):
    keep = [
        {k: m[k] for k in ("subject_type", "subject_id", "role")}
        for m in client.get(f"/projects/{pid}/members").json()
        if m["subject_id"] != user_id
    ]
    keep.append({"subject_type": "user", "subject_id": user_id, "role": role})
    assert client.put(f"/projects/{pid}/members", json=keep).status_code == 200


def _user(client, pid=None, role=None):
    u = login_as(f"ga-{_uid()}@test.local")
    if pid:
        _grant(client, pid, u.user_id, role)
    return u


def _add(*rows):
    async def go():
        async with SessionLocal() as s:
            s.add_all(rows)
            await s.commit()

    asyncio.run(go())


def _run(pid, stages=None, state=None, status="running", current=0, created_by=None, name=None):
    stages = stages or [{"name": "Test", "kind": "gate", "run": ["pytest -q"], "project": pid}]
    run = WorkflowRun(
        workflow_id=uuid.uuid4().hex, name=name or f"ga-run-{_uid()}", status=status,
        current_stage=current, project_ids=[pid], stages=stages, stage_state=state or {},
        created_by=created_by,
    )
    _add(run)
    _CREATED.append(run.id)
    return run.id


_CREATED: list[str] = []


def _gate_row(run_id, log_name=None, i=0):
    g = WorkflowGateRun(
        run_id=run_id, stage_index=i, attempt=0, handout="h", command="pytest -q", kind="run",
        started_at=datetime.now(timezone.utc), outcome="passed", exit_code=0, log_name=log_name,
    )
    _add(g)
    return g.id


class FakeRunner:
    def __init__(self, live=None):
        self.calls, self.live, self.err = [], live, None

    def live_gate(self, run_id):
        return self.live

    async def approve_stage(self, run_id, i, user):
        self.calls.append(("approve", run_id, i))
        if self.err:
            raise ValueError(self.err)

    async def reject_stage(self, run_id, i, user, reason):
        self.calls.append(("reject", run_id, i, reason))
        if self.err:
            raise ValueError(self.err)

    async def allow_gate(self, run_id, i, user):
        self.calls.append(("allow", run_id, i))
        if self.err:
            raise ValueError(self.err)


@pytest.fixture(autouse=True)
def _quiet_runner(client, monkeypatch):
    """Stop the app's background tick before a test creates its fake runs, so it never advances them."""
    async def _no_tick():
        return None

    monkeypatch.setattr(app.state.workflow_runner, "_tick", _no_tick)
    yield
    # End the fake runs this test left active, so the app's background runner (ticking again in
    # later tests) never hands out their gates (they would wait for one project's check lock and
    # run later, inside another test's fakes).
    ids, _CREATED[:] = list(_CREATED), []

    async def end():
        async with SessionLocal() as s:
            for rid in ids:
                run = await s.get(WorkflowRun, rid)
                if run is not None and run.status in ("pending", "running", "paused"):
                    run.status = "failed"
            await s.commit()

    if ids:
        asyncio.run(end())


def _patch(monkeypatch, **kw):
    fr = FakeRunner(**kw)
    real = app.state.workflow_runner

    async def _no_tick():  # the background runner must not touch the fake runs
        return None

    monkeypatch.setattr(real, "_tick", _no_tick)
    # setitem on the backing dict: newer Starlette State hides attributes from monkeypatch.setattr,
    # whose undo would then delete the real runner for every later test
    monkeypatch.setitem(app.state._state, "workflow_runner", fr)
    return fr


def test_detail_has_gate_keys(client, monkeypatch):
    pid = _project(client)
    rid = _run(pid, state={"0": {"status": "running", "handout": "h", "passed_cmds": []}})
    _gate_row(rid, log_name="stage0-1.log")
    _patch(monkeypatch)
    d = client.get(f"/workflows/runs/{rid}").json()
    for k in ("run", "tasks", "stage_state", "gate_runs", "live", "totals", "log"):
        assert k in d
    assert d["live"] is None
    assert d["stage_state"]["0"]["status_text"] == "not yet passed (0 of 1 commands passed, none running)"
    assert d["run"]["stage_state"]["0"]["status"] == "running"
    assert len(d["gate_runs"]) == 1 and d["gate_runs"][0]["has_log"] is True
    assert "log_name" not in d["gate_runs"][0]
    assert "line" in d["totals"]


def test_detail_live_progress(client, monkeypatch):
    pid = _project(client)
    rid = _run(pid, state={"0": {"status": "running", "handout": "h"}})
    d = executor._run_dir(rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "stage0-1.log").write_text(open(FIX).read())
    _patch(monkeypatch, live={"stage_index": 0, "command": "pytest -q", "k": 0, "n": 1, "log_name": "stage0-1.log"})
    j = client.get(f"/workflows/runs/{rid}").json()
    assert j["live"]["command"] == "pytest -q"
    assert "log_name" not in j["live"]
    assert j["live"]["progress_line"] == "9 of 63 tests done, 2 failed"
    assert j["stage_state"]["0"]["status_text"] == "running `pytest -q` (0 of 1 commands passed)"


def test_old_run_without_stage_state(client, monkeypatch):
    pid = _project(client)
    rid = _run(pid, stages=[{"name": "S", "items": []}], state={})
    _patch(monkeypatch)
    d = client.get(f"/workflows/runs/{rid}").json()
    assert d["stage_state"] == {} and d["gate_runs"] == [] and d["log"] == []
    assert client.get("/workflows/runs").status_code == 200


def test_held_others_only_visible(client, monkeypatch):
    pid = _project(client)
    rid = _run(pid, state={"0": {"status": "held", "reason": "wait"}})
    _run(pid, name="visible-other")
    p2 = _project(client)
    _add(WorkflowRun(
        workflow_id=uuid.uuid4().hex, name="hidden-other", status="running", current_stage=0,
        project_ids=[p2], stages=[],
    ))
    # shares pid with the run, but the viewer is not a member of p2; it IS visible via pid
    u = _user(client, pid, "contributor")
    _patch(monkeypatch)
    s0 = u.get(f"/workflows/runs/{rid}").json()["stage_state"]["0"]
    assert "visible-other" in s0["others"] and "hidden-other" not in s0["others"]
    # an admin-only-visible overlapping run: touches pid and a second project the viewer lacks
    # (still visible through pid), so make the overlap through a project only the run shares
    assert s0["others_more"] == 0


def test_held_others_more_counts_only_visible(client, monkeypatch):
    pa, pb = _project(client), _project(client)
    rid = _run(pa, state={"0": {"status": "held"}})

    async def both():
        async with SessionLocal() as s:
            run = await s.get(WorkflowRun, rid)
            run.project_ids = [pa, pb]
            await s.commit()

    asyncio.run(both())
    for i in range(6):
        _run(pa, name=f"vis-{i}")
    # shares only pb with the held run: the viewer (member of pa only) cannot see it
    _run(pb, name="invisible")
    u = _user(client, pa, "contributor")
    _patch(monkeypatch)
    s0 = u.get(f"/workflows/runs/{rid}").json()["stage_state"]["0"]
    assert len(s0["others"]) == 5 and s0["others_more"] == 1
    assert "invisible" not in s0["others"]
    # an admin sees all 7
    a = client.get(f"/workflows/runs/{rid}").json()["stage_state"]["0"]
    assert len(a["others"]) == 5 and a["others_more"] == 2


def test_gate_output_hidden_for_other_project(client, monkeypatch):
    pa, pb = _project(client), _project(client)
    stages = [
        {"name": "A", "kind": "gate", "run": ["x"], "project": pa},
        {"name": "B", "kind": "gate", "run": ["y"], "project": pb},
    ]
    state = {
        "0": {"status": "passed", "summary": "Gate A ok", "reason": None},
        "1": {"status": "failed", "summary": "Gate B failed: y, 2 failed: secret_test", "reason": "y, exit 1: secret_test",
              "hits": ["touches /etc"], "flaky": ["secret_test"], "handout": "h",
              "fix_task": "ft-1", "fix_check": "fc-1", "fix_pending": 1, "fix_round": 1},
    }
    rid = _run(pa, stages=stages, state=state, current=1)
    async def addpid():
        async with SessionLocal() as s:
            run = await s.get(WorkflowRun, rid)
            run.project_ids = [pa, pb]
            await s.commit()
    asyncio.run(addpid())
    ga, gb = _gate_row(rid, "stage0-1.log", 0), _gate_row(rid, "stage1-1.log", 1)
    d = executor._run_dir(rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "stage1-1.log").write_text("hostname-leak\n")
    u = _user(client, pa, "contributor")  # sees the run through A only
    _patch(monkeypatch, live={"stage_index": 1, "command": "y", "k": 0, "n": 1, "log_name": "stage1-1.log"})
    j = u.get(f"/workflows/runs/{rid}").json()
    assert [g["id"] for g in j["gate_runs"]] == [ga]
    assert j["live"] is None
    s1 = j["stage_state"]["1"]
    assert s1["hidden"] is True and s1["status"] == "failed" and "status_text" in s1
    for k in ("summary", "hits", "reason", "others", "flaky", "fix_task", "fix_check", "fix_pending", "fix_round"):
        assert k not in s1
    assert "secret_test" not in str(j)
    assert j["stage_state"]["0"]["summary"] == "Gate A ok" and "hidden" not in j["stage_state"]["0"]
    assert u.get(f"/workflows/runs/{rid}/gate-runs/{gb}/log").status_code == 404
    assert u.get(f"/workflows/runs/{rid}/gate-runs/{ga}/log").status_code == 200
    # an admin sees everything
    a = client.get(f"/workflows/runs/{rid}").json()
    assert len(a["gate_runs"]) == 2 and a["stage_state"]["1"]["summary"].startswith("Gate B")
    assert client.get(f"/workflows/runs/{rid}/gate-runs/{gb}/log").json()["lines"] == ["hostname-leak"]


def test_list_has_no_log_or_stage_state(client):
    pid = _project(client)
    rid = _run(pid, state={"0": {"status": "running"}})
    row = next(r for r in client.get("/workflows/runs").json() if r["id"] == rid)
    assert "log" not in row and "stage_state" not in row


def test_approve_reject_permissions(client, monkeypatch):
    pid = _project(client)
    stages = [{"name": "Sign", "kind": "approval", "project": pid, "message": "ok?"}]
    creator = _user(client, pid, "contributor")
    viewer = _user(client, pid, "contributor")  # a member who did not start the run
    rid = _run(pid, stages=stages, state={"0": {"status": "waiting_approval"}}, created_by=creator.user_id)
    fr = _patch(monkeypatch)
    assert viewer.post(f"/workflows/runs/{rid}/stages/0/approve").status_code == 403
    assert viewer.post(f"/workflows/runs/{rid}/stages/0/reject", json={"reason": "no"}).status_code == 403
    assert creator.post(f"/workflows/runs/{rid}/stages/0/approve").status_code == 200
    r = creator.post(f"/workflows/runs/{rid}/stages/0/reject", json={"reason": "bad"})
    assert r.status_code == 200
    assert [c[0] for c in fr.calls] == ["approve", "reject"] and fr.calls[1][3] == "bad"
    assert creator.post(f"/workflows/runs/{rid}/stages/5/approve").status_code == 404
    fr.err = "this step is not waiting for approval"
    r = creator.post(f"/workflows/runs/{rid}/stages/0/approve")
    assert r.status_code == 409 and "not waiting" in r.json()["detail"]


@pytest.mark.parametrize("reason", ["\x01\x02", "\x07 \x1b", "\u200b"])
def test_reject_reason_of_only_control_characters_is_an_empty_reason(client, reason):
    """Cleaned to nothing, it is refused exactly as an empty reason is (never 409); the step stays waiting."""
    pid = _project(client)
    stages = [{"name": "Sign", "kind": "approval", "project": pid, "message": "ok?"}]
    rid = _run(pid, stages=stages, state={"0": {"status": "waiting_approval"}})
    empty = client.post(f"/workflows/runs/{rid}/stages/0/reject", json={"reason": ""})
    r = client.post(f"/workflows/runs/{rid}/stages/0/reject", json={"reason": reason})
    assert r.status_code == empty.status_code == 422
    assert r.json()["detail"][0]["msg"] == empty.json()["detail"][0]["msg"]
    assert "a reason of 1 to 500 characters is required" in r.json()["detail"][0]["msg"]
    assert client.get(f"/workflows/runs/{rid}").json()["stage_state"]["0"]["status"] == "waiting_approval"


def test_allow_permissions(client, monkeypatch):
    pid = _project(client)
    other = _project(client)
    contrib = _user(client, pid, "contributor")
    maint = _user(client, pid, "maintainer")
    other_maint = _user(client, other, "maintainer")
    _grant(client, pid, other_maint.user_id, "contributor")
    rid = _run(pid, state={"0": {"status": "needs_approval"}}, created_by=contrib.user_id)
    fr = _patch(monkeypatch)
    assert contrib.post(f"/workflows/runs/{rid}/stages/0/allow").status_code == 403
    assert other_maint.post(f"/workflows/runs/{rid}/stages/0/allow").status_code == 403
    assert maint.post(f"/workflows/runs/{rid}/stages/0/allow").status_code == 200
    assert client.post(f"/workflows/runs/{rid}/stages/0/allow").status_code == 200
    assert len(fr.calls) == 2
    assert client.post(f"/workflows/runs/{rid}/stages/9/allow").status_code == 404
    fr.err = "this gate is not waiting for an allowance"
    assert client.post(f"/workflows/runs/{rid}/stages/0/allow").status_code == 409


def test_log_tail_redacts_and_caps(client, monkeypatch):
    pid = _project(client)
    secret = "s3cr3t-token-value"

    async def setenv():
        async with SessionLocal() as s:
            pr = await s.get(Project, pid)
            pr.env = {"API": secret, "SHORT": "abc"}
            await s.commit()

    asyncio.run(setenv())
    rid = _run(pid)
    d = executor._run_dir(rid)
    d.mkdir(parents=True, exist_ok=True)
    body = "".join(f"line {i}\n" for i in range(300)) + f"token {secret} end\nabc ok\x00\n"
    (d / "stage0-1.log").write_text(body)
    gid = _gate_row(rid, log_name="stage0-1.log")
    out = client.get(f"/workflows/runs/{rid}/gate-runs/{gid}/log").json()
    assert len(out["lines"]) == 200 and out["truncated"] is True
    txt = "\n".join(out["lines"])
    assert secret not in txt and "token [redacted] end" in txt
    assert "abc ok" in txt and "\x00" not in txt
    assert "stage0-1.log" not in str(out)
    # a missing file
    g2 = _gate_row(rid, log_name="stage0-9.log")
    assert client.get(f"/workflows/runs/{rid}/gate-runs/{g2}/log").json() == {"lines": [], "truncated": False}
    # a gate row of another run is a 404
    other = _run(pid)
    assert client.get(f"/workflows/runs/{other}/gate-runs/{gid}/log").status_code == 404


def test_log_tail_masks_secret_split_by_zero_width(client):
    pid = _project(client)
    secret = "zw-secret-value-42"

    async def setenv():
        async with SessionLocal() as s:
            pr = await s.get(Project, pid)
            pr.env = {"API": secret}
            await s.commit()

    asyncio.run(setenv())
    rid = _run(pid)
    d = executor._run_dir(rid)
    d.mkdir(parents=True, exist_ok=True)
    (d / "stage0-1.log").write_text("token zw-secr\u200bet-value-42 end\n")
    gid = _gate_row(rid, log_name="stage0-1.log")
    out = client.get(f"/workflows/runs/{rid}/gate-runs/{gid}/log").json()
    txt = "\n".join(out["lines"])
    assert "zw-secr" not in txt and "value-42" not in txt and "[redacted]" in txt


def test_log_invisible_run_404(client):
    pid = _project(client)
    rid = _run(pid)
    gid = _gate_row(rid)
    u = _user(client)
    assert u.get(f"/workflows/runs/{rid}/gate-runs/{gid}/log").status_code == 404


def test_live_runs_gate_stage(client):
    pid = _project(client)
    stages = [
        {"name": "A", "kind": "gate", "run": ["x"], "project": pid},
        {"name": "B", "kind": "approval", "project": pid},
        {"name": "C", "kind": "gate", "run": ["y"], "project": pid},
    ]
    rid = _run(pid, stages=stages, current=1, state={"0": {"status": "passed"}, "1": {"status": "waiting_approval"}})
    item = next(i for i in client.get("/workflows/runs/live").json() if i["id"] == rid)
    assert [s["state"] for s in item["stages"]] == ["done", "waiting_approval", "next"]
    rid = _run(pid, stages=stages, current=0, state={"0": {"status": "running"}})
    item = next(i for i in client.get("/workflows/runs/live").json() if i["id"] == rid)
    assert [s["state"] for s in item["stages"]] == ["current", "next", "next"]
    rid = _run(pid, stages=stages, current=0, state={"0": {"status": "failed"}})
    item = next(i for i in client.get("/workflows/runs/live").json() if i["id"] == rid)
    assert item["stages"][0]["state"] == "failed"


def test_retried_stage_tasks_report_their_attempt(client, monkeypatch):
    from app.models import Task

    pid = _project(client)
    rid = _run(pid, stages=[{"name": "S", "items": []}], state={"0": {"attempt": 1, "status": "running"}})
    for att in (0, 1):
        _add(Task(title=f"t{att}", prompt="p", project_id=pid, status="failed" if att == 0 else "running",
                  workflow_run_id=rid, stage_index=0, stage_attempt=att))
    _patch(monkeypatch)
    d = client.get(f"/workflows/runs/{rid}").json()
    by_title = {t["title"]: t for t in d["tasks"]}
    assert by_title["t0"]["stage_attempt"] == 0 and by_title["t1"]["stage_attempt"] == 1
    assert d["stage_state"]["0"]["attempt"] == 1


def test_old_run_readback_before_0014(client, monkeypatch):
    from app.models import Task

    pid = _project(client)
    rid = _run(pid, stages=[{"name": "A", "items": []}, {"name": "B", "items": []}, {"name": "C", "items": []}],
               state={}, status="completed", current=2)
    _add(Task(title="old", prompt="p", project_id=pid, status="completed", workflow_run_id=rid, stage_index=0))
    _patch(monkeypatch)
    d = client.get(f"/workflows/runs/{rid}").json()
    assert d["stage_state"] == {} and d["log"] == [] and d["gate_runs"] == []
    assert d["tasks"][0]["stage_attempt"] == 0
    assert d["totals"]["stages_done"] == 3
    assert d["totals"]["line"].startswith("So far: 3 of 3 steps done")


def test_reject_reason_validation_is_422(client, monkeypatch):
    pid = _project(client)
    stages = [{"name": "Sign", "kind": "approval", "project": pid, "message": "ok?"}]
    rid = _run(pid, stages=stages, state={"0": {"status": "waiting_approval"}})
    fr = _patch(monkeypatch)
    url = f"/workflows/runs/{rid}/stages/0/reject"
    for bad in ("", "   ", "x" * 501):
        assert client.post(url, json={"reason": bad}).status_code == 422
    assert fr.calls == []
    assert client.post(url, json={"reason": "x" * 500}).status_code == 200
