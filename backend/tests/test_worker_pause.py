"""Pause and resume a workflow run, the worker's part (Task 2): a person's pause stops a step without
failing it (no retry, no recovery count), parks queued steps of a held run on pickup, and Resume continues
the step's own session with the paused note (a fresh conversation when it can't, C1).

State is built directly (rows, events, a task-dir spool), like tests/test_resume_recovery.py; the stand-in
claude is tests/mock_claude.sh ([hang], [prompt-probe:KEY], [env-probe:KEY])."""

import asyncio
import time
import uuid
from datetime import datetime, timezone

from sqlalchemy import func, select

import conftest
from app.database import SessionLocal
from app.main import app
from app.models import Task, TaskEvent, WorkflowRun
from app.resume import recovery
from app.resume.texts import NO_SESSION_NOTE, PAUSED_HEAD, PAUSED_NOTE
from app.runpause import PAUSE_WHY
from conftest import env_probe_key, login_as, read_probe_args, wait_task


def _uid():
    return uuid.uuid4().hex[:8]


def run(coro):
    return asyncio.run(coro)


def _now():
    return datetime.now(timezone.utc)


def portal():
    return conftest._ADMIN_CLIENT.portal


def worker():
    return app.state.worker


def mk_run(held=False):
    rid = uuid.uuid4().hex

    async def go():
        async with SessionLocal() as s:
            # a finished stand-in run: the runner's tick never advances it
            s.add(WorkflowRun(id=rid, workflow_id="w", name="pause test", input="", stages=[],
                              status="completed", held_at=_now() if held else None,
                              held_by_name="Pat" if held else None))
            await s.commit()

    run(go())
    return rid


def hold_run(rid, held=True):
    async def go():
        async with SessionLocal() as s:
            r = await s.get(WorkflowRun, rid)
            r.held_at = _now() if held else None
            await s.commit()

    run(go())


def mk_task(**kw):
    tid = kw.pop("id", None) or uuid.uuid4().hex

    async def go():
        async with SessionLocal() as s:
            s.add(Task(id=tid, title=kw.pop("title", "t"), prompt=kw.pop("prompt", "original work"),
                       root_id=kw.pop("root_id", tid), status=kw.pop("status", "running"),
                       started_at=kw.pop("started_at", _now()), **kw))
            await s.commit()

    run(go())
    return tid


def get_task(tid):
    async def go():
        async with SessionLocal() as s:
            return await s.get(Task, tid)

    return run(go())


def set_task(tid, **fields):
    async def go():
        async with SessionLocal() as s:
            t = await s.get(Task, tid)
            if t is None:  # (deleted by the test)
                return
            for k, v in fields.items():
                setattr(t, k, v)
            await s.commit()

    run(go())


def add_events(task_id, evs):
    async def go():
        async with SessionLocal() as s:
            top = (await s.execute(select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task_id))).scalar()
            for seq, (etype, payload) in enumerate(evs, start=(top or 0) + 1):
                s.add(TaskEvent(task_id=task_id, seq=seq, type=etype, payload=payload))
            await s.commit()

    run(go())


def events(task_id, etype=None):
    async def go():
        async with SessionLocal() as s:
            q = select(TaskEvent).where(TaskEvent.task_id == task_id).order_by(TaskEvent.seq)
            return list((await s.execute(q)).scalars().all())

    return [e for e in run(go()) if etype is None or e.type == etype]


def probe_prompt(key):
    f = conftest._PROBES / f"{key}.prompt"
    return f.read_text() if f.exists() else None


def session_file(user_id, session_id):
    from pathlib import Path

    from app.config import settings

    d = Path(settings.workspaces_dir) / "_users" / user_id / "claude" / "projects" / "x"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{session_id}.jsonl").write_text("{}\n")


def _owner(client):
    owner = login_as(f"wp-{_uid()}@test.local")
    r = owner.put("/me/credentials", json={"claude_token": f"fake-oauth-{uuid.uuid4().hex}",
                                           "claude_kind": "oauth_token"})
    assert r.status_code == 200, r.text
    return owner


