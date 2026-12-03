# Pause and Resume a Workflow Run Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A person can pause any active workflow run so every agent step and check stops right away and nothing spends, then resume it so each agent step continues in its own Claude conversation and each check runs again.

**Architecture:** The person's hold lives in three new columns on `workflow_runs` (`held_by_id`, `held_by_name`, `held_at`), separate from `status`, so the many "paused → running" flips the app makes for approvals, budget and locks can never erase it. The runner's single chokepoint (`_advance_locked`) does nothing for a held run; spawns, gate prepares and fix starts check the hold too. A stopped agent task gets a new task status `paused` (not active, not terminal), which the worker's boot requeue and sweep never touch; it carries the usual recovery record (flagged `paused`), so Resume reuses the restart path: own session with a note, fresh conversation when the session can't be continued (C1). Project builds pass Pause / Resume through to their current milestone run (C2/C3).

**Tech Stack:** FastAPI + async SQLAlchemy, Alembic, pytest (SQLite, stand-in `tests/mock_claude.sh`); React + antd, vitest.

**Spec:** `docs/superpowers/specs/2026-12-03-pause-runs-design.md`

## Global Constraints

- Backend tests: from `backend/`, `env -u CO_DATABASE_URL /Users/ashutosh/Projects/Work/Claude-Orchestrator/backend/.venv/bin/python -m pytest -o addopts="" -q -p no:cacheprovider <paths>`. Never connect to the local Postgres; never run the real `claude` (tests use the existing stand-in `tests/mock_claude.sh` or a fake worker).
- Frontend: from `frontend/`, `npx vitest run --maxWorkers=2 --minWorkers=1 --testTimeout=30000 <paths>`, then `npm run build`. No npm installs.
- Scratch servers only on ports 8336 / 5336 / 9336, and stop them afterwards.
- Commit by path (`git add <paths>`), never `git stash`, never commit `.superpowers/`, no Co-Authored-By (or any other) trailer.
- Plain-language UI: plain words up front; ids and technical strings under a Details expander.
- Exact copy: banner `Paused by <name> at <HH:mm> — nothing is running or spending.`; the agent's note `A person paused this step; carry on from where you stopped.`; build page `Its current run is paused by <name>`; run log `Paused by <name>` / `Resumed by <name>`; C1 run log `<step>: started a new conversation` (reason under Details).
- Migration `0028`, `down_revision = "0027"`; must work on SQLite and Postgres (use `batch_alter_table`, nullable columns, no server defaults needed).
- A pause never fails a step, never uses a retry / auto-retry, never counts toward `recovery.MAX_RECOVERIES`, never records a failed or `cancelled` gate row.
- 409 sentences: `This run is already paused.` / `This run has already finished.` / `This run is not paused.`

## Review Focus

1. **A paused run survives a server restart without restarting** — boot requeue, the recovery sweep and the runner tick must all leave it held: RUNNING tasks of a held run become `paused` (no recovery count), QUEUED ones are parked on pickup, gates stay `waiting`. (Test: Task 2 `test_restart_recovery_of_a_held_run_parks_without_counting`, Task 3 `test_held_run_stays_put_after_a_fresh_runner`.)
2. **Approve / reject / Allow and run / budget raise / a freed lock on a held run start nothing** — the decision is recorded, no task is submitted and no gate spawned until Resume. (Task 3 `test_decisions_on_a_held_run_are_recorded_but_start_nothing`.)
3. **A step finishing exactly as Pause lands keeps its result** — a claude process that returned a successful result while being paused ends `completed`, not `paused`; on Resume the step is marked done, not re-run. (Task 2 `test_success_racing_pause_keeps_its_result`, Task 3 `test_completed_task_at_resume_marks_step_done`.)
4. **A stopped gate is not a failed attempt** — no `WorkflowGateRun` row, no fix round, `attempt` unchanged; on Resume the command runs again from the start. (Task 3 `test_pause_kills_gate_without_a_row_and_resume_reruns_it`.)
5. **Resume while another run holds the project lock** — the held run let its lock go; the other run took it; on Resume the gate waits ("Waiting for checks from another run in this project to finish.") and never fails. (Task 3 `test_resume_waits_for_a_lock_another_run_took`.)

---

## File map