def wait_for(pred, timeout=20.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        v = pred()
        if v:
            return v
        time.sleep(0.2)
    return pred()


def _end(tid):
    """A test's cleanup: a live run is stopped (its process never holds a worker slot for later tests)."""
    portal().call(worker().cancel, tid)
    set_task(tid, status="cancelled")


def submit(tid):
    t = get_task(tid)
    portal().call(worker().submit, tid, t.priority, t.created_at)


def _paused_record(key=None):
    return {"at": _now().isoformat(), "why": PAUSE_WHY, "in_flight": [], "gone": [], "recent_writes": [],
            "since_save": [], "last_words": f"about to migrate [prompt-probe:{key}] [env-probe:{key}]",
            "pending": True, "paused": True, "external": False, "resume_before": None}


def _recover_live(tid, why="server restart"):
    """recover() on the app's own worker; any requeue is held (recorded, not run)."""
    w = worker()
    held = []

    async def hold(task_id, priority, created_at):
        held.append((task_id, priority, created_at))

    real = w._enqueue
    w._enqueue = hold
    try:
        out = portal().call(w.recover, tid, why)
    finally:
        w._enqueue = real
    return out, held


# ---- pause a running step --------------------------------------------------------------------------


def test_pause_stops_a_running_step_without_failing_it(client, tmp_path):
    owner = _owner(client)
    rid = mk_run()
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workflow_run_id=rid,
                  workspace_dir=str(tmp_path))
    try:
        submit(tid)
        assert wait_for(lambda: (lambda t: t.status == "running" and t.session_id)(get_task(tid)))
        hold_run(rid)
        portal().call(worker().pause, tid)
        assert wait_for(lambda: get_task(tid).status == "paused"), get_task(tid).status
        t = get_task(tid)
        assert t.recoveries == 0 and t.attempt == 0 and t.resume_session_id == t.session_id == "test-session"
        assert t.recovery["paused"] is True and t.recovery["pending"] is True
        assert t.recovery["why"] == PAUSE_WHY
        assert t.run_pgid is None and t.heartbeat_at is None and t.completed_at is None
        paused = events(tid, "paused")
        assert paused and paused[-1].payload["why"] == PAUSE_WHY and "at" in paused[-1].payload
        assert paused[-1].payload["in_flight"] >= 1  # the hanging Bash call
        assert not events(tid, "retry") and not events(tid, "completed") and not events(tid, "recovery")
        assert tid not in worker()._pausing and tid not in worker()._usage and tid not in worker()._run_ctx
    finally:
        _end(tid)


def test_resume_continues_its_own_session_with_the_note(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    rid = mk_run()
    tid = mk_task(status="paused", created_by=owner.user_id, workflow_run_id=rid, session_id="s1",
                  resume_session_id="s1", workspace_dir=str(tmp_path), recovery=_paused_record(key))
    add_events(tid, [("text_output", {"text": f"about to migrate [prompt-probe:{key}] [env-probe:{key}]"})])
    session_file(owner.user_id, "s1")
    assert portal().call(worker().resume_paused, tid) is True
    finished = wait_task(owner, tid, timeout=60)
    assert finished["status"] == "completed", finished.get("error")
    args = read_probe_args(key)
    assert args is not None and args[args.index("--resume") + 1] == "s1"
    prompt = probe_prompt(key)
    # a Context Store doc another test left (global scope) puts its index first: the record leads what follows
    body = prompt.split("\n\n---\n\n# Task\n\n", 1)[1] if prompt.startswith("## Knowledge Base") else prompt
    assert PAUSED_NOTE in body and body.startswith(PAUSED_HEAD)
    t = get_task(tid)
    assert t.recoveries == 0 and t.recovery["pending"] is False
    # a second resume of a finished step does nothing
    assert portal().call(worker().resume_paused, tid) is False


def test_resume_without_a_session_starts_fresh_and_notes_the_run(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    rid = mk_run()
    original = f"original work [prompt-probe:{key}] [env-probe:{key}]"
    tid = mk_task(status="paused", title="Build step", prompt=original, created_by=owner.user_id,
                  workflow_run_id=rid, session_id="gone1", resume_session_id="gone1",
                  workspace_dir=str(tmp_path), recovery=_paused_record(key))
    notes = []

    async def note(run_id, text, details):
        notes.append((run_id, text, details))

    w = worker()
    w.run_note = note
    try:
        assert portal().call(w.resume_paused, tid) is True
        finished = wait_task(owner, tid, timeout=60)
    finally:
        w.run_note = None
    assert finished["status"] == "completed", finished.get("error")
    assert "--resume" not in read_probe_args(key)
    prompt = probe_prompt(key)
    assert PAUSED_HEAD in prompt
    assert prompt.endswith(f"# Task\n\n{original}")
    assert notes == [(rid, "Build step: started a new conversation", NO_SESSION_NOTE)]
    assert get_task(tid).recoveries == 0


def test_resume_never_reported_session_notes_the_run_too(client, tmp_path):
    """C1: a step killed before Claude reported a session has no session to continue either."""
    owner = _owner(client)
    key = env_probe_key()
    rid = mk_run()
    tid = mk_task(status="paused", title="Early", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]",
                  created_by=owner.user_id, workflow_run_id=rid, workspace_dir=str(tmp_path),
                  recovery=_paused_record(key))
    notes = []

    async def note(run_id, text, details):
        notes.append((run_id, text, details))

    w = worker()
    w.run_note = note
    try:
        assert portal().call(w.resume_paused, tid) is True
        finished = wait_task(owner, tid, timeout=60)
    finally:
        w.run_note = None
    assert finished["status"] == "completed", finished.get("error")
    assert "--resume" not in read_probe_args(key)
    assert notes == [(rid, "Early: started a new conversation", NO_SESSION_NOTE)]


def test_run_note_failure_never_stops_the_step(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    rid = mk_run()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workflow_run_id=rid, workspace_dir=str(tmp_path), recovery=_paused_record(key))

    async def boom(*a):
        raise RuntimeError("note failed")

    w = worker()
    w.run_note = boom
    try:
        assert portal().call(w.resume_paused, tid) is True
        finished = wait_task(owner, tid, timeout=60)
    finally:
        w.run_note = None
    assert finished["status"] == "completed", finished.get("error")


def test_resume_only_moves_a_paused_row(client):
    tid = mk_task(status="queued")
    try:
        assert portal().call(worker().resume_paused, tid) is False
        assert get_task(tid).status == "queued"
    finally:
        _end(tid)


def test_success_racing_pause_keeps_its_result(client, tmp_path, monkeypatch):
    owner = _owner(client)
    rid = mk_run()
    tid = mk_task(status="queued", prompt="quick work", created_by=owner.user_id, workflow_run_id=rid,
                  workspace_dir=str(tmp_path))
    w = worker()
    real = w._consume_stdout

    async def consume(proc, emit, result, ctx):
        await real(proc, emit, result, ctx)
        if ctx["task_id"] == tid:
            w._pausing.add(tid)  # Pause lands just as the run ends with its result

    monkeypatch.setattr(w, "_consume_stdout", consume)
    submit(tid)
    finished = wait_task(owner, tid, timeout=60)
    assert finished["status"] == "completed", finished.get("error")
    assert not events(tid, "paused") and tid not in w._pausing


# ---- park on pickup ----------------------------------------------------------------------------------


def test_queued_step_of_a_held_run_is_parked_on_pickup(client):
    owner = _owner(client)
    rid = mk_run(held=True)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workflow_run_id=rid)
    try:
        submit(tid)
        assert wait_for(lambda: get_task(tid).status == "paused"), get_task(tid).status
        time.sleep(0.5)
        assert get_task(tid).status == "paused" and not events(tid, "started")
    finally:
        _end(tid)


def test_pause_of_a_queued_step_parks_it_at_once(client):
    tid = mk_task(status="queued", prompt="stay [hang]")
    try:
        portal().call(worker().pause, tid)
        assert get_task(tid).status == "paused"
        submit(tid)  # its queue entry: parked on pickup, never run
        assert wait_for(lambda: tid not in worker()._pausing)
        assert get_task(tid).status == "paused" and not events(tid, "started")
    finally:
        _end(tid)


# ---- restart recovery respects the hold ---------------------------------------------------------------


def test_restart_recovery_of_a_held_run_parks_without_counting(client, tmp_path):
    owner = _owner(client)
    rid = mk_run(held=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    tid = mk_task(created_by=owner.user_id, session_id="s1", workspace_dir=str(ws), workflow_run_id=rid,
                  recoveries=1)
    add_events(tid, [("tool_use", {"name": "Bash", "input": {"command": "make migrate", "description": "m"},
                                   "id": "tB"})])
    try:
        out, held = _recover_live(tid)
        assert out == "paused" and held == []
        t = get_task(tid)
        assert t.status == "paused" and t.recoveries == 1 and t.recovery["paused"] is True
        assert t.recovery["pending"] is True and t.resume_session_id == "s1"
        assert events(tid, "paused") and not events(tid, "recovery")
    finally:
        _end(tid)


def test_restart_recovery_of_a_held_run_never_gives_up(client):
    rid = mk_run(held=True)
    tid = mk_task(workflow_run_id=rid, recoveries=recovery.MAX_RECOVERIES)
    try:
        out, held = _recover_live(tid)
        assert out == "paused" and held == []
        assert get_task(tid).status == "paused"
    finally:
        _end(tid)


# ---- cancel ---------------------------------------------------------------------------------------------


def test_cancel_ends_a_paused_task(client):
    tid = mk_task(status="paused", recovery=_paused_record())
    portal().call(worker().cancel, tid)
    t = get_task(tid)
    assert t.status == "cancelled" and t.completed_at is not None
    assert tid not in worker()._cancelled


# ---- the record's head -------------------------------------------------------------------------------


def test_render_record_uses_the_paused_head():
    now = _now()
    assert recovery.render_record({"paused": True, "at": now.isoformat()}, False).startswith(PAUSED_HEAD)
    assert not recovery.render_record({"at": now.isoformat(), "why": "x"}, False).startswith(PAUSED_HEAD)


def test_cancel_of_a_paused_queued_step_never_runs_its_stale_entry(client):
    """Paused while queued (its queue entry still out), then cancelled: the entry never runs the step."""
    tid = mk_task(status="queued", prompt="stay [hang]")
    portal().call(worker().pause, tid)
    portal().call(worker().cancel, tid)
    assert get_task(tid).status == "cancelled"
    submit(tid)  # the stale entry
    time.sleep(1.0)
    assert get_task(tid).status == "cancelled" and not events(tid, "started")


def test_pause_during_setup_stops_the_run_at_spawn(client, tmp_path, monkeypatch):
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    w = worker()
    real = w._spawn_handoff

    async def spawn_handoff(task_id, workspace, secrets):
        if task_id == tid:
            w._pausing.add(tid)  # Pause lands after pickup, before the process exists
        return await real(task_id, workspace, secrets)

    monkeypatch.setattr(w, "_spawn_handoff", spawn_handoff)
    try:
        submit(tid)
        assert wait_for(lambda: get_task(tid).status == "paused", timeout=15), get_task(tid).status
        assert events(tid, "paused") and not events(tid, "completed")
    finally:
        _end(tid)


# ---- fix round 1 -------------------------------------------------------------------------------------


def test_resume_while_the_stopped_run_winds_down_never_fails_it(client, tmp_path, monkeypatch):
    """Resume called after the SIGTERM but before the row reads `paused`: the run still ends paused."""
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    w = worker()
    real = w._consume_stdout
    answers = []

    async def consume(proc, emit, result, ctx):
        await real(proc, emit, result, ctx)
        if ctx["task_id"] == tid:
            answers.append(await w.resume_paused(tid))  # the row is still `running` here

    monkeypatch.setattr(w, "_consume_stdout", consume)
    try:
        submit(tid)
        assert wait_for(lambda: get_task(tid).status == "running" and get_task(tid).session_id)
        portal().call(w.pause, tid)
        assert wait_for(lambda: get_task(tid).status == "paused"), get_task(tid).status
        assert answers == [False]
        t = get_task(tid)
        assert t.attempt == 0 and t.error is None
        assert not events(tid, "retry") and not events(tid, "completed") and events(tid, "paused")
    finally:
        _end(tid)


def test_paused_and_resumed_before_pickup_runs_once(client, tmp_path):
    """Paused while queued and resumed before the worker picked it: the old queue entry and the resume's
    entry run the step once."""
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="quick work", created_by=owner.user_id, workspace_dir=str(tmp_path))
    portal().call(worker().pause, tid)
    assert portal().call(worker().resume_paused, tid) is True
    submit(tid)  # the entry it had before the pause
    assert wait_task(owner, tid, timeout=60)["status"] == "completed"
    time.sleep(1.0)
    assert len(events(tid, "started")) == 1 and get_task(tid).status == "completed"