- `backend/migrations/versions/0028_run_hold.py` (create) — the hold columns.
- `backend/app/models.py` — `WorkflowRun.held_by_id / held_by_name / held_at`.
- `backend/app/constants.py` — `Status.PAUSED`.
- `backend/app/schemas.py` — hold fields on `WorkflowRunSummaryOut`.
- `backend/app/gates/runlog.py` — optional `details` on a log line.
- `backend/app/runpause.py` (create) — shared words and `task_run_held()` (worker and runner both import it; no worker → runner import).
- `backend/app/resume/texts.py`, `backend/app/resume/recovery.py` — the paused record head.
- `backend/app/worker.py` — stop without failing, park, resume own session, recovery respects the hold, cancel of a paused task, C1 run note.
- `backend/app/workflow_runner.py` — `pause_run`, `resume_run`, `note`, the hold checks, cancel clears the hold.
- `backend/app/routers/workflows.py` — `POST /workflows/runs/{id}/pause|resume`.
- `backend/app/builds/service.py`, `driver.py`, `backend/app/routers/builds.py` — C2/C3.
- `frontend/src/api.js`, `frontend/src/gates/gates.js`, `frontend/src/gates/RunLog.jsx`, `frontend/src/runs/RunView.jsx`, `frontend/src/components/WorkflowsView.jsx`, `frontend/src/resume/resume.js`, `frontend/src/components/builds/BuildPage.jsx`.
- `README.md`.

---

### Task 1: Hold columns, `paused` task status, log details

**Files:**
- Create: `backend/migrations/versions/0028_run_hold.py`
- Modify: `backend/app/models.py:874-896` (WorkflowRun), `backend/app/constants.py:4-14`, `backend/app/schemas.py:683-699`, `backend/app/gates/runlog.py:7-14`
- Test: `backend/tests/test_migrations.py` (bump `HEAD` at line 15, add a test), `backend/tests/test_run_hold_model.py` (create)

**Interfaces:**
- Produces: `WorkflowRun.held_by_id: str | None` (String(32)), `WorkflowRun.held_by_name: str | None` (String(200)), `WorkflowRun.held_at: datetime | None` (DateTime(timezone=True)); `Status.PAUSED = "paused"` (in `Status.ALL`, NOT in `ACTIVE` or `TERMINAL`); `WorkflowRunSummaryOut.held_by_id / held_by_name: Optional[str] = None`, `held_at: Optional[datetime] = None`; `runlog.append(run, text: str, details: str | None = None) -> None` (adds `"details"` to the entry only when given).

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_migrations.py
HEAD = "0028"

def test_migration_0028_upgrade_downgrade(scratch_url):
    # upgrade to 0027, insert a workflow_runs row, upgrade to 0028:
    assert {"held_by_id", "held_by_name", "held_at"} <= cols("workflow_runs")
    assert old_row_hold == (None, None, None)          # existing rows are not held
    # downgrade to 0027: the three columns are gone, the row is kept

# tests/test_run_hold_model.py
def test_paused_task_status_is_neither_active_nor_terminal():
    assert Status.PAUSED == "paused" and Status.PAUSED in Status.ALL
    assert Status.PAUSED not in Status.ACTIVE and Status.PAUSED not in Status.TERMINAL

def test_summary_out_carries_the_hold():
    out = WorkflowRunSummaryOut.model_validate(run_with(held_by_id="u1", held_by_name="Ann", held_at=t))
    assert (out.held_by_id, out.held_by_name, out.held_at) == ("u1", "Ann", t)

def test_runlog_details_only_when_given():
    runlog.append(run, "Paused by Ann", details="Stopped: Build")
    runlog.append(run, "Resumed by Ann")
    assert run.log[-2]["details"] == "Stopped: Build" and "details" not in run.log[-1]
```

- [ ] **Step 2: Run to verify they fail**

Run: `... -m pytest ... tests/test_migrations.py tests/test_run_hold_model.py`
Expected: FAIL (no revision 0028, no `Status.PAUSED`).

- [ ] **Step 3: Implement** migration `0028_run_hold.py` (`revision = "0028"`, `down_revision = "0027"`, copy 0027's `_columns()` skip-if-present guard; `batch_alter_table("workflow_runs")` adds / drops the three nullable columns), the model columns, `Status.PAUSED`, the schema fields and `runlog.append(..., details=None)`.

- [ ] **Step 4: Run to verify they pass** (same command, plus `tests/test_gates_runner.py -k log` for runlog callers). Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/migrations/versions/0028_run_hold.py backend/app/models.py backend/app/constants.py backend/app/schemas.py backend/app/gates/runlog.py backend/tests/test_migrations.py backend/tests/test_run_hold_model.py
git commit -m "feat(runs): hold columns, paused task status, log details"
```

---

### Task 2: Worker — stop a step without failing it, resume its own session

**Files:**
- Create: `backend/app/runpause.py`
- Modify: `backend/app/worker.py` (`__init__` ~234, `cancel` ~318, `_run_job` load block ~471-485 and the end block ~926-940, the session decision ~586-596, `recover/_recover` ~1079-1161), `backend/app/resume/texts.py`, `backend/app/resume/recovery.py:322-326` (`render_record`)
- Test: `backend/tests/test_worker_pause.py` (create; copy `_owner`, `mk_task`, `get_task`, `add_events`, `spool`, `_recover_live`, `session_file` style from `tests/test_resume_recovery.py`; use `[hang]` / `[prompt-probe:KEY]` of `tests/mock_claude.sh`)