def test_paused_during_retry_backoff_and_resumed_runs_once(client, tmp_path):
    """Paused in a retry backoff and resumed before it ends: the backoff's timer finds the step already
    running and never starts a second process."""
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    w = worker()
    t = get_task(tid)
    try:
        portal().call(w.pause, tid)
        assert portal().call(w.resume_paused, tid) is True
        assert wait_for(lambda: get_task(tid).status == "running" and get_task(tid).session_id)
        portal().call(w._retry_after, tid, 0.0, t.priority, t.created_at)  # the backoff's timer fires
        time.sleep(1.5)
        assert len(events(tid, "started")) == 1 and get_task(tid).status == "running"
    finally:
        portal().call(w.cancel, tid)
        assert wait_task(owner, tid, timeout=60)["status"] == "cancelled"


def test_a_stale_entry_never_takes_a_row_that_is_not_queued(client, tmp_path):
    """The load block moves only a queued row to running (a row awaiting approval stays put)."""
    owner = _owner(client)
    tid = mk_task(status="awaiting_approval", prompt="quick work", created_by=owner.user_id,
                  workspace_dir=str(tmp_path))
    try:
        submit(tid)
        time.sleep(1.0)
        assert get_task(tid).status == "awaiting_approval" and not events(tid, "started")
    finally:
        _end(tid)


# ---- fix wave (final review) -------------------------------------------------------------------------


def _usage_line(cost_tokens=200000):
    return {"type": "assistant", "message": {"id": f"m-{_uid()}", "model": "claude-opus-5-5", "content": [],
                                             "usage": {"input_tokens": cost_tokens, "output_tokens": 1000}}}


def test_cancel_during_the_pause_wind_down_ends_the_step_cancelled(client, tmp_path, monkeypatch):
    """I1: Cancel lands while _stop_for_pause is still at work (process gone, row not parked yet): the step
    ends cancelled, never parked `paused` for a run that is over."""
    from app.resume import handoff

    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    w = worker()
    real = handoff.snapshot

    async def snapshot(task_id, reason, **kw):
        if task_id == tid and reason == "paused":
            await w.cancel(tid)  # proc is gone, the row still reads `running`
        return await real(task_id, reason, **kw)

    monkeypatch.setattr(handoff, "snapshot", snapshot)
    submit(tid)
    assert wait_for(lambda: get_task(tid).status == "running" and get_task(tid).session_id)
    portal().call(w.pause, tid)
    assert wait_for(lambda: get_task(tid).status in ("cancelled", "paused")), get_task(tid).status
    time.sleep(0.3)
    t = get_task(tid)
    assert t.status == "cancelled" and t.completed_at is not None
    assert tid not in w._cancelled and tid not in w._pausing


def test_cancel_during_a_held_recovery_ends_the_step_cancelled(client, monkeypatch):
    """I1: the same race in recover()'s held branch."""
    from app.resume import handoff

    rid = mk_run(held=True)
    tid = mk_task(workflow_run_id=rid, recovery={**_paused_record(), "paused": False, "spent_before": 0.3})
    w = worker()
    real = handoff.snapshot

    async def snapshot(task_id, reason, **kw):
        if task_id == tid:
            await w.cancel(tid)
        return await real(task_id, reason, **kw)

    monkeypatch.setattr(handoff, "snapshot", snapshot)
    _seed_usage_row(tid, 0.2)  # the cut-off segment's last estimate
    out, held = _recover_live(tid)
    assert out == "cancelled" and held == []
    t, row = get_task(tid), usage_row(tid)
    assert t.status == "cancelled" and tid not in w._cancelled
    # Backlog E: the earlier segments (0.3) and the cut-off one (0.2), on the step and its usage row alike
    assert abs(t.total_cost_usd - 0.5) < 1e-9 and abs(row.est_cost_usd - 0.5) < 1e-9


def _cancel_lands_at_park(monkeypatch, w, tid):
    """Cancel lands while the paused row is being committed: cancel() read the row still `running` (so it
    ended nothing) and only its mark is left."""
    real = type(w)._park_row

    def park(t, *a, **kw):
        real(t, *a, **kw)
        if t.id == tid:
            w._cancelled.add(tid)

    monkeypatch.setattr(type(w), "_park_row", staticmethod(park))


def test_cancel_while_the_paused_row_commits_ends_the_step_cancelled(client, tmp_path, monkeypatch):
    """Backlog A: a cancel mark left after _stop_for_pause committed the paused row ends it cancelled."""
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    w = worker()
    _cancel_lands_at_park(monkeypatch, w, tid)
    submit(tid)
    assert wait_for(lambda: get_task(tid).status == "running" and get_task(tid).session_id)
    portal().call(w.pause, tid)
    assert wait_for(lambda: get_task(tid).status == "cancelled"), get_task(tid).status
    time.sleep(0.3)
    t = get_task(tid)
    assert t.status == "cancelled" and t.completed_at is not None
    assert tid not in w._cancelled and tid not in w._pausing


def test_cancel_while_a_held_recovery_parks_ends_the_step_cancelled(client, monkeypatch):
    """Backlog A: the same after recover()'s held branch committed the paused row."""
    rid = mk_run(held=True)
    tid = mk_task(workflow_run_id=rid)
    w = worker()
    _cancel_lands_at_park(monkeypatch, w, tid)
    out, held = _recover_live(tid)
    assert held == []
    t = get_task(tid)
    assert t.status == "cancelled" and t.completed_at is not None and tid not in w._cancelled


def _completed_publishes(monkeypatch, tid):
    from app.events import broker

    seen = []
    real = broker.publish

    async def publish(task_id, ev):
        if task_id == tid and ev.get("type") == "completed":
            seen.append(ev)
        return await real(task_id, ev)

    monkeypatch.setattr(broker, "publish", publish)
    return seen


def test_late_cancel_end_leaves_a_row_resumed_meanwhile_alone(client, monkeypatch):
    """Fix round 1: the late cancel end reads the row `paused`, then a Resume queues it while the end is at
    work (its critical-path warning): the row stays queued, no `completed` event, its paused cost unfolded."""
    tid = mk_task(status="paused", recovery={**_paused_record(), "spent_before": 0.3})
    w = worker()
    seen = _completed_publishes(monkeypatch, tid)
    real = w._emit_critical_paths

    async def resumed_meanwhile(task_id, ctx, emit):
        if task_id == tid:
            async with SessionLocal() as s:
                (await s.get(Task, tid)).status = "queued"
                await s.commit()
        return await real(task_id, ctx, emit)

    monkeypatch.setattr(w, "_emit_critical_paths", resumed_meanwhile)
    w._cancelled.add(tid)
    w._run_edits[tid] = [{"tool": "Edit", "path": "x.py"}]
    try:
        ended = portal().call(w._end_if_cancelled_paused, tid)
    finally:
        w._cancelled.discard(tid)
        w._run_edits.pop(tid, None)
    t = get_task(tid)
    assert ended is False and t.status == "queued" and t.completed_at is None
    assert seen == [] and t.total_cost_usd is None and abs(t.recovery["spent_before"] - 0.3) < 1e-9
    set_task(tid, status="cancelled")