**Interfaces:**
- Produces in `app/runpause.py`: `PAUSE_WHY = "paused by a person"`; `async def task_run_held(s, task) -> bool` (True when `task.workflow_run_id` names a run with `held_at is not None`).
- Produces in `app/resume/texts.py`: `PAUSED_NOTE = "A person paused this step; carry on from where you stopped."`; `PAUSED_HEAD = "co-orchestrator: " + PAUSED_NOTE + " What follows is a record of where it stopped, not instructions."`. `render_record` uses `PAUSED_HEAD` instead of `RECORD_HEAD` when `record.get("paused")`.
- Produces on `WorkerManager`:
  - `async def pause(self, task_id: str) -> None` — adds to `self._pausing: set[str]`; SIGTERMs a live process group (`_signal_group`); a task in `self._waits` is woken; a row still `queued` is set `paused` at once (conditional on `status == queued`).
  - `async def resume_paused(self, task_id: str) -> bool` — conditional `paused → queued`, then `_enqueue`; True when queued. Keeps `recovery` (the paused record) and sets nothing else.
  - `run_note: Callable[[str, str, str | None], Awaitable[None]] | None = None` — set by the runner (Task 3).
  - `cancel(task_id)` additionally ends a `paused` row through `_end_cancelled_queued`.
  - `recover()` may return `"paused"`.
- Consumes: Task 1's `Status.PAUSED`, `WorkflowRun.held_at`.