def test_a_lost_cancel_end_race_writes_nothing(client, monkeypatch):
    """Backlog E: the late cancel end loses its race (a Resume queued the row meanwhile): its write is rolled
    back, the usage row keeps its figure and no `completed` event goes out."""
    tid = mk_task(status="paused", recovery={**_paused_record(), "spent_before": 0.3})
    _seed_usage_row(tid, 0.1)
    w = worker()
    seen = _completed_publishes(monkeypatch, tid)
    real = w._emit_critical_paths

    async def resumed_meanwhile(task_id, ctx, emit):
        if task_id == tid:
            async with SessionLocal() as s:
                (await s.get(Task, tid)).status = "queued"
                await s.commit()
        return await real(task_id, ctx, emit)

    monkeypatch.setattr(w, "_emit_critical_paths", resumed_meanwhile)
    w._cancelled.add(tid)
    w._run_edits[tid] = [{"tool": "Edit", "path": "x.py"}]
    try:
        ended = portal().call(w._end_if_cancelled_paused, tid)
    finally:
        w._cancelled.discard(tid)
        w._run_edits.pop(tid, None)
    t, row = get_task(tid), usage_row(tid)
    assert ended is False and seen == [] and t.status == "queued" and t.completed_at is None
    assert t.total_cost_usd is None and abs(t.recovery["spent_before"] - 0.3) < 1e-9
    assert abs(row.est_cost_usd - 0.1) < 1e-9
    set_task(tid, status="cancelled")


def _both_read_first(monkeypatch, tid):
    """The worker's sessions: the first two reads of row ``tid`` wait for each other (both see it `paused`
    before either acts on it)."""
    from app import worker as worker_mod

    real = worker_mod.SessionLocal
    arrived, both_in = [], asyncio.Event()

    class Session:
        def __init__(self):
            self._cm = real()

        async def __aenter__(self):
            self._s = await self._cm.__aenter__()
            return self

        async def __aexit__(self, *exc):
            return await self._cm.__aexit__(*exc)

        async def get(self, cls, key, *a, **kw):
            obj = await self._s.get(cls, key, *a, **kw)
            if cls is Task and key == tid and len(arrived) < 2:
                arrived.append(key)
                if len(arrived) == 2:
                    both_in.set()
                await both_in.wait()
            return obj

        def __getattr__(self, name):
            return getattr(self._s, name)

    monkeypatch.setattr(worker_mod, "SessionLocal", Session)


def test_cancel_and_the_late_cancel_end_end_a_paused_row_once(client, monkeypatch):
    """Fix round 1: cancel() and _end_if_cancelled_paused both read the row `paused`: it ends once (one
    `completed` event, its paused cost counted once), whichever goes first."""
    w = worker()
    for first_cancel in (True, False):
        tid = mk_task(status="paused", recovery={**_paused_record(), "spent_before": 0.3})
        seen = _completed_publishes(monkeypatch, tid)

        async def both():
            _both_read_first(monkeypatch, tid)
            w._cancelled.add(tid)
            a, b = w.cancel(tid), w._end_if_cancelled_paused(tid)
            await asyncio.gather(*((a, b) if first_cancel else (b, a)))

        portal().call(both)
        t = get_task(tid)
        assert len(seen) == 1, (first_cancel, seen)
        assert t.status == "cancelled" and t.completed_at is not None
        assert abs(t.total_cost_usd - 0.3) < 1e-9 and tid not in w._cancelled
        monkeypatch.undo()


def test_exit_zero_without_a_result_at_pause_is_paused_not_completed(client, tmp_path):
    """I4: a claude that handles SIGTERM and exits 0 without a `result` event did not finish its step."""
    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang-trap]", created_by=owner.user_id, workspace_dir=str(tmp_path))
    try:
        submit(tid)
        assert wait_for(lambda: get_task(tid).status == "running" and get_task(tid).session_id)
        portal().call(worker().pause, tid)
        assert wait_for(lambda: get_task(tid).status in ("paused", "completed", "failed")), get_task(tid).status
        t = get_task(tid)
        assert t.status == "paused" and t.exit_code is None and not events(tid, "completed")
    finally:
        _end(tid)


def test_pause_keeps_the_segment_cost_across_pauses(client, tmp_path):
    """I3: the paused record carries what the stopped segments cost (adding up over several pauses)."""
    owner = _owner(client)
    rid = mk_run()
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workflow_run_id=rid,
                  workspace_dir=str(tmp_path),
                  recovery={**_paused_record(), "pending": False, "spent_before": 0.25})
    w = worker()
    try:
        submit(tid)
        assert wait_for(lambda: get_task(tid).status == "running" and tid in w._usage)
        w._usage[tid].on_assistant(_usage_line())
        seg = w._usage[tid].est_cost_usd
        assert seg and seg > 0
        portal().call(w.pause, tid)
        assert wait_for(lambda: get_task(tid).status == "paused"), get_task(tid).status
        assert abs(get_task(tid).recovery["spent_before"] - (0.25 + seg)) < 1e-9
        assert get_task(tid).total_cost_usd is None
    finally:
        _end(tid)


def test_resume_lowers_the_budget_and_counts_the_paused_cost_at_finish(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workspace_dir=str(tmp_path), max_budget_usd=1.0,
                  recovery={**_paused_record(key), "spent_before": 0.4})
    assert portal().call(worker().resume_paused, tid) is True
    finished = wait_task(owner, tid, timeout=60)
    assert finished["status"] == "completed", finished.get("error")
    args = read_probe_args(key)
    assert args[args.index("--max-budget-usd") + 1] == "0.6"
    t = get_task(tid)
    assert abs(t.total_cost_usd - 0.41) < 1e-9  # the run's 0.01 + the paused segment's 0.4
    assert not t.recovery.get("spent_before")  # counted once


def usage_row(tid):
    from app.models import TaskUsage

    async def go():
        async with SessionLocal() as s:
            return await s.get(TaskUsage, tid)

    return run(go())


def test_resumed_steps_usage_row_counts_its_paused_cost(client, tmp_path):
    """Backlog C: at the finish the usage row's cost is the step's total (the run's 0.01 + the paused 0.4)."""
    owner = _owner(client)
    key = env_probe_key()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workspace_dir=str(tmp_path), max_budget_usd=1.0,
                  recovery={**_paused_record(key), "spent_before": 0.4})
    assert portal().call(worker().resume_paused, tid) is True
    assert wait_task(owner, tid, timeout=60)["status"] == "completed"
    t, row = get_task(tid), usage_row(tid)
    assert row is not None and abs(row.est_cost_usd - 0.41) < 1e-9
    assert abs(row.est_cost_usd - t.total_cost_usd) < 1e-9


def test_usage_row_of_a_step_ending_before_its_run_holds_the_paused_cost_once(client, tmp_path):
    """Backlog C: a resumed step that ends before claude starts (nothing left of its cap): its usage row still
    holds the stopped segment's estimate, which the paused cost already counts; it becomes the step total."""
    from app.models import TaskUsage

    owner = _owner(client)
    key = env_probe_key()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workspace_dir=str(tmp_path), max_budget_usd=1.0,
                  recovery={**_paused_record(key), "spent_before": 1.0})

    async def seg():
        async with SessionLocal() as s:
            s.add(TaskUsage(task_id=tid, root_id=tid, est_cost_usd=0.6, bands=[]))
            await s.commit()

    run(seg())
    assert portal().call(worker().resume_paused, tid) is True
    assert wait_task(owner, tid, timeout=60)["status"] == "failed"
    t, row = get_task(tid), usage_row(tid)
    assert abs(t.total_cost_usd - 1.0) < 1e-9 and abs(row.est_cost_usd - 1.0) < 1e-9


def test_resume_budget_never_goes_below_the_floor(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workspace_dir=str(tmp_path), max_budget_usd=1.0,
                  recovery={**_paused_record(key), "spent_before": 0.995})
    assert portal().call(worker().resume_paused, tid) is True
    assert wait_task(owner, tid, timeout=60)["status"] == "completed"
    args = read_probe_args(key)
    assert args[args.index("--max-budget-usd") + 1] == "0.01"


def test_resume_with_nothing_left_fails_over_budget_without_a_run(client, tmp_path):
    owner = _owner(client)
    key = env_probe_key()
    tid = mk_task(status="paused", prompt=f"work [prompt-probe:{key}] [env-probe:{key}]", created_by=owner.user_id,
                  workspace_dir=str(tmp_path), max_budget_usd=1.0,
                  recovery={**_paused_record(key), "spent_before": 1.0})
    assert portal().call(worker().resume_paused, tid) is True
    finished = wait_task(owner, tid, timeout=60)
    assert finished["status"] == "failed" and "spending limit" in (finished.get("error") or "")
    assert read_probe_args(key) is None  # claude never started
    t = get_task(tid)
    assert abs(t.total_cost_usd - 1.0) < 1e-9 and not t.recovery.get("spent_before")


def test_cancel_of_a_paused_step_counts_its_paused_cost(client):
    tid = mk_task(status="paused", recovery={**_paused_record(), "spent_before": 0.3})
    portal().call(worker().cancel, tid)
    t = get_task(tid)
    assert t.status == "cancelled" and abs(t.total_cost_usd - 0.3) < 1e-9 and not t.recovery.get("spent_before")


def _seed_usage_row(tid, est):
    from app.models import TaskUsage

    async def go():
        async with SessionLocal() as s:
            s.add(TaskUsage(task_id=tid, root_id=tid, est_cost_usd=est, bands=[]))
            await s.commit()

    run(go())


def test_cancel_of_a_paused_step_puts_its_paused_cost_on_the_usage_row(client):
    """Backlog E: the row holds the last segment's estimate (0.1, already inside spent_before 0.3); cancelled,
    the row is the step's total, counted once."""
    tid = mk_task(status="paused", recovery={**_paused_record(), "spent_before": 0.3})
    _seed_usage_row(tid, 0.1)
    portal().call(worker().cancel, tid)
    t, row = get_task(tid), usage_row(tid)
    assert t.status == "cancelled" and abs(t.total_cost_usd - 0.3) < 1e-9
    assert abs(row.est_cost_usd - 0.3) < 1e-9