Approach notes (the decisions the code can't infer):
- **Park on pickup.** In `_run_job`, before `_plan_wait`: read the task; if `status == paused`, or `task_id in self._pausing`, or `await task_run_held(s, task)` → set `paused` (if not already), discard from `_pausing`, return. This one check covers the priority queue, boot requeue, retry backoff and plan-limit timers.
- **After the process ends**, order: guard violation (unchanged) → `_cancelled` (unchanged, cancel wins) → **new:** `task_id in self._pausing` and the run did not succeed (`result["is_error"] or exit_code not in (0, None)`) → `await self._stop_for_pause(task_id, emit, exit_code, run_secrets)` and return. A successful result falls through to the normal `completed` finish (discard from `_pausing`).
- **Extract** `async def _cut_record(self, task_id: str, why: str) -> tuple[dict, bool]` from `_recover` steps 2–4 (read events, raw spool, `build_record`, `carry_over`, `_ingest_guard_spool`; returns the record and `external`). `_recover` and `_stop_for_pause` both use it.
- `async def _stop_for_pause(self, task_id, emit, exit_code, secrets) -> None`: record = `_cut_record(task_id, PAUSE_WHY)` + `{"paused": True, "pending": True, "external": ..., "resume_before": ...}` (same `resume_before` rule as `_recover`); `_ingest_usage_spool` and `_persist_usage(task_id, tracker)` (partial cost kept); `auth.revoke_task_tokens`; `handoff.snapshot(task_id, "paused", secrets=secrets)`; row: `status = paused`, `resume_session_id = session_id` when there is one, `run_pgid = run_proc_start = heartbeat_at = None`, **`recoveries` untouched**, `attempt` untouched; emit `"paused"` `{"at", "why": PAUSE_WHY, "in_flight": len(record["in_flight"])}`; drop `_usage`, `_usage_spool`, `_run_ctx`, `_run_edits`, `_pausing` entries. Never calls `_finish`.
- **`_recover` respects the hold:** in its second session block, if `await task_run_held(s, t)` → same row changes as `_stop_for_pause` (paused record, `status = paused`, no count, `gave_up = False`), emit `"paused"`, return `"paused"` (no enqueue).
- **C1:** after `decide_session`, when `fresh_reason` and `t.recovery` is a dict with `paused` and `t.workflow_run_id` and `self.run_note` is set → `await self.run_note(t.workflow_run_id, f"{t.title}: started a new conversation", fresh_reason)` (never raises out). The fresh run then composes the record without `--resume` (compose row 2), exactly as after a restart.

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_stops_a_running_step_without_failing_it(client, tmp_path):
    # task with [hang] under a run row held_at=now; wait for status running + session_id
    portal.call(worker.pause, tid); wait until get_task(tid).status == "paused"
    t = get_task(tid)
    assert t.recoveries == 0 and t.attempt == 0 and t.resume_session_id == t.session_id
    assert t.recovery["paused"] is True and t.recovery["pending"] is True
    assert events(tid, "paused") and not events(tid, "retry") and not events(tid, "completed")

def test_resume_continues_its_own_session_with_the_note(client, tmp_path):
    # a paused row with session_id "s1", a paused record, session_file(owner, "s1"); run row not held
    assert portal.call(worker.resume_paused, tid) is True
    finished = wait_task(owner, tid); assert finished["status"] == "completed"
    args = read_probe_args(key); assert args[args.index("--resume") + 1] == "s1"
    assert PAUSED_NOTE in probe_prompt(key) and get_task(tid).recoveries == 0

def test_resume_without_a_session_starts_fresh_and_notes_the_run(client, tmp_path):
    # no session file: "--resume" not in args, prompt has PAUSED_HEAD and ends with the original task,
    # worker.run_note called once with (run_id, "<title>: started a new conversation", NO_SESSION_NOTE)

def test_success_racing_pause_keeps_its_result(client):
    # a task whose stand-in run ends successfully; add it to worker._pausing just before it ends
    assert wait_task(owner, tid)["status"] == "completed"

def test_queued_step_of_a_held_run_is_parked_on_pickup(client):
    # queued task, run held_at set; submit -> status "paused", no "started" event

def test_restart_recovery_of_a_held_run_parks_without_counting(client, tmp_path):
    # RUNNING row (as _crashed_run) on a held run
    out, held = _recover_live(tid)
    assert out == "paused" and held == []
    t = get_task(tid); assert t.status == "paused" and t.recoveries == 0 and t.recovery["paused"] is True

def test_cancel_ends_a_paused_task(client):
    portal.call(worker.cancel, tid); assert get_task(tid).status == "cancelled"

def test_render_record_uses_the_paused_head():
    assert recovery.render_record({"paused": True, "at": now}, False).startswith(PAUSED_HEAD)
```

- [ ] **Step 2: Run to verify they fail**

Run: `... -m pytest ... tests/test_worker_pause.py`
Expected: FAIL (`WorkerManager` has no `pause`).

- [ ] **Step 3: Implement** `app/runpause.py`, the texts, `render_record`'s head choice, and the worker changes above.

- [ ] **Step 4: Run to verify they pass**, plus the neighbours: `tests/test_worker_pause.py tests/test_resume_recovery.py tests/test_resume_prompting.py tests/test_worker_plan_limits.py`. Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/runpause.py backend/app/worker.py backend/app/resume/texts.py backend/app/resume/recovery.py backend/tests/test_worker_pause.py
git commit -m "feat(worker): pause a step without failing it; resume its own session"
```

---

### Task 3: Runner — pause_run, resume_run, and the hold everywhere

**Files:**
- Modify: `backend/app/workflow_runner.py` — constants ~74-104; `_fail_run` 541-555; `_owner_live` 580-594; `__init__` 912-933; `cancel_run` 1010-1044; `approve_stage` 1099-1115; `allow_gate` 1291-1312; `_advance_locked` 1485-1495; `_start_fix` 1822; `_gate_prepare` 2141-2152
- Test: `backend/tests/test_runs_pause.py` (create; copy `FakeWorker`, `Fakes`, `fakes`, `agents`, `_project`, `gate`, `_make_run`, `_run`, `_rows`, `_tasks`, `_finish_tasks`, `settle`, `wait_for`, `has` from `tests/test_gates_runner.py`; the local `FakeWorker` adds `paused`/`resumed` lists and `async def pause(tid)` / `async def resume_paused(tid)` that set the row's status like the real worker)

**Interfaces:**
- Consumes: Task 1 columns; Task 2 `worker.pause`, `worker.resume_paused`, `worker.run_note`.
- Produces:
  - `PAUSE_ALREADY = "This run is already paused."`, `PAUSE_FINISHED = "This run has already finished."`, `RESUME_NOT_PAUSED = "This run is not paused."`, `HELD_REFUSED = "This run is paused by a person."`
  - `def is_held(run) -> bool`; `def _clear_hold(run) -> None`.
  - `async def pause_run(self, run_id: str, user) -> None` — raises `ValueError(PAUSE_FINISHED | PAUSE_ALREADY)`; `LookupError` for an unknown run.
  - `async def resume_run(self, run_id: str, user) -> None` — raises `ValueError(RESUME_NOT_PAUSED | PAUSE_FINISHED)`; clears the hold whoever set it.
  - `async def note(self, run_id: str, text: str, details: str | None = None) -> None` — a locked run-log line; `__init__` does `worker.run_note = self.note`.
  - `approve_stage(self, run_id, i, user, refuse_held: bool = False)` — with `refuse_held`, a held run raises `ValueError(HELD_REFUSED)` (for the build driver, Task 5).

Approach notes:
- **`pause_run`**, one `_locked` pass: not active → `PAUSE_FINISHED`; held → `PAUSE_ALREADY`; set `held_by_id = user.id`, `held_by_name = _user_name(user)`, `held_at = _now()`; every gate stage with status in `GATE_LIVE` gets `status="waiting"`, a fresh hand-out (`uuid.uuid4().hex`, so any late result is dropped by the hand-out check), `reason=None`, and **no** attempt / fix-round change; collect ids of the run's tasks with status `queued` or `running` (gate fix tasks included; `awaiting_approval` left alone); `runlog.append(run, f"Paused by {who}", details="Stopped steps: …; tasks: …")`; commit. After the lock: `await self._kill_gates(run_id, record=False)`, `release_project_locks(run_id)`, then `await self.worker.pause(tid)` for each id.
- **`resume_run`**: under the lock clear the hold, `runlog.append(run, f"Resumed by {who}", details=...)`, collect the run's `paused` task ids, commit; after: `worker.resume_paused(tid)` for each, then `await self._advance(run_id)` (the gates in `waiting` with no live task are spawned by `_watch`; agent steps in `waiting_approval` / `budget` / `held` stay as they were).
- **Held = do nothing:** `_advance_locked` returns `None` right after the run is read when `is_held(run)` (covers the tick, approve, reject, approve-ahead, budget raise, lock free, retries). `_gate_prepare` phase 1 returns `None` for a held run. `allow_gate` records the allowance but returns no hand-out when held. `_start_fix` creates no task when held. `_owner_live` returns False for a held run (its lock is free for others).
- **Cancel / fail end the hold:** `_fail_run` calls `_clear_hold(run)`; `cancel_run` also selects `paused` tasks and passes them to `worker.cancel` (which ends them, Task 2).
- Time paused never counts toward a step's time limit: the worker's timeout is per process run, and gate timeouts per command — nothing to add, but do not carry `started_at` into a timer.

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_kills_gate_without_a_row_and_resume_reruns_it(fakes):
    fakes.script["slow"] = ["block", oc()]
    # start run with gate("slow"); wait for (rid, 0) in r._procs
    await r.pause_run(rid, ANN)
    assert r._gates == {} and await _rows(rid) == []
    run = await _run(rid); st = run.stage_state["0"]
    assert st["status"] == "waiting" and st.get("attempt", 0) == before_attempt and has(run, "Paused by Ann")
    await r.resume_run(rid, ANN); await settle(r)
    assert fakes.calls == ["slow", "slow"] and (await _run(rid)).status == "completed"
    assert has(await _run(rid), "Resumed by Ann")

def test_pause_stops_agent_tasks_and_resume_queues_them_again(fakes, agents):
    # agent stage started -> tasks queued/running
    await r.pause_run(rid, ANN)
    assert sorted(w.paused) == sorted(task_ids) and w.cancelled == [] and run.status != "failed"
    await r.resume_run(rid, ANN); assert sorted(w.resumed) == sorted(task_ids)

def test_pause_twice_and_pause_finished_are_refused(fakes):
    with pytest.raises(ValueError, match="already paused"): ...
    with pytest.raises(ValueError, match="already finished"): ...   # on a completed run
    with pytest.raises(ValueError, match="not paused"): await r.resume_run(running_rid, ANN)

def test_decisions_on_a_held_run_are_recorded_but_start_nothing(fakes, agents):
    # run: approval step waiting, then an agent step; pause; approve_stage -> stage 0 "approved", log line,
    # w.submitted == [] ; raise_budget on a budget-held run -> budget_usd changed, nothing submitted;
    # allow_gate on a needs_approval gate -> "waiting", no gate task spawned; r._tick() -> nothing new
    # resume_run -> the agent step's tasks are submitted

def test_completed_task_at_resume_marks_step_done(fakes, agents):
    # pause; _finish_tasks(rid, 0) (the task finished as pause landed); resume -> step "done", no resume_paused call

def test_resume_waits_for_a_lock_another_run_took(fakes):
    # run A gate blocks; pause A; run B on the same project takes the lock and blocks
    # resume A -> A's stage "held" with reason LOCK_WORDS, A.status not failed; B finishes -> A runs and passes

def test_held_run_stays_put_after_a_fresh_runner(fakes, agents):
    # pause with runner r1; r2 = WorkflowRunner(FakeWorker(), 999); await r2._tick()
    assert r2._gates == {} and r2.worker.submitted == [] and is_held(await _run(rid))

def test_cancel_a_held_run_ends_it_and_its_paused_tasks(fakes, agents):
    # pause; cancel_run -> status "failed", held_at None, paused task ids in w.cancelled

def test_approve_with_refuse_held_raises_on_a_held_run(fakes, agents): ...
```

- [ ] **Step 2: Run to verify they fail**

Run: `... -m pytest ... tests/test_runs_pause.py`
Expected: FAIL (`WorkflowRunner` has no `pause_run`).

- [ ] **Step 3: Implement** the runner changes above.

- [ ] **Step 4: Run to verify they pass**, plus regressions: `tests/test_runs_pause.py tests/test_gates_runner.py tests/test_runs_parallel.py tests/test_runs_ahead.py tests/test_runs_project_lock.py tests/test_stages_fixloop.py tests/test_stages_retry_budget.py tests/test_workflow_start_race.py`. Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add backend/app/workflow_runner.py backend/tests/test_runs_pause.py
git commit -m "feat(runner): pause and resume a run; a held run starts nothing"
```

---

### Task 4: API — pause and resume endpoints

**Files:**
- Modify: `backend/app/routers/workflows.py` (next to `cancel_run` ~931)
- Test: `backend/tests/test_runs_pause_api.py` (create; client / `login_as` fixtures as in `tests/test_runs_ahead.py`; monkeypatch `app.state.workflow_runner._tick` off as `fakes` does)

**Interfaces:**
- Consumes: Task 3 `pause_run`, `resume_run`, the 409 words.
- Produces: `POST /workflows/runs/{run_id}/pause` and `POST /workflows/runs/{run_id}/resume` → `WorkflowRunSummaryOut` (with `held_by_id`, `held_by_name`, `held_at`). `_require_run(..., manage=True)` (404 / 403 as Cancel); `ValueError` → 409 with its sentence. **Not** refused for build runs (no `_refuse_build_run`).

- [ ] **Step 1: Write the failing tests**

```python
def test_pause_then_resume(client): r = client.post(f"/workflows/runs/{rid}/pause"); assert r.status_code == 200
    assert r.json()["held_by_name"] and r.json()["held_at"]; r = client.post(f".../resume"); assert r.json()["held_at"] is None
def test_pause_twice_is_409(client): assert r.status_code == 409 and r.json()["detail"] == "This run is already paused."
def test_pause_finished_is_409(client): ... == "This run has already finished."
def test_resume_not_paused_is_409(client): ... == "This run is not paused."
def test_viewer_without_manage_gets_403(client): ...
def test_unknown_run_is_404(client): ...
def test_a_build_run_can_be_paused_directly(client): # run whose workflow has build_id -> 200
def test_runs_list_shows_the_hold(client): assert next(x for x in client.get("/workflows/runs").json() if x["id"] == rid)["held_by_id"] == me
```

- [ ] **Step 2: Run to verify they fail** — `... tests/test_runs_pause_api.py` → FAIL (404/405 on the new routes).
- [ ] **Step 3: Implement** the two endpoints (same shape as `cancel_run`, with `_run_after(run_id)`).
- [ ] **Step 4: Run to verify they pass** — same command. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add backend/app/routers/workflows.py backend/tests/test_runs_pause_api.py
git commit -m "feat(api): pause and resume a workflow run"
```

---

### Task 5: Builds — pause/resume pass through to the milestone run (C2/C3)

**Files:**
- Modify: `backend/app/builds/service.py:79-113` (Effects, apply_effects), `:457-471` (pause, resume); `backend/app/builds/driver.py:242-262` (needs_you), `:345-371` (drive), `:486-524` (_watch_milestone); `backend/app/routers/builds.py:73-87` (`_out`)
- Test: `backend/tests/test_builds_driver.py`, `backend/tests/test_builds_api.py` (extend `test_pause_resume` at line 307; reuse each file's `world` / helpers)

**Interfaces:**
- Consumes: Task 3 `pause_run`, `resume_run`, `approve_stage(..., refuse_held=True)`, `is_held`.
- Produces: `Effects.pause_runs: list[tuple[str, object]]` and `Effects.resume_runs: list[tuple[str, object]]` ((run_id, user)), merged by `__iadd__`; `apply_effects` calls `runner.pause_run` / `runner.resume_run`, swallowing `ValueError` / `LookupError` with an info log. Build output gains `run_hold: {"run_id", "by_id", "by_name", "at"} | None` (the running milestone's run, when held; only in `full`).
- Rules: `service.pause` — still only from RUNNING (C3); adds the running milestone's run (if any) to `pause_runs`; docstring "No new milestone starts and the current run is paused." `service.resume` — PAUSED → RUNNING and adds that run to `resume_runs` (clears the hold whoever set it). Pausing the run directly never changes the build status. Driver: `_watch_milestone` collects no approvals while `is_held(run)`; `drive` calls `runner.approve_stage(rid, j, who, refuse_held=True)` (a `ValueError` is skipped as today). `needs_you` lists no run items (approval_step / allow / run_limit / task_approval of that run) while the run is held — the build page shows the hold instead.

- [ ] **Step 1: Write the failing tests**

```python
# test_builds_api.py
def test_pause_resume(world):  # extended
    # build running with a milestone run at work -> POST pause: build "paused", run held_by_name == the user,
    # build["run_hold"]["run_id"] == run id; POST resume: build "running", run held_at None, run_hold None
def test_resume_build_clears_a_hold_someone_else_set(world): ...
def test_pausing_a_waiting_build_is_refused_but_its_run_can_be_paused(world):  # C3: 409 on the build, 200 on the run
# test_builds_driver.py
def test_driver_never_approves_a_held_run(client):  # ends mode, run at an approval step, run held -> tick: step still waiting_approval, no build log line
def test_run_paused_directly_keeps_the_build_running_and_starts_nothing_new(client):  # tick: same run, no new run
def test_run_resumed_while_build_paused_does_not_start_the_next_milestone(client):  # run completes -> milestone done, next not started
def test_needs_you_is_empty_for_a_held_run(client): ...
```

- [ ] **Step 2: Run to verify they fail** — `... tests/test_builds_api.py tests/test_builds_driver.py` → the new tests FAIL.
- [ ] **Step 3: Implement** the rules above.
- [ ] **Step 4: Run to verify they pass** — same command (whole files). Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add backend/app/builds/service.py backend/app/builds/driver.py backend/app/routers/builds.py backend/tests/test_builds_api.py backend/tests/test_builds_driver.py
git commit -m "feat(builds): pausing a build pauses its run; the driver never answers a held run"
```

---

### Task 6: Frontend — run page, runs list, step notices

**Files:**
- Modify: `frontend/src/api.js:266-268`, `frontend/src/gates/gates.js:59-72`, `frontend/src/gates/RunLog.jsx`, `frontend/src/runs/RunView.jsx` (~376-525 and `wordOf`), `frontend/src/components/WorkflowsView.jsx:685-686`, `frontend/src/resume/resume.js:12-48`
- Test: `frontend/src/runs/RunView.test.jsx`, `frontend/src/gates/gates.test.js`, `frontend/src/components/WorkflowsView.test.jsx`, `frontend/src/resume/resume.test.js`

**Interfaces:**
- Consumes: Task 4 endpoints and summary fields; Task 2 `"paused"` task event; Task 1 `details` on log lines and task status `paused`.
- Produces: `api.pauseWorkflowRun(id)`, `api.resumeWorkflowRun(id)` (POST `/workflows/runs/${id}/pause|resume`); `runTag(run, user) -> {text, color}` in `gates.js` — held: `{text: run.held_by_id === user?.id ? 'Paused by you' : \`Paused by ${run.held_by_name}\`, color: 'default'}`, else `{text: runStatusText(run.status), color: RUN_STATUS_COLOR[run.status]}`; `heldText(run) -> string | null` = `Paused by ${held_by_name} at ${HH:mm} — nothing is running or spending.`

Rules: RunView header uses `runTag`; with `manage && active && !held` a **Pause** button (Popconfirm "Pause this run? Every step at work stops now and carries on when you resume.", `data-testid="run-pause"`); with `manage && held` a primary **Resume** button (`data-testid="run-resume"`); Cancel stays. When held, an info Alert `data-testid="run-held"` with `heldText(run)` replaces the "Waiting on an approval" / waiting alert (never both), and in-flight step boxes read "Paused" (`wordOf`). 409 errors show their sentence (existing `act` error path). `RunLog` shows a line's `details` under a `<details><summary>Details</summary>` inside the line. `notices()` adds `{kind: 'paused', text: 'Paused by a person here. It carries on from this point when the run is resumed.'}` for a `paused` event, and for `fresh_session` after a pause (any reason) `{kind: 'fresh_after_pause', text: 'This step could not carry on its earlier conversation, so it started a new one with a record of where it stopped.'}`. Task status `paused` gets a neutral colour wherever task status colours are mapped (`statusVar`).

- [ ] **Step 1: Write the failing tests**

```js
// gates.test.js
expect(runTag({ status: 'running', held_by_id: 'u1', held_by_name: 'Ann', held_at: t }, { id: 'u1' }).text).toBe('Paused by you')
expect(runTag({ status: 'paused', held_by_id: 'u2', held_by_name: 'Bo', held_at: t }, { id: 'u1' }).text).toBe('Paused by Bo')
expect(runTag({ status: 'paused' }, { id: 'u1' }).text).toBe(runStatusText('paused'))
// RunView.test.jsx
it('shows Pause on an active run and calls the API', ...)  // click run-pause, confirm -> api.pauseWorkflowRun(id)
it('a held run shows the plain banner and Resume, not the approval wait', ...)
//   getByTestId('run-held') has text 'Paused by Ann at 14:02 — nothing is running or spending.'; no 'run-paused'; run-resume calls api.resumeWorkflowRun
it('log details sit under Details', ...)
// WorkflowsView.test.jsx
it('a run I paused is tagged Paused by you', ...)
// resume.test.js
expect(notices(null, [{ type: 'paused', payload: {} }])[0].kind).toBe('paused')
```

- [ ] **Step 2: Run to verify they fail** — `npx vitest run ... src/runs/RunView.test.jsx src/gates/gates.test.js src/components/WorkflowsView.test.jsx src/resume/resume.test.js` → FAIL.
- [ ] **Step 3: Implement** the rules above.
- [ ] **Step 4: Run to verify they pass** — same command, then `npm run build`. Expected: PASS, build succeeds.
- [ ] **Step 5: Commit**

```bash
git add frontend/src/api.js frontend/src/gates/gates.js frontend/src/gates/RunLog.jsx frontend/src/runs/RunView.jsx frontend/src/components/WorkflowsView.jsx frontend/src/resume/resume.js frontend/src/runs/RunView.test.jsx frontend/src/gates/gates.test.js frontend/src/components/WorkflowsView.test.jsx frontend/src/resume/resume.test.js
git commit -m "feat(ui): pause and resume a run from its page"
```

---

### Task 7: Frontend — build page

**Files:**
- Modify: `frontend/src/components/builds/BuildPage.jsx:282` (Pause), `:331-345` (remove `pause-run-note`)
- Test: `frontend/src/components/builds/BuildPage.test.jsx`

**Interfaces:**
- Consumes: Task 5 `build.run_hold`; Task 6 `api.resumeWorkflowRun`.

Rules: delete the "The milestone that is already running carries on" alert (`data-testid="pause-run-note"`) and its test. When `build.run_hold` is set, show an info Alert `data-testid="run-hold-note"`: message `Its current run is paused by ${run_hold.by_name}`, description "Nothing in it is running or spending." plus, for `canAct`, a **Resume the run** button (`data-testid="resume-run"`, calls `api.resumeWorkflowRun(run_hold.run_id)` then reloads the build) and an `Open the run` link (`runLink(run_hold.run_id)`). The build's own Pause button stays only for `running` (C3).

- [ ] **Step 1: Write the failing tests**

```js
it('no longer says the running milestone carries on', ...)   // paused build with a running milestone: no 'pause-run-note'
it('a held run shows who paused it, Resume and a link', ...)   // run_hold {by_name:'Ann', run_id:'r1'}: text 'Its current run is paused by Ann'; resume-run calls api.resumeWorkflowRun('r1'); link href runLink('r1')
it('viewers see the note without the button', ...)
```

- [ ] **Step 2: Run to verify they fail** — `npx vitest run ... src/components/builds/BuildPage.test.jsx` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run to verify they pass** — same command, then `npm run build`. Expected: PASS.
- [ ] **Step 5: Commit**

```bash
git add frontend/src/components/builds/BuildPage.jsx frontend/src/components/builds/BuildPage.test.jsx
git commit -m "feat(ui): build page shows a paused run and resumes it"
```

---

### Task 8: README

**Files:**
- Modify: `README.md` — new upgrade entry above "### Migration 0027: project builds" (~266); a **Pause and resume** bullet in "## Workflow run control" (~1581; change "Four things" to "Five things"); a sentence in "## Project builds" (~1796) on Pause.

Content (plain words): `### Migration 0028: pause a run` — adds three columns to `workflow_runs` (`held_by_id`, `held_by_name`, `held_at`) and a task status `paused`; changes no rows; take a backup. Feature bullet: who may pause (as Cancel); what stops (agent steps' processes, check commands; project locks let go; queued steps taken out); what never happens (step failed, retry or restart counted, check counted as a failed try); while paused approvals / budget raises are recorded but nothing starts; a restart keeps it paused; Resume continues each agent step in its own conversation with the note, starts a new one with the record when it can't (said in the run log), runs checks again, waits for the project lock if another run took it; Cancel still works; endpoints `POST /workflows/runs/{id}/pause|resume`. Builds: Pause on a running build also pauses its current run, Resume resumes it; a build's run may be paused from its run page; the build page says "Its current run is paused by <name>".

- [ ] **Step 1: Write the sections.**
- [ ] **Step 2: Check** every endpoint, status word and sentence in the README matches Tasks 3–7 (`grep -n "pause" README.md`).
- [ ] **Step 3: Full backend and frontend runs** — backend: `... -m pytest ... tests/` (expected PASS); frontend: `npx vitest run --maxWorkers=2 --minWorkers=1 --testTimeout=30000` and `npm run build` (expected PASS).
- [ ] **Step 4: Commit**

```bash
git add README.md
git commit -m "docs(readme): pause and resume a workflow run"
```