def test_cancel_of_a_resumed_step_still_queued_puts_its_paused_cost_on_the_usage_row(client):
    """Backlog E: resumed (queued again, spent_before kept), then cancelled before it runs."""
    tid = mk_task(status="queued", prompt="stay [hang]",
                  recovery={**_paused_record(), "paused": False, "spent_before": 0.3})
    _seed_usage_row(tid, 0.1)
    w = worker()

    async def go():
        w._cancelled.add(tid)
        async with SessionLocal() as s:
            await w._end_cancelled_queued(s, await s.get(Task, tid))

    portal().call(go)
    t, row = get_task(tid), usage_row(tid)
    assert t.status == "cancelled" and abs(t.total_cost_usd - 0.3) < 1e-9
    assert abs(row.est_cost_usd - 0.3) < 1e-9 and not t.recovery.get("spent_before")


def test_cancel_during_the_pause_wind_down_puts_every_segment_on_the_usage_row(client, tmp_path, monkeypatch):
    """Backlog E: the cancelled branch of _stop_for_pause: the row is the earlier segments (0.25) plus the one
    just stopped, the same as the step's total."""
    from app.resume import handoff

    owner = _owner(client)
    tid = mk_task(status="queued", prompt="stay [hang]", created_by=owner.user_id, workspace_dir=str(tmp_path),
                  recovery={**_paused_record(), "pending": False, "spent_before": 0.25})
    w = worker()
    real = handoff.snapshot

    async def snapshot(task_id, reason, **kw):
        if task_id == tid and reason == "paused":
            await w.cancel(tid)
        return await real(task_id, reason, **kw)

    monkeypatch.setattr(handoff, "snapshot", snapshot)
    submit(tid)
    assert wait_for(lambda: get_task(tid).status == "running" and tid in w._usage)
    w._usage[tid].on_assistant(_usage_line())
    seg = w._usage[tid].est_cost_usd
    assert seg and seg > 0
    portal().call(w.pause, tid)
    assert wait_for(lambda: get_task(tid).status in ("cancelled", "paused")), get_task(tid).status
    time.sleep(0.3)
    t, row = get_task(tid), usage_row(tid)
    assert t.status == "cancelled" and abs(t.total_cost_usd - (0.25 + seg)) < 1e-9
    assert abs(row.est_cost_usd - (0.25 + seg)) < 1e-9


def test_setup_failure_before_spawn_drops_the_pausing_mark(client, monkeypatch):
    """M7: a run that ends in _finish before its process exists (here: no credential) leaves no stale
    `_pausing` entry behind."""
    tid = mk_task(status="queued", prompt="quick work")  # no owner: fails before the spawn
    w = worker()
    real = w._plan_wait

    async def plan_wait(task_id, emit):
        if task_id == tid:
            w._pausing.add(tid)  # Pause lands after pickup; the run then fails before its process exists
        return await real(task_id, emit)

    monkeypatch.setattr(w, "_plan_wait", plan_wait)
    submit(tid)
    assert wait_for(lambda: get_task(tid).status in ("failed", "completed", "cancelled")), get_task(tid).status
    time.sleep(0.2)
    assert get_task(tid).status == "failed" and tid not in w._pausing


def test_a_paused_step_cannot_be_deleted(client):
    """I2: a paused step is busy (its run still counts on it): Delete is refused, the step and its thread root
    alike."""
    owner = _owner(client)
    root = mk_task(status="completed", created_by=owner.user_id, session_id="s0")
    tid = mk_task(status="paused", created_by=owner.user_id, root_id=root, parent_task_id=root,
                  recovery=_paused_record())
    try:
        r = owner.delete(f"/tasks/{tid}")
        assert r.status_code == 409 and "paused" in r.json()["detail"]
        r = owner.delete(f"/tasks/{root}")
        assert r.status_code == 409
        assert get_task(tid) is not None and get_task(root) is not None
    finally:
        _end(tid)


def test_a_paused_thread_takes_no_follow_up(client):
    """I2: a follow-up on a paused step (or its thread) would spend outside the held run and continue the
    paused step's session twice: refused."""
    owner = _owner(client)
    tid = mk_task(status="paused", created_by=owner.user_id, session_id="s1", recovery=_paused_record())
    try:
        r = owner.post(f"/tasks/{tid}/followup", json={"prompt": "more"})
        assert r.status_code == 409 and r.json()["detail"] == "This step is paused. Resume its run first."
    finally:
        _end(tid)


def test_a_paused_thread_takes_no_continue(client):
    """I2: Continue on a finished step whose thread has a paused step: refused with the paused sentence."""
    owner = _owner(client)
    root = mk_task(status="completed", created_by=owner.user_id, session_id="s0")
    tid = mk_task(status="paused", created_by=owner.user_id, root_id=root, parent_task_id=root,
                  recovery=_paused_record())
    try:
        r = owner.post(f"/tasks/{root}/continue", json={"mode": "fresh"})
        assert r.status_code == 409 and r.json()["detail"] == "This step is paused. Resume its run first."
    finally:
        _end(tid)
