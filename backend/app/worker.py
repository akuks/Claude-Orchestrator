"""Claude Code worker manager.

An in-process asyncio pool that dispatches queued tasks respecting priority and
a concurrency limit. Each task spawns the Claude Code CLI in an isolated
workspace, streams its stream-json output as normalized events, and records
results + output artifacts. No external broker/queue needed for Phase 1.
"""

import asyncio
import json
import logging
import math
import mimetypes
import os
import signal
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import func, select, update

from . import auth, context_store, mcp_manager, memory, notifications, planlimits, preferences, rootcommit, security
from .access import effective_project_id
from .agent_env import PROJECT_ENV_BLOCKED, MissingCredential, build_agent_env, credential_ref
from .config import settings
from .constants import RESUME_BUDGET_FLOOR, Priority, Status
from .decisions import after_run
from .decisions import track as decision_track
from .database import SessionLocal
from .events import broker
from .gates import test_results
from .gates.testcmd import looks_like_test
from .launch import critical, store as launch_store
from .guard import co_hook as guard_co_hook
from .guard import grants as guard_grants
from .guard import policy_inputs
from .guard import runtime as guard_runtime
from .guard.plugin import ensure_plugin
from .models import (Agent, Artifact, McpCall, Project, SkillPack, Task, TaskEvent, TaskHandoff, TaskQuestion,
                     TaskUsage, User)
from .briefs import scope as brief_scope
from . import tiers as org_tier_map
from .redaction import dotenv_values, redact, redact_head, redact_obj, secrets_from_env, strip_query
from .resume import gitfacts, ground_rules, handoff, prompting, recovery
from .resume.texts import CRED_NOTE, NO_SESSION_NOTE, RECOVERED_CONTINUE
from .runpause import PAUSE_WHY, task_run_held
from .usage import tracker as usage_tracker

log = logging.getLogger(__name__)

# background after-run jobs; held so they are not garbage-collected mid-run
_AFTER_JOBS: set = set()

_MAX_TOOL_RESULT_CHARS = 2000


def _guard_project(proj: Project, directory: str | None) -> SimpleNamespace:
    """The project's guard and policy settings for this run (``directory``
    None: an ad-hoc thread step keeps its own workspace as the project dir)."""
    return SimpleNamespace(
        id=proj.id,
        directory=directory,
        guard_enabled=getattr(proj, "guard_enabled", True),
        approval_wait_seconds=getattr(proj, "approval_wait_seconds", 300),
        trust=getattr(proj, "trust", "own"),
        quarantine=getattr(proj, "quarantine", False),
        on_no_answer=getattr(proj, "on_no_answer", "deny"),
        readonly_paths=list(getattr(proj, "readonly_paths", None) or []),
        reference_project_ids=list(getattr(proj, "reference_project_ids", None) or []),
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def project_name_for(s, task: Task) -> str | None:
    """The CURRENT name of the task's project, used to match project-scoped MCP
    servers (which are keyed by project name). Task.project is a snapshot taken
    at creation and goes stale on rename; trusting it would hand a renamed
    project's old tasks to whichever project later takes the freed name. No
    project link → no project-scoped servers."""
    if not task.project_id:
        return None
    proj = await s.get(Project, task.project_id)
    return proj.name if proj is not None else None


def _snapshot(root: Path) -> dict[str, float]:
    snap: dict[str, float] = {}
    if not root.exists():
        return snap
    for p in root.rglob("*"):
        if p.is_file():
            try:
                snap[str(p.relative_to(root))] = p.stat().st_mtime
            except OSError:
                continue
    return snap


def _collect_artifacts(root: Path, before: dict[str, float]) -> list[dict]:
    out: list[dict] = []
    for p in root.rglob("*"):
        if not p.is_file():
            continue
        rel = str(p.relative_to(root))
        try:
            st = p.stat()
        except OSError:
            continue
        if rel not in before or before[rel] != st.st_mtime:
            mime, _ = mimetypes.guess_type(p.name)
            out.append(
                {"filename": p.name, "rel_path": rel, "size": st.st_size, "mime": mime}
            )
    return out


_TRANSIENT_MARKERS = (
    "rate limit",
    "rate_limit",
    "429",
    "overloaded",
    "529",
    "api_error",
    "internal server error",
    " 500",
    " 502",
    " 503",
    "econnreset",
    "etimedout",
    "connection reset",
    "fetch failed",
    "socket hang",
    "network error",
)


def _is_transient(stderr: str) -> bool:
    """True if a failure looks retryable (rate limit / overload / network).
    Deliberately excludes max-turns and other non-transient stops."""
    text = (stderr or "").lower()
    if "max_turns" in text or "max turns" in text:
        return False
    return any(m in text for m in _TRANSIENT_MARKERS)


def _flatten(value) -> str:
    """A tool result's content as one text (its original length is what usage measures)."""
    if isinstance(value, list):
        parts = []
        for b in value:
            if isinstance(b, dict):
                parts.append(b.get("text") or b.get("content") or "")
            else:
                parts.append(str(b))
        value = " ".join(str(p) for p in parts)
    return str(value)


def _short(value, secrets: list[str] | None = None) -> str:
    """A stored tool result: redacted before the cut (so no secret prefix survives it), THEN URL queries dropped
    (stripping first could cut a ? or # password out of reach of the user:password@ mask)."""
    text = _flatten(value)
    if secrets is not None:
        return strip_query(redact_head(text, secrets, _MAX_TOOL_RESULT_CHARS))
    return strip_query(text[:_MAX_TOOL_RESULT_CHARS])


def _run_secret_values(env, workspace) -> list[str]:
    """The run's secrets: the env's sensitive values plus the workspace's top-level ``.env*`` values (phase 7e,
    F90b), longest first. A folder that cannot be read adds nothing."""
    try:
        extra = dotenv_values(workspace)
    except Exception:  # noqa: BLE001 - never stops a run
        log.debug("dotenv values: %s unreadable", workspace, exc_info=True)
        extra = []
    return sorted(set(secrets_from_env(env)) | set(extra), key=len, reverse=True)


COORDINATOR_BRIEF_LINE = (
    "Give a builder a brief (goal, can_change, cannot_change, done, stop); co-guard enforces its CAN/CANNOT change.")


async def _coordinator_context(s, task_id: str, me_id: str) -> str:
    """Build the registry + delegation instructions injected into a coordinator's
    prompt: the other agents it can delegate to, and how to dispatch to them."""
    rows = (await s.execute(select(Agent).order_by(Agent.folder, Agent.name))).scalars().all()
    lines = []
    for a in rows:
        if a.id == me_id or a.coordinator:
            continue  # don't list self or other coordinators
        flags = []
        if a.requires_approval:
            flags.append("approval-gated")
        if a.allow_remote:
            flags.append("ssh")
        suffix = f" [{', '.join(flags)}]" if flags else ""
        where = f" (project: {a.folder})" if a.folder else ""
        lines.append(f'- "{a.name}"{where}{suffix}: {a.description or "—"}')
    registry = "\n".join(lines) or "(no specialist agents available)"
    base = settings.api_base.rstrip("/")
    return (
        "# You are a COORDINATOR (tech lead)\n"
        "Analyse the task below, break it into sub-tasks, and DELEGATE each to the "
        "right specialist agent — do not write the code yourself.\n\n"
        "## Agents you can delegate to\n"
        f"{registry}\n\n"
        "## How to delegate\n"
        "Dispatch all independent sub-tasks in ONE call so they run in parallel. "
        "Use curl against the local orchestrator API:\n"
        f"```\ncurl -s -X POST {base}/agents/dispatch -H \"Authorization: Bearer $CO_API_TOKEN\" -H 'Content-Type: application/json' -d '{{\n"
        '  "parent_task_id": "' + task_id + '",\n'
        '  "items": [\n'
        '    {"agent": "<exact agent name>", "prompt": "<what that agent should do>", "brief": {"goal": "…", "can_change": ["src/**"], "cannot_change": ["migrations/**"], "done": "…", "stop": "…"}},\n'
        '    {"agent": "<exact agent name>", "prompt": "<...>"}\n'
        "  ]\n}'\n```\n"
        f"{COORDINATOR_BRIEF_LINE}\n"
        "Each item becomes a real child task (shown under you). For a dependent stage "
        "(e.g. test AFTER code, deploy AFTER test), dispatch the first stage, then "
        f"poll each child with `curl -s -H \"Authorization: Bearer $CO_API_TOKEN\" {base}/tasks/<child_id>` until its status is "
        "`completed` (abort the chain if one is `failed`), then dispatch the next "
        "stage. Approval-gated agents (e.g. deploy) will sit in `awaiting_approval` "
        "until a human approves — report that and move on; do not try to approve them.\n"
        "Finish with a short summary: which agents you delegated what, and the child "
        "task ids."
    )


class WorkerManager:
    def __init__(self) -> None:
        self._queue: asyncio.PriorityQueue = asyncio.PriorityQueue()
        self._sem = asyncio.Semaphore(settings.worker_concurrency)
        self._running: dict[str, asyncio.subprocess.Process] = {}
        self._cancelled: set[str] = set()
        # task_id -> the current run's secret values (see _run_job's emit).
        self._run_secrets: dict[str, list[str]] = {}
        # task_id -> {"emit", "reported"} of a live run: POST /guard/report
        # emits through the run's own emit (same seq, same redaction), and the
        # spool ingestion skips what was already reported (Counter of keys).
        self._guard_live: dict[str, dict] = {}
        # task_id -> the run's outside-commit base, fixed at spawn (F9); the
        # finish snapshot uses it too.
        self._run_since: dict[str, str | None] = {}
        # task_id -> the live run's ctx, until _finish (critical-path warning on every end state)
        self._run_ctx: dict[str, dict] = {}
        # task_id -> the edit calls of every attempt so far (kept across auto-retries, dropped by _finish)
        self._run_edits: dict[str, list] = {}
        # task_id -> the live run's UsageTracker (phase 3b); _finish stores its last figures.
        self._usage: dict[str, usage_tracker.UsageTracker] = {}
        # task_id -> the live run's read state of co-guard's token-care spool lines (_new_usage_spool)
        self._usage_spool: dict[str, dict] = {}
        # task ids a live _run_guarded holds (the sweep never recovers them),
        # and ids a recover() is working on (never two side by side)
        self._active: set[str] = set()
        self._recovering: set[str] = set()
        # task_id -> the timer of a queued task waiting for its Claude plan's reset time (phase 7c)
        self._waits: dict[str, asyncio.Task] = {}
        # task ids a person's pause is stopping (their run ends `paused`, or they are parked on pickup)
        self._pausing: set[str] = set()
        # set by the workflow runner: a line on a run's log (run_id, text, details); C1's "started a new
        # conversation" after a paused step could not continue its own session
        self.run_note: Callable[[str, str, str | None], Awaitable[None]] | None = None
        self._dispatcher: asyncio.Task | None = None
        self._sweeper: asyncio.Task | None = None

    # ---- lifecycle -------------------------------------------------------

    async def start(self) -> None:
        # MCP config folders (vault secrets, tool start folders) a crash left behind
        await mcp_manager.sweep_stale_configs()
        self._dispatcher = asyncio.create_task(self._dispatch_loop())
        await self._requeue_pending()
        self._sweeper = asyncio.create_task(self._sweep_loop())

    @staticmethod
    def _signal_group(proc, sig: int) -> None:
        """Signal claude AND every tool it started: it runs in its own process
        group (start_new_session); fall back to the process alone."""
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.send_signal(sig)
            except ProcessLookupError:
                pass

    async def stop(self) -> None:
        if self._dispatcher:
            self._dispatcher.cancel()
        if self._sweeper:
            self._sweeper.cancel()
        for proc in list(self._running.values()):
            self._signal_group(proc, signal.SIGTERM)

    async def _requeue_pending(self) -> None:
        """On boot, re-queue anything left QUEUED; a RUNNING row was cut off
        by the restart and goes through ``recover``."""
        async with SessionLocal() as s:
            rows = (
                await s.execute(
                    select(Task.id, Task.status, Task.priority, Task.created_at)
                    .where(Task.status.in_([Status.QUEUED, Status.RUNNING]))
                )
            ).all()
        for tid, status, priority, created_at in rows:
            if status == Status.QUEUED:
                await self._enqueue(tid, priority, created_at)
                continue
            try:
                await self.recover(tid, "server restart")
            except Exception:  # noqa: BLE001 - one bad row never stops the boot (the sweep retries it)
                log.exception("recovery: %s failed at boot", tid)

    # ---- public control --------------------------------------------------

    async def submit(self, task_id: str, priority: str, created_at: datetime) -> None:
        await self._enqueue(task_id, priority, created_at)

    async def cancel(self, task_id: str) -> None:
        self._cancelled.add(task_id)
        proc = self._running.get(task_id)
        if proc:
            self._signal_group(proc, signal.SIGTERM)
        if task_id in self._waits:  # waiting for a plan reset: it ends now, not at the reset time
            await self.wake([task_id])
        if proc is None:  # a paused step has no run and no queue entry: it ends here
            async with SessionLocal() as s:
                task = await s.get(Task, task_id)
                # (the mark gone: a pause wind-down ended it while this read was at work)
                if task is not None and task.status == Status.PAUSED and task_id in self._cancelled:
                    self._pausing.discard(task_id)
                    await self._end_cancelled_queued(s, task, only_from=Status.PAUSED)

    async def pause(self, task_id: str) -> None:
        """A person's pause: a live run is stopped (its end is `paused`, not failed, see _stop_for_pause);
        a step waiting for a plan reset is woken and parked on pickup; a row still queued is paused now."""
        self._pausing.add(task_id)
        proc = self._running.get(task_id)
        if proc:
            self._signal_group(proc, signal.SIGTERM)
        if task_id in self._waits:
            await self.wake([task_id])
        async with SessionLocal() as s:
            await s.execute(update(Task).where(Task.id == task_id, Task.status == Status.QUEUED)
                            .values(status=Status.PAUSED))
            await s.commit()

    async def resume_paused(self, task_id: str) -> bool:
        """A paused step is queued again (its paused record kept: it continues its own session with the
        note). True when it was paused and is queued now. A run still winding down from the pause (row not
        `paused` yet) is left to end `paused`: nothing changes and the answer is False."""
        async with SessionLocal() as s:
            res = await s.execute(update(Task).where(Task.id == task_id, Task.status == Status.PAUSED)
                                  .values(status=Status.QUEUED))
            await s.commit()
            if not res.rowcount:
                return False
        self._pausing.discard(task_id)
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            priority, created_at = t.priority, t.created_at
        await self._enqueue(task_id, priority, created_at)
        return True

    async def wake(self, task_ids) -> list[str]:
        """Queued tasks waiting for their plan's reset time start being picked again now ("Try now"): their
        timers stop and they are queued (the start check runs again). Returns the ids woken."""
        woken = []
        for tid in task_ids:
            timer = self._waits.pop(tid, None)
            if timer is None:
                continue
            timer.cancel()
            woken.append(tid)
        if woken:
            async with SessionLocal() as s:
                rows = (await s.execute(select(Task.id, Task.priority, Task.created_at)
                                        .where(Task.id.in_(woken)))).all()
            for tid, priority, created_at in rows:
                await self.submit(tid, priority, created_at)
        return woken

    def _wait_then_submit(self, task_id: str, delay: float, priority, created_at) -> None:
        """Queue the task again after ``delay`` seconds (a plan-limit wait); one timer per task."""
        old = self._waits.pop(task_id, None)
        if old is not None:
            old.cancel()
        timer = asyncio.create_task(self._retry_after(task_id, max(0.0, delay), priority, created_at))
        self._waits[task_id] = timer

        def _done(t, tid=task_id):
            if self._waits.get(tid) is t:
                self._waits.pop(tid, None)

        timer.add_done_callback(_done)

    async def _end_cancelled_queued(self, s, task: Task, *, only_from: str | None = None,
                                    folded: float = 0.0) -> bool:
        """A cancelled step that never runs again (cancelled while queued or in a retry backoff): CANCELLED,
        the `completed` event, the critical-path warning for the edits of its earlier attempts, and its
        cancel / edit bookkeeping dropped. ``only_from``: the row ends only while its status is still that
        one (one conditional write: a Resume or a pickup during the awaits here wins), else nothing is
        written or sent and the answer is False. ``folded``: what the caller has already folded into
        total_cost_usd (_fold_spent with the stopped segment). A step that had been paused gets its
        segments' cost on its usage row too, in the same commit that sets ``spent_before`` to 0 (once)."""
        task_id = task.id
        self._cancelled.discard(task_id)
        edits = self._run_edits.pop(task_id, None)
        self._run_ctx.pop(task_id, None)
        if edits:
            await self._emit_critical_paths(task_id, {"edit_calls": edits}, self._emit_offline_for(task_id))
        if only_from is None:
            paused_cost = folded + self._fold_spent(task)
            task.status = Status.CANCELLED
            task.completed_at = _now()
            await self._usage_row_paused_cost(s, task_id, paused_cost)
            await s.commit()
        else:
            # the fold worked out from the read, written only with the status change (the object untouched:
            # an autoflush would write it whatever the status)
            rec = task.recovery
            spent = self._spent_before(rec)
            values = {"status": Status.CANCELLED, "completed_at": _now()}
            if isinstance(rec, dict) and "spent_before" in rec:
                values["recovery"] = {**rec, "spent_before": 0.0}
            if spent > 0:
                values["total_cost_usd"] = (task.total_cost_usd or 0.0) + spent
            res = await s.execute(update(Task).where(Task.id == task_id, Task.status == only_from)
                                  .values(**values).execution_options(synchronize_session=False))
            if not res.rowcount:
                await s.rollback()
                return False
            await self._usage_row_paused_cost(s, task_id, folded + spent)
            await s.commit()
        await broker.publish(
            task_id, {"seq": 0, "type": "completed", "payload": {"status": Status.CANCELLED}}
        )
        try:  # co-guard: drop follow-ups deferred on this step
            await guard_grants.after_task_finished(task_id, submit=self.submit)
        except Exception:  # noqa: BLE001
            pass
        return True

    async def _retry_after(self, task_id, delay, priority, created_at) -> None:
        await asyncio.sleep(delay)
        if task_id in self._cancelled:
            try:  # cancelled during the backoff: it ends here, not stuck QUEUED
                async with SessionLocal() as s:
                    task = await s.get(Task, task_id)
                    if task is not None:
                        await self._end_cancelled_queued(s, task)
                    else:
                        self._cancelled.discard(task_id)
                        self._run_edits.pop(task_id, None)
            except Exception:  # noqa: BLE001
                log.exception("cancel during retry backoff failed for %s", task_id)
            return
        await self.submit(task_id, priority, created_at)

    # ---- dispatch --------------------------------------------------------

    async def _enqueue(self, task_id: str, priority: str, created_at: datetime) -> None:
        order = Priority.ORDER.get(priority, 2)
        ts = created_at.timestamp() if created_at else 0.0
        await self._queue.put((order, ts, task_id))

    async def _dispatch_loop(self) -> None:
        while True:
            _, _, task_id = await self._queue.get()
            await self._sem.acquire()
            asyncio.create_task(self._run_guarded(task_id))

    async def _run_guarded(self, task_id: str) -> None:
        if task_id in self._active:  # a second queue entry of a step already running: never a second process
            self._sem.release()
            return
        self._active.add(task_id)
        try:
            await self._run_job(task_id)
        except Exception as exc:  # noqa: BLE001 - never let the pool die
            await self._finish(
                task_id,
                Status.FAILED,
                error=f"worker error: {exc}",
                secrets=self._run_secrets.get(task_id),
            )
        finally:
            self._run_secrets.pop(task_id, None)
            self._guard_live.pop(task_id, None)
            self._run_ctx.pop(task_id, None)
            self._run_since.pop(task_id, None)
            self._active.discard(task_id)
            self._sem.release()

    # ---- execution -------------------------------------------------------

    async def _run_job(self, task_id: str) -> None:
        # Continue the event sequence across retries so re-runs append cleanly.
        async with SessionLocal() as s:
            seq = (
                await s.execute(
                    select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task_id)
                )
            ).scalar() or 0

        # Values of this run's sensitive env (filled once the env is built, and
        # again once CO_API_TOKEN is minted). Every event payload is redacted
        # against it (plus known token shapes) before it is stored or streamed:
        # an agent can print its env and run logs are readable by project members.
        # Kept per task on the worker so _run_guarded's exception path can
        # redact by exact value too.
        run_secrets: list[str] = []
        self._run_secrets[task_id] = run_secrets
        run_state = {"events": 0}  # events emitted by this run (the heartbeat's "new events")

        async def emit(etype: str, payload: dict) -> None:
            nonlocal seq
            seq += 1
            run_state["events"] += 1
            payload = redact_obj(payload, run_secrets)
            async with SessionLocal() as s:
                s.add(TaskEvent(task_id=task_id, seq=seq, type=etype, payload=payload))
                await s.commit()
            await broker.publish(task_id, {"seq": seq, "type": etype, "payload": payload})

        self._guard_live[task_id] = {"emit": emit, "reported": Counter()}

        # A disabled user's queued/automated tasks must not run.
        async with SessionLocal() as s:
            t0 = await s.get(Task, task_id)
            owner = await s.get(User, t0.created_by) if t0 and t0.created_by else None
            owner_disabled = owner is not None and not owner.active
        if owner_disabled:
            await emit("error", {"message": "Task owner is disabled"})
            await self._finish(task_id, Status.FAILED, error="Task owner is disabled")
            return

        # A person's pause: a paused step, one being paused or a step of a held run is parked on pickup
        # (the priority queue, boot requeue, retry backoff and plan-limit timers all come through here).
        if task_id not in self._cancelled and await self._park_if_paused(task_id):
            return

        # Claude plan limits (7c): a task waiting for its plan's reset time, or whose credential's plan is
        # at its limit now, stays queued and is picked again after the reset time + 1 minute.
        if task_id not in self._cancelled and await self._plan_wait(task_id, emit):
            return

        # Load + mark running (or short-circuit if cancelled while queued).
        async with SessionLocal() as s:
            task = await s.get(Task, task_id)
            if task is None:
                return
            if task_id in self._cancelled:
                await self._end_cancelled_queued(s, task)
                return
            # only a queued row starts (a stale queue entry of a row already running, paused or ended doesn't)
            moved = await s.execute(update(Task).where(Task.id == task_id, Task.status == Status.QUEUED)
                                    .values(status=Status.RUNNING))
            if not moved.rowcount:
                await s.rollback()
                return
            task.status = Status.RUNNING
            task.started_at = _now()
            task.not_before = task.wait_reason = None
            task.run_pgid = task.run_proc_start = None  # this run's are recorded at spawn
            try:  # launch list: a linked open item becomes started; never fails the task
                async with s.begin_nested():
                    await launch_store.mark_started_for_task(s, task)
            except Exception:  # noqa: BLE001
                log.warning("launch auto-start failed for task %s", task_id, exc_info=True)
            prompt = task.prompt
            model = task.model
            max_turns = task.max_turns
            max_budget_usd = task.max_budget_usd
            spent_before = self._spent_before(task.recovery)  # what this step's paused segments cost
            project = await project_name_for(s, task)
            project_id = task.project_id
            resume_session_id = task.resume_session_id
            attempt = task.attempt
            task_priority = task.priority
            task_created_at = task.created_at
            system_prompt = task.system_prompt
            allow_remote = task.allow_remote
            read_only = task.read_only
            # A project build's task (spec ruling 9): publishing stays a person's step, by tool.
            from .builds.setup import is_build_task

            no_publish = await is_build_task(s, task)
            task_agent_id = task.agent_id
            task_owner = task.created_by
            workspace = Path(task.workspace_dir or (settings.workspaces_dir / task_id))
            # Per-project environment (toolchain scoping) for this task's subprocess.
            project_env = {}
            # co-guard: the project's guard and policy settings.
            guard_project = None
            proj = None
            if task.project_id:
                proj = await s.get(Project, task.project_id)
                if proj and proj.env:
                    project_env = dict(proj.env)
                if proj is not None:
                    guard_project = _guard_project(proj, proj.directory)
            else:
                # An ad-hoc step of a project thread (follow-up / dispatched
                # child): the thread root's guard settings, as approvals use
                # (access.effective_project_id); its own workspace stays its
                # project dir.
                eff = await effective_project_id(s, task)
                proj = await s.get(Project, eff) if eff else None
                if proj is not None:
                    guard_project = _guard_project(proj, None)
            fresh_session_tokens = proj.fresh_session_tokens if proj is not None else None
            # Coordinator: inject the live agent registry + how to delegate — but
            # NOT inside a workflow, where the workflow owns the orchestration and a
            # coordinator agent is used only as a planning step.
            coordinator_block = None
            if task_agent_id and not task.workflow_run_id:
                me = await s.get(Agent, task_agent_id)
                if me is not None and me.coordinator:
                    coordinator_block = await _coordinator_context(s, task_id, me.id)
            # Enabled skill packs (Claude Code plugins) for this task: global ones
            # plus any scoped to this task's project.
            plugin_dirs, loaded_packs = [], []
            packs = (
                await s.execute(select(SkillPack).where(SkillPack.enabled.is_(True)))
            ).scalars().all()
            for p in packs:
                if p.scope == "global" or (p.scope == "project" and p.project_id == task.project_id):
                    if Path(p.local_path).exists():
                        plugin_dirs.append(p.local_path)
                        loaded_packs.append(p)
            # forge v0.7.0: with superpowers loaded, the main session gets the precedence line
            superpowers = ground_rules.has_superpowers(loaded_packs)
            await s.commit()
        # A paused step carries on with what is left of its own cap; with nothing left it ends as a run over
        # its spending limit does (failed), without starting claude.
        if spent_before and max_budget_usd:
            left = round(float(max_budget_usd) - spent_before, 6)
            if left <= 0:
                msg = (f"This step used up its spending limit (${spent_before:.2f} of "
                       f"${float(max_budget_usd):.2f}) before it was paused.")
                await emit("error", {"message": msg})
                await self._finish(task_id, Status.FAILED, error=msg)
                return
            max_budget_usd = max(left, RESUME_BUDGET_FLOOR)

        # Re-read the prompt now that the task is marked running: a co-guard
        # resume approval may have joined this queued follow-up (its update
        # applies only while the task is still queued).
        async with SessionLocal() as s:
            fresh = await s.get(Task, task_id)
            if fresh is not None:
                prompt = fresh.prompt

        # Build the subprocess environment from scratch (app.agent_env): the
        # allowlisted base + project env + the task creator's own credentials
        # (or the org fallback). Nothing else of the server env is inherited, so
        # server config (CO_*) and the server's own Claude/GitHub credentials
        # never reach the agent, which a member can make print its env. No
        # credential (or a legacy ownerless task): fail before spawning.
        try:
            async with SessionLocal() as s:
                sub_env = await build_agent_env(s, task_owner, project_env=project_env)
            run_secrets[:] = _run_secret_values(sub_env, workspace)
        except MissingCredential as e:
            await emit("error", {"message": str(e)})
            await self._finish(task_id, Status.FAILED, error=str(e))
            return

        workspace.mkdir(parents=True, exist_ok=True)
        await emit("started", {"model": model, "max_turns": max_turns})

        # Resume or fresh (F1): resume only a session this account actually has
        # (<CLAUDE_CONFIG_DIR>/projects/<cwd>/<id>.jsonl), made under the same
        # credential, by the person who continues the thread. The check reads the
        # stored credential_ref, so it runs before this run's ref is stored.
        cred_ref = credential_ref(sub_env)
        plan_owner = planlimits.owner_of_env(sub_env, task_owner, cred_ref)
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            resume_session_id, fresh_reason = await prompting.decide_session(
                s, t, cred_ref, sub_env.get("CLAUDE_CONFIG_DIR"))
            t.credential_ref = cred_ref
            await s.commit()
        if fresh_reason:
            await emit("fresh_session", {"reason": fresh_reason,
                                         **({"credentials_changed": True} if fresh_reason == CRED_NOTE else {})})
        if resume_session_id is None:
            await self._note_paused_fresh(t, fresh_reason)

        # The one composer (app.resume.prompting): project context, the
        # handoff, the log tail, the recovery record, other runs, git notes.
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            recovery_block = self._recovery_block(t)
            origin = t.origin
            try:
                prompt, ctx_log = await prompting.compose(
                    s, t, base_prompt=prompt, resumed=resume_session_id is not None,
                    wanted_resume=prompting.wanted_resume(t), recovery_block=recovery_block,
                    secrets=run_secrets)
            except Exception:  # noqa: BLE001 - a failed composition never stops a run
                log.exception("prompting: compose failed for %s; running with the step's own prompt", task_id)
                ctx_log = {"blocks": [], "compose_failed": True}
                if recovery_block is not None:
                    # a recovered step is never a bare re-run: the record still goes in
                    prompt = (f"{redact(recovery_block, run_secrets)}{prompting.SEP}"
                              f"{RECOVERED_CONTINUE if resume_session_id else prompt}")
            if recovery_block is not None and prompting.recovering(t) and not ctx_log.get("compose_failed"):
                # the record goes into this prompt once
                t.recovery = {**t.recovery, "pending": False}
                await s.commit()
        if ctx_log.get("blocks") or ctx_log.get("compose_failed"):
            await emit("context", ctx_log)
        # A fresh guard follow-up keeps today's project preamble (Phase 2).
        if origin == "guard" and recovery_block is None and project_id and not resume_session_id:
            preamble, guard_ctx = await memory.assemble_context(project_id, prompt)
            if preamble:
                prompt = f"{preamble}\n\n---\n\n# Task\n\n{prompt}"
                await emit("context", guard_ctx)

        # Context Store (tiered): write applicable curated docs (L2) to a per-task
        # snapshot dir outside the cwd, and prepend their one-line abstracts (L0)
        # so the agent opens only what's relevant. Also on resumed threads — each
        # task gets its own snapshot, and the previous one is cleaned up.
        kb_index, kb_log = await context_store.prepare_for_task(project_id, task_id)
        if kb_index:
            prompt = f"{kb_index}\n\n---\n\n# Task\n\n{prompt}"
            await emit("context_store", kb_log)

        # Coordinator: prepend the agent registry + delegation instructions.
        if coordinator_block and not resume_session_id:
            prompt = f"{coordinator_block}\n\n---\n\n# Task\n\n{prompt}"
            await emit("coordinator", {"agents_injected": True})

        # Resolve MCP servers for this task and write the per-task config to a
        # dedicated area that is NEVER any task's working directory (not the repo,
        # not the sandbox cwd), so the config's vault secrets can't be read in — or
        # committed from — the agent's cwd. --mcp-config uses the absolute path.
        # Each stdio tool starts from its own empty folder under it, not from the
        # project (whose .npmrc / node_modules could otherwise choose what runs);
        # the folder claude starts in reaches the tool as CO_PROJECT_DIR.
        mcp_config_dir = mcp_manager.task_config_dir(task_id)
        mcp = await mcp_manager.prepare_for_task(
            project, mcp_config_dir, project_dir=str(workspace) if proj is not None else None)

        # co-guard: per-task policy + spool dir (outside the cwd), env, and the
        # settings that could switch its hooks off (Ruling R6 follow-up).
        guard_plugin, setting_sources, guard_inputs = await self._prepare_guard(
            task_id, guard_project, workspace, sub_env, mcp, emit, owner_id=task_owner
        )
        if guard_plugin is None:
            return
        # external projects: forge's data line (also re-added by the SessionStart hook)
        main_text, included = guard_inputs.main_text, list(guard_inputs.ground_included)
        if superpowers:
            main_text = "\n\n".join(filter(None, [main_text, ground_rules.PRECEDENCE_LINE]))
            included.append("precedence")
        personal_count = 0
        if guard_inputs.personal_prefs and task_owner:  # phase 8b: the starter's own list, main session only
            try:
                prefs_text, personal_count = await preferences.load_paragraph(task_owner, run_secrets)
            except Exception:  # noqa: BLE001 - a failed load never fails the task
                log.warning("preferences: could not load for task %s; not added", task_id, exc_info=True)
                prefs_text, personal_count = None, 0
            if prefs_text:
                main_text = "\n\n".join(filter(None, [main_text, prefs_text]))
                included.append("personal_prefs")
        if guard_inputs.decisions_index:  # phase 4a: the project's decision index, after the ground rules
            main_text = "\n\n".join(filter(None, [main_text, guard_inputs.decisions_index]))
            included.append("decisions")
        brief_text = redact(guard_inputs.brief_text, run_secrets) if guard_inputs.brief_text else None
        if brief_text:  # phase 4c: re-sent on every step and kept through compaction
            main_text = "\n\n".join(filter(None, [main_text, brief_text]))
            included.append("brief")
        system_prompt = "\n\n".join(filter(None, [system_prompt, guard_inputs.data_line, main_text]))
        await emit("ground_rules", {"included": included,
                                    **({"personal_count": personal_count} if "personal_prefs" in included else {})})

        # Repo-backed project tasks: skip artifact diffing (git tracks changes and
        # scanning a whole repo is slow/noisy). Sandbox tasks still collect outputs.
        before = {} if project_id else _snapshot(workspace)

        cmd = [
            settings.claude_bin,
            "--print",
            "--verbose",
            "--output-format",
            "stream-json",
            "--max-turns",
            str(max_turns),
            "--permission-mode",
            settings.claude_permission_mode,
            # (no --include-hook-events: the co-guard watchdog reads the hook's
            # spool; stream hook events would only double the event writes)
            # co-guard first, before any skill pack.
            "--plugin-dir",
            guard_plugin,
        ]
        if setting_sources:
            cmd += ["--setting-sources", setting_sources]
        # Only force a model when one was chosen; otherwise Claude Code uses its
        # own configured default.
        if model:
            cmd += ["--model", model]
        if settings.fallback_model:
            cmd += ["--fallback-model", settings.fallback_model]
        if max_budget_usd:
            cmd += ["--max-budget-usd", str(max_budget_usd)]
        if system_prompt:
            cmd += ["--append-system-prompt", system_prompt]
        if resume_session_id:
            cmd += ["--resume", resume_session_id]
        # Load enabled skill packs (Claude Code plugins) for this task.
        for pd in plugin_dirs:
            cmd += ["--plugin-dir", pd]
        if plugin_dirs:
            await emit("skills", {"plugin_dirs": plugin_dirs})
        allowed_tools = list(mcp["allowed"]) if mcp else []
        disallowed_tools = list(mcp["disallowed"]) if mcp else []
        # co-guard cannot check PowerShell (Ruling R17): never offer it.
        disallowed_tools.append("PowerShell")
        # SSH is opt-in per agent: unless the task is remote-enabled, deny outbound
        # ssh/scp/sftp. Deny rules win even under --permission-mode bypassPermissions.
        if not allow_remote:
            disallowed_tools += ["Bash(ssh:*)", "Bash(scp:*)", "Bash(sftp:*)"]
        # Read-only agents cannot modify code: block file-edit tools and git writes.
        # Deny rules win even under --permission-mode bypassPermissions.
        if read_only:
            disallowed_tools += [
                "Edit", "Write", "MultiEdit", "NotebookEdit",
                "Bash(git commit:*)", "Bash(git push:*)", "Bash(git merge:*)",
                "Bash(git add:*)", "Bash(gh pr merge:*)",
            ]
        if no_publish:
            from .builds.setup import NO_PUBLISH

            disallowed_tools += [t for t in NO_PUBLISH if t not in disallowed_tools]
        if kb_index:
            # Let the agent Read the snapshot even outside bypassPermissions mode.
            cmd += ["--add-dir", kb_log["dir"]]
        # reference projects: readable (read-only under co-guard's readonly-source)
        for ref_dir in guard_inputs.add_dirs:
            cmd += ["--add-dir", ref_dir]
        if mcp:
            # Ruling R23: strict only when the orchestrator supplies MCP servers, so
            # tasks keep the MCP servers of admin-installed skill packs. Subagent
            # frontmatter mcpServers stay closed by R20b: writes to .claude/agents/**
            # need approval (agent-config) and the per-user config dir is hard-protected.
            cmd += ["--mcp-config", mcp["config_path"], "--strict-mcp-config"]
        # Ruling R20c: skills' / slash commands' inline !`cmd` would run outside PreToolUse.
        cmd += ["--settings", json.dumps({"disableSkillShellExecution": True})]
        if mcp:
            await emit(
                "mcp",
                {
                    "servers": mcp["server_names"],
                    "auto_approved": mcp["allowed"],
                    "blocked": mcp["disallowed"],
                },
            )
        if allowed_tools:
            cmd += ["--allowedTools", *allowed_tools]
        if disallowed_tools:
            cmd += ["--disallowedTools", *disallowed_tools]

        result = {
            "result_text": None,
            "num_turns": None,
            "total_cost_usd": None,
            "duration_ms": None,
            "is_error": False,
            "input_tokens": None,
            "output_tokens": None,
            "seen": False,  # a `result` event came (the step finished, whatever its exit code)
        }
        stderr_buf: list[str] = []

        # Names only, never values.
        await emit(
            "env",
            {
                "applied": sorted(k for k in project_env if k not in PROJECT_ENV_BLOCKED),
                "blocked": sorted(k for k in project_env if k in PROJECT_ENV_BLOCKED),
                "credentials": sub_env.credentials,
            },
        )

        # Scoped agent token: lets a coordinator call back into the API as the
        # task's owner (dispatch + read own tree). Env only - never in the prompt,
        # workspace files, events or logs. Ownerless (legacy) tasks run without one.
        if task_owner:
            async with SessionLocal() as s:
                # An interrupted earlier attempt (crash/restart) may have left one live.
                await auth.revoke_task_tokens(s, task_id)
                sub_env["CO_API_TOKEN"] = await auth.mint_token(
                    s,
                    task_owner,
                    "agent-task",
                    task_id,
                    ttl_seconds=min(settings.task_timeout_seconds, 86400),
                )
                await s.commit()
            run_secrets[:] = _run_secret_values(sub_env, workspace)

        # Resume bookkeeping (F8-F10): the head this run starts from, the
        # outside-commit base held for the whole run, and handoff.md from the
        # stored handoff (so an early compaction finds it).
        since = await self._spawn_handoff(task_id, workspace, run_secrets)
        # A folder that holds another repository than before (cloned again): a notice; the first start stores it.
        try:
            if proj is not None:
                changed = await asyncio.wait_for(rootcommit.at_task_start(proj.id, proj.directory), 6)
                if changed:
                    await emit("repo_changed", {"message": changed})
        except Exception:  # noqa: BLE001 - never stops a run
            log.debug("root commit check failed for %s", task_id, exc_info=True)

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(workspace),
                env=dict(sub_env),  # uvloop only accepts a plain dict
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                # Raise the per-line buffer limit; stream-json events can be large.
                limit=settings.stream_buffer_limit_bytes,
                # own process group, so the co-guard watchdog can stop the tools it started too
                start_new_session=True,
            )
        except FileNotFoundError:
            guard_runtime.remove_task_dir(task_id)
            await emit("error", {"message": f"Claude binary not found: {settings.claude_bin}"})
            await self._finish(
                task_id, Status.FAILED, error=f"Claude binary not found: {settings.claude_bin}"
            )
            return

        self._running[task_id] = proc
        if task_id in self._pausing:  # paused while this run was being set up: it stops at once
            self._signal_group(proc, signal.SIGTERM)
        await self._record_spawn(task_id, proc.pid)

        try:
            proc.stdin.write(prompt.encode())
            await proc.stdin.drain()
            proc.stdin.close()
        except (BrokenPipeError, ConnectionResetError):
            pass

        async def read_stderr() -> None:
            assert proc.stderr is not None
            while True:
                chunk = await proc.stderr.read(65536)
                if not chunk:
                    break
                stderr_buf.append(chunk.decode(errors="replace"))

        stderr_task = asyncio.create_task(read_stderr())

        tracker = self._usage[task_id] = usage_tracker.UsageTracker(secrets=run_secrets)  # fresh per attempt
        self._usage_spool[task_id] = self._new_usage_spool()
        await self._reset_usage_row(task_id)  # an earlier attempt's bands and figures are not this one's
        from .questions import service as questions_service

        await questions_service.dismiss_attempt_questions(task_id)  # nor its stale final-text questions
        ctx = {
            "task_id": task_id,
            "mcp_ids": {},
            "secrets": run_secrets,
            "since": since,
            "run": run_state,
            # token care (phase 3b): the step's usage, written to usage.json (<= 1 / 2 s)
            # and the TaskUsage row (<= 1 / 5 s) while running
            "usage": tracker,
            "usage_meta": {"max_budget_usd": max_budget_usd, "fresh_session_tokens": fresh_session_tokens},
            "usage_saved": None,
            "usage_written": None,
            # co-guard watchdog (Ruling R21): tool_use ids checked through the spool
            "guard": {"calls": {}, "lanes": {}, "done": set(), "seen": set(), "offset": 0, "violation": None,
                      "proc": proc, "emit": emit,
                      "spool": guard_runtime.task_dir(task_id) / guard_runtime.SPOOL_NAME},
        }
        # Claude plan limits (7c): whose plan this run uses and what the stream said about it
        ctx["plan"] = self._new_plan_ctx(plan_owner)
        # phase 7e (F102): the org's tier names for a helper's model; helpers whose tier comes from their first message
        try:
            async with SessionLocal() as s:
                ctx["tiers"] = await org_tier_map.org_tiers(s)
        except Exception:  # noqa: BLE001 - the defaults name the tiers then
            ctx["tiers"] = org_tier_map.normalized(None)
        ctx["helper_tier_wait"] = set()
        ctx["edit_calls"] = self._run_edits.setdefault(task_id, [])  # shared with the earlier attempts
        self._run_ctx[task_id] = ctx  # _finish reads its edit calls (critical-path warning)
        watch = asyncio.create_task(self._guard_watch(ctx))
        beat = asyncio.create_task(self._heartbeat_loop(task_id, ctx))
        try:
            await asyncio.wait_for(
                self._consume_stdout(proc, emit, result, ctx),
                timeout=settings.task_timeout_seconds,
            )
            await proc.wait()
        except asyncio.TimeoutError:
            beat.cancel()
            self._signal_group(proc, signal.SIGKILL)
            await proc.wait()
            await stderr_task
            self._running.pop(task_id, None)
            await self._ingest_guard_spool(task_id, emit)
            await emit("error", {"message": "Task exceeded time limit"})
            await self._finish(task_id, Status.FAILED, error="Task exceeded time limit")
            return
        finally:
            watch.cancel()
            beat.cancel()
            await stderr_task

        self._running.pop(task_id, None)
        exit_code = proc.returncode
        # a person's pause: the raw spool (what was in flight) before the ingest wipes it
        pause_spool = guard_runtime.read_spool_raw(task_id) if task_id in self._pausing else None
        await self._ingest_guard_spool(task_id, emit)

        if ctx["guard"]["violation"]:
            # never retried: the guard was not protecting this run
            self._cancelled.discard(task_id)
            msg = "co-guard was not running — task stopped for safety"
            await emit("error", {"message": msg})
            await self._finish(task_id, Status.FAILED, exit_code=exit_code,
                               error=f"{msg} ({ctx['guard']['violation']})", secrets=run_secrets)
            return

        if task_id in self._cancelled:
            self._cancelled.discard(task_id)
            self._pausing.discard(task_id)  # cancel wins over a pause
            await self._emit_critical_paths(task_id, ctx, emit)
            await emit("completed", {"status": Status.CANCELLED})
            await self._finish(task_id, Status.CANCELLED, exit_code=exit_code)
            return

        failed = result["is_error"] or (exit_code not in (0, None))
        if task_id in self._pausing:
            # stopped by the pause: not failed, not retried, not counted. A claude that handles the signal
            # may exit 0: only a `result` event means the step finished.
            if failed or not result["seen"]:
                await self._stop_for_pause(task_id, emit, exit_code, run_secrets, spool_raw=pause_spool)
                return
            self._pausing.discard(task_id)  # it finished just as the pause landed: it keeps its result
        artifacts = [] if project_id else _collect_artifacts(workspace, before)

        # Claude plan limit reached (7c): with a known reset time the task waits for it (not a retry
        # attempt); without one it takes the transient backoff below.
        # Only a strong signal (a rejected rate_limit_event, or the limit sentence in an error result) on a
        # plan (not an API key) holds work; weak ones (stderr 429, api_retry / assistant rate_limit) take
        # the old backoff and write nothing owner-wide.
        plan_hit = self._plan_limit_hit(ctx, result, "".join(stderr_buf)) if failed else None
        plan_owner_ = (ctx.get("plan") or {}).get("owner") or {}
        if plan_hit == "strong" and plan_owner_ and not plan_owner_.get("api_key"):
            row = await self._plan_record_hit(ctx, result, "".join(stderr_buf))
            if planlimits.is_holding(row):
                hits = await self._count_plan_hit(task_id)
                if hits >= planlimits.REQUEUE_MAX:
                    await self._stop_for_plan(task_id, emit, exit_code, result, artifacts, run_secrets)
                    return
                await self._requeue_for_plan(task_id, row, emit)
                return
        else:
            await self._count_plan_hit(task_id, reset=True)  # the run got past the limit

        # Auto-retry transient failures (rate limits / overload / network) with
        # exponential backoff, up to the configured attempt limit.
        if (
            failed
            and attempt < settings.retry_max_attempts
            and (plan_hit or _is_transient("".join(stderr_buf)))
        ):
            backoff = settings.retry_backoff_seconds * (2**attempt)
            await emit(
                "retry",
                {"attempt": attempt + 1, "backoff_seconds": backoff, "reason": "transient error"},
            )
            async with SessionLocal() as s:
                t = await s.get(Task, task_id)
                if t is not None:
                    t.attempt = attempt + 1
                    t.status = Status.QUEUED
                # This attempt is over: don't leave its token live through backoff.
                await auth.revoke_task_tokens(s, task_id)
                await s.commit()
            self._usage.pop(task_id, None)  # the next attempt counts afresh
            self._run_ctx.pop(task_id, None)
            self._usage_spool.pop(task_id, None)  # (its spool was wiped by the ingest)
            asyncio.create_task(
                self._retry_after(task_id, backoff, task_priority, task_created_at)
            )
            return

        status = Status.FAILED if failed else Status.COMPLETED
        await self._emit_critical_paths(task_id, ctx, emit)
        await emit(
            "completed",
            {
                "status": status,
                "num_turns": result["num_turns"],
                "cost": result["total_cost_usd"],
                "artifacts": len(artifacts),
            },
        )
        await self._finish(
            task_id,
            status,
            exit_code=exit_code,
            result_text=result["result_text"],
            num_turns=result["num_turns"],
            total_cost_usd=result["total_cost_usd"],
            duration_ms=result["duration_ms"],
            input_tokens=result["input_tokens"],
            output_tokens=result["output_tokens"],
            error=("".join(stderr_buf).strip() or None) if failed else None,
            artifacts=artifacts,
            secrets=run_secrets,
        )

        # Fold the completed work into the project's living memory (background,
        # non-blocking — it makes its own cheap Claude call).
        if project_id and not failed:
            # Both run Claude as the task's owner (skipped if they can't).
            asyncio.create_task(memory.update_after_task(task_id, task_owner))
            # Security review → extract structured findings into the tracker.
            asyncio.create_task(security.extract_findings(task_id, task_owner))
            # Suggested decisions and "maybe out of date" flags from the commits it made.
            job = asyncio.create_task(after_run.after_task(task_id, task_owner, emit=self._emit_offline_for(task_id)))
            _AFTER_JOBS.add(job)
            job.add_done_callback(_AFTER_JOBS.discard)

        # Notify if this run came from a schedule (honors its notify policy).
        asyncio.create_task(notifications.notify_task_finished(task_id))

    # ---- resume: head at start, heartbeat, handoff ---------------------------

    def _recovery_block(self, task: Task) -> str | None:
        """The rendered recovery record of a step whose recovery is pending;
        None otherwise. (``external`` was stored with the record by recover.)"""
        if not prompting.recovering(task):
            return None
        return recovery.render_record(task.recovery, external=bool(task.recovery.get("external")))

    @staticmethod
    async def _record_spawn(task_id: str, pid: int) -> None:
        """The claude process group and its start time, so a recovery can stop
        a surviving copy (and only that process: the start time must match)."""
        try:
            start = await asyncio.to_thread(recovery.proc_start, pid)
            async with SessionLocal() as s:
                t = await s.get(Task, task_id)
                if t is not None:
                    t.run_pgid, t.run_proc_start = pid, start
                    await s.commit()
        except Exception as e:  # noqa: BLE001 - bookkeeping never stops a run
            log.warning("recovery: spawn bookkeeping failed for %s: %s", task_id, e)

    # ---- crash recovery ----------------------------------------------------------

    async def _emit_offline(self, task_id: str, etype: str, payload: dict) -> None:
        """An event of a task with no live run: the next seq, redacted by
        token shapes (no run secrets exist here), stored and published."""
        payload = redact_obj(payload, [])
        async with SessionLocal() as s:
            seq = ((await s.execute(select(func.max(TaskEvent.seq)).where(TaskEvent.task_id == task_id))
                    ).scalar() or 0) + 1
            s.add(TaskEvent(task_id=task_id, seq=seq, type=etype, payload=payload))
            await s.commit()
        await broker.publish(task_id, {"seq": seq, "type": etype, "payload": payload})

    async def emit_offline(self, task_id: str, etype: str, payload: dict) -> None:
        """Public: an event for a task with no live run (the workflow runner uses it)."""
        await self._emit_offline(task_id, etype, payload)

    def _emit_offline_for(self, task_id: str):
        async def emit(etype: str, payload: dict) -> None:
            await self._emit_offline(task_id, etype, payload)

        return emit

    async def recover(self, task_id: str, why: str) -> str:
        """A RUNNING step whose run is gone (server restart, lost worker):
        stop a surviving claude group (start time verified), record what was
        in flight from the raw spool BEFORE the spool is ingested and wiped,
        snapshot the handoff and queue the step again to resume its own
        session with the record. After MAX_RECOVERIES the step fails. A step
        of a held run (a person paused it) becomes ``paused`` instead, never
        counted (cancelled meanwhile: it ends ``"cancelled"``). ``"requeued"``, ``"paused"``, ``"cancelled"``,
        ``"failed"`` or ``"skipped"`` (not RUNNING, held by a live run, or already being recovered)."""
        if task_id in self._active or task_id in self._recovering:
            return "skipped"
        self._recovering.add(task_id)
        try:
            return await self._recover(task_id, why)
        finally:
            self._recovering.discard(task_id)

    @staticmethod
    def _resume_before(t: Task):
        """The resume id the step had before its first recovery or pause (a person's Retry puts it back);
        only recovery and pause change a step's resume id, so an earlier record's value stays the original."""
        prev = t.recovery
        return prev["resume_before"] if isinstance(prev, dict) and "resume_before" in prev else t.resume_session_id

    async def _cut_record(self, task_id: str, why: str, *, spool_raw=None, emit=None) -> tuple[dict, bool]:
        """The record of a run cut off now (recover's steps 2-4): the events and the raw spool (read here
        unless the caller read it before an ingest), carried over from an earlier record; then the spool's
        guard records become events and the task dir goes. ``(record, external)``."""
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            prev_record = t.recovery if t is not None else None
            workspace = (t.workspace_dir if t is not None else None) or str(settings.workspaces_dir / task_id)
            pid = await effective_project_id(s, t) if t is not None else None
            proj = await s.get(Project, pid) if pid else None
            external = proj is not None and (proj.trust == "external" or bool(proj.quarantine))
            project_dir = proj.directory if proj is not None else None
            rows = (await s.execute(select(TaskEvent).where(TaskEvent.task_id == task_id)
                                    .order_by(TaskEvent.seq.desc()).limit(handoff.EVENTS_SCAN_MAX))).scalars().all()
            evs = [{"type": e.type, "payload": e.payload or {}, "created_at": e.created_at} for e in reversed(rows)]
        # 2. the raw spool, before anything wipes it
        if spool_raw is None:
            spool_raw = guard_runtime.read_spool_raw(task_id)
        # 3. the record
        saved = await handoff.stored(task_id)
        record = recovery.build_record(None, evs, spool_raw, workspace, saved.saved_at if saved else None, _now(),
                                       why=why, project_dir=project_dir)
        record = recovery.carry_over(record, prev_record)
        # 4. the spool's guard records as events, its once grants spent, the task dir removed
        await self._ingest_guard_spool(task_id, emit or self._emit_offline_for(task_id))
        return record, external

    @staticmethod
    def _spent_before(rec) -> float:
        """What a step's paused segments cost (the paused record's ``spent_before``); 0 when none."""
        try:
            v = float(rec.get("spent_before") or 0) if isinstance(rec, dict) else 0.0
        except (TypeError, ValueError):
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    @classmethod
    def _fold_spent(cls, t: Task, extra: float | None = None) -> float:
        """At a step's end: its paused segments' cost (plus ``extra``, a segment not recorded yet) goes into
        total_cost_usd, once (the record's ``spent_before`` becomes 0). Returns what was added."""
        spent = cls._spent_before(t.recovery) + (extra if extra and math.isfinite(extra) and extra > 0 else 0.0)
        if isinstance(t.recovery, dict) and "spent_before" in t.recovery:
            t.recovery = {**t.recovery, "spent_before": 0.0}
        if spent > 0:
            t.total_cost_usd = (t.total_cost_usd or 0.0) + spent
        return spent

    @staticmethod
    async def _usage_row_paused_cost(s, task_id: str, paused_cost: float) -> None:
        """A step ending cancelled after a pause: its usage row's cost becomes what its segments cost (a plain
        assignment: the row's last estimate is one of those segments, already counted in it). Nothing when it
        had no paused cost. The caller commits."""
        if not paused_cost:
            return
        row = await s.get(TaskUsage, task_id)
        if row is not None:
            row.est_cost_usd = paused_cost
            row.updated_at = _now()

    @staticmethod
    async def _usage_est(task_id: str) -> float:
        """The step's stored running estimate (TaskUsage.est_cost_usd); 0 when none. Never raises."""
        try:
            async with SessionLocal() as s:
                row = await s.get(TaskUsage, task_id)
                v = float(row.est_cost_usd or 0) if row is not None else 0.0
        except Exception:  # noqa: BLE001
            return 0.0
        return v if math.isfinite(v) and v > 0 else 0.0

    @staticmethod
    def _park_row(t: Task, record: dict, external: bool, resume_before, session_id,
                  spent_before: float = 0.0) -> None:
        """A paused step's row: the paused record (pending), its own session to continue; no recovery count,
        no attempt. ``spent_before``: what its segments so far cost (counted at its end and by the run)."""
        t.recovery = {**record, "paused": True, "pending": True, "external": external,
                      "resume_before": resume_before, "spent_before": spent_before}
        t.run_pgid = t.run_proc_start = t.heartbeat_at = None
        if session_id:
            t.resume_session_id = session_id
        t.status = Status.PAUSED

    async def _stop_for_pause(self, task_id: str, emit, exit_code, secrets, *, spool_raw=None) -> None:
        """A run a person's pause stopped: `paused` with a paused record, never failed or retried (no
        _finish). Its partial usage is kept; its token revoked; where the thread stands is snapshot.
        ``exit_code`` (the signal's) is not stored: the step did not end."""
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            resume_before = self._resume_before(t) if t is not None else None
        record, external = await self._cut_record(task_id, PAUSE_WHY, spool_raw=spool_raw, emit=emit)
        await self._ingest_usage_spool(task_id, emit)
        tracker = self._usage.pop(task_id, None)
        if tracker is not None:
            await self._persist_usage(task_id, tracker)  # the partial cost stays
            segment = tracker.est_cost_usd or 0.0
        else:
            segment = await self._usage_est(task_id)
        async with SessionLocal() as s:
            await auth.revoke_task_tokens(s, task_id)
            await s.commit()
        try:
            await handoff.snapshot(task_id, "paused", secrets=secrets)
        except Exception as e:  # noqa: BLE001
            log.warning("handoff: paused snapshot failed for %s: %s", task_id, e)
        cancelled = False
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is not None and task_id in self._cancelled:
                # Cancel landed while this wind-down was at work (no process left to stop): it ends here
                cancelled = True
                await self._end_cancelled_queued(s, t, folded=self._fold_spent(t, segment))
            elif t is not None:
                self._park_row(t, record, external, resume_before, t.session_id,
                               spent_before=self._spent_before(t.recovery) + segment)
                await s.commit()
        if not cancelled:
            cancelled = await self._end_if_cancelled_paused(task_id)
        if not cancelled:
            await emit("paused", {"at": record["at"], "why": PAUSE_WHY, "in_flight": len(record["in_flight"])})
        self._usage_spool.pop(task_id, None)
        self._run_ctx.pop(task_id, None)
        self._run_edits.pop(task_id, None)
        self._pausing.discard(task_id)

    async def _end_if_cancelled_paused(self, task_id: str) -> bool:
        """Cancel landed while a paused row was being committed (its read saw the row still `running`, so it
        ended nothing and only its mark is left): the row ends cancelled now, only while it is `paused`.
        True when it was ended here."""
        if task_id not in self._cancelled:
            return False
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            # the mark checked again after the read: whoever drops it first ends the row (cancel() too)
            if t is None or t.status != Status.PAUSED or task_id not in self._cancelled:
                return False
            self._pausing.discard(task_id)
            return await self._end_cancelled_queued(s, t, only_from=Status.PAUSED)

    async def _park_if_paused(self, task_id: str) -> bool:
        """On pickup: a paused step, one a person is pausing, or a step of a held run stays (or becomes)
        `paused` and does not run. True when parked."""
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is None:
                return False
            if t.status in Status.TERMINAL:
                # a stale queue entry of a step that already ended (e.g. paused while queued, then cancelled:
                # cancel ends a paused row at once) never runs it again
                self._pausing.discard(task_id)
                return True
            if t.status != Status.PAUSED:
                if t.status != Status.QUEUED or not (task_id in self._pausing or await task_run_held(s, t)):
                    return False
                t.status = Status.PAUSED
                await s.commit()
        self._pausing.discard(task_id)
        return True

    async def _note_paused_fresh(self, t: Task, fresh_reason: str | None) -> None:
        """C1: a paused step that cannot continue its own session starts a new conversation; the run's log
        says so (the reason under Details). Never raises."""
        rec = t.recovery
        if not (isinstance(rec, dict) and rec.get("paused") and rec.get("pending")
                and t.workflow_run_id and self.run_note is not None):
            return
        try:
            await self.run_note(t.workflow_run_id, f"{t.title}: started a new conversation",
                                fresh_reason or NO_SESSION_NOTE)
        except Exception:  # noqa: BLE001 - a log line never stops a step
            log.warning("pause: run note failed for %s", t.id, exc_info=True)

    async def _recover(self, task_id: str, why: str) -> str:
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is None or t.status != Status.RUNNING:
                return "skipped"
            pgid, start, recoveries = t.run_pgid, t.run_proc_start, t.recoveries or 0
            resume_before = self._resume_before(t)
            session_id, priority, created_at = t.session_id, t.priority, t.created_at
        # 1. a surviving claude group: SIGKILL, only when its start time still matches
        orphan_killed = await asyncio.to_thread(recovery.kill_orphan, pgid, start)
        # 2.-4. the record (raw spool read before the ingest wipes it)
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            held = t is not None and await task_run_held(s, t)
        segment = await self._usage_est(task_id) if held else 0.0  # the cut-off segment's last estimate
        record, external = await self._cut_record(task_id, PAUSE_WHY if held else why)
        gave_up = not held and recoveries >= recovery.MAX_RECOVERIES
        if not gave_up:
            # 5. where the thread stands
            try:
                await handoff.snapshot(task_id, "paused" if held else "recovered", secrets=[])
            except Exception as e:  # noqa: BLE001
                log.warning("handoff: recovered snapshot failed for %s: %s", task_id, e)
        # 6.-7. the record, the count, its own session; queued again (a held run's step: paused, not counted)
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is None or t.status != Status.RUNNING:
                return "skipped"
            if held and task_id in self._cancelled:  # cancelled while this recovery was at work
                await self._end_cancelled_queued(s, t, folded=self._fold_spent(t, segment))
                return "cancelled"
            if held:
                self._park_row(t, record, external, resume_before, session_id,
                               spent_before=self._spent_before(t.recovery) + segment)
                await s.commit()
            else:
                spent = self._spent_before(t.recovery)  # a resumed step's paused cost stays with it
                t.recovery = {**record, "external": external, "pending": not gave_up, "resume_before": resume_before,
                              **({"spent_before": spent} if spent else {})}
                t.run_pgid = t.run_proc_start = t.heartbeat_at = None
                if not gave_up:
                    t.recoveries = recoveries + 1
                    if session_id:
                        t.resume_session_id = session_id
                    t.status = Status.QUEUED
                await s.commit()
        if held and await self._end_if_cancelled_paused(task_id):
            return "cancelled"
        if held:
            try:
                await self._emit_offline(task_id, "paused", {"at": record["at"], "why": PAUSE_WHY,
                                                             "in_flight": len(record["in_flight"])})
            except Exception:  # noqa: BLE001
                log.exception("recovery: paused event for %s failed", task_id)
            return "paused"
        # 8. the recovery event (before the enqueue: the next run's seq follows it)
        try:
            await self._emit_offline(task_id, "recovery", {
                "why": record["why"], "at": record["at"], "in_flight": len(record["in_flight"]),
                "orphan_killed": orphan_killed, "recoveries": recoveries if gave_up else recoveries + 1,
                "gave_up": gave_up})
        except Exception:  # noqa: BLE001 - the finish / requeue below must always run
            log.exception("recovery: event for %s failed", task_id)
        if gave_up:
            await self._finish(task_id, Status.FAILED, error=recovery.GAVE_UP_ERROR.format(n=recoveries + 1),
                               secrets=[])
            return "failed"
        await self._enqueue(task_id, priority, created_at)
        return "requeued"

    async def _sweep_once(self) -> None:
        """RUNNING rows no live run holds whose heartbeat (else start) is
        older than STALE_SECONDS: the run lost its worker."""
        cutoff = _now() - timedelta(seconds=recovery.STALE_SECONDS)
        async with SessionLocal() as s:
            rows = (await s.execute(select(Task.id, Task.heartbeat_at, Task.started_at)
                                    .where(Task.status == Status.RUNNING))).all()
        for tid, beat, started in rows:
            if tid in self._active:
                continue
            # the newer of the two: a leftover heartbeat of an earlier run never outranks a fresh start
            last = max((x for x in (recovery.aware(beat), recovery.aware(started)) if x is not None), default=None)
            if last is not None and last > cutoff:
                continue
            try:
                await self.recover(tid, "lost its worker")
            except Exception:  # noqa: BLE001 - the next sweep tries again
                log.exception("recovery: sweep of %s failed", tid)

    async def _sweep_loop(self) -> None:
        while True:
            await asyncio.sleep(settings.recovery_sweep_seconds or recovery.SWEEP_SECONDS)
            try:
                await self._sweep_once()
            except Exception:  # noqa: BLE001 - the loop never dies
                log.exception("recovery: sweep failed")

    async def _spawn_handoff(self, task_id: str, workspace: Path, secrets: list[str]) -> str | None:
        """Record head_at_start, return the run's outside-commit base (the
        stored handoff's head, else head_at_start) and write handoff.md from
        the stored handoff. Never raises (None: no base)."""
        since = None
        try:
            f = await asyncio.to_thread(gitfacts.facts, workspace, gitfacts.Budget())
            async with SessionLocal() as s:
                t = await s.get(Task, task_id)
                if t is not None:
                    t.head_at_start = f.head
                    await s.commit()
            since = await handoff.boundary(task_id)
            self._run_since[task_id] = since
            row = await handoff.stored(task_id)
            if row is not None and row.text:
                handoff.write_file(task_id, row.text, secrets)
        except Exception as e:  # noqa: BLE001 - resume bookkeeping never stops a run
            log.warning("handoff: spawn bookkeeping failed for %s: %s", task_id, e)
        return since

    async def _heartbeat_loop(self, task_id: str, ctx) -> None:
        """Every HEARTBEAT_SECONDS: Task.heartbeat_at = now; when new events
        arrived and HANDOFF_EVERY_SECONDS passed since the last snapshot, a
        ``working`` snapshot and a fresh handoff.md. Never raises."""
        snapped, last = ctx["run"]["events"], time.monotonic()
        while True:
            await asyncio.sleep(handoff.HEARTBEAT_SECONDS)
            try:
                async with SessionLocal() as s:
                    t = await s.get(Task, task_id)
                    if t is not None:
                        t.heartbeat_at = _now()
                        await s.commit()
            except Exception as e:  # noqa: BLE001
                log.warning("heartbeat: %s: %s", task_id, e)
            # a fresh ts through a long quiet tool call (still <= 1 write / 2 s)
            if ctx.get("usage") is not None and (
                    ctx.get("usage_written") is None
                    or time.monotonic() - ctx["usage_written"] >= self.USAGE_FILE_EVERY):
                ctx["usage_written"] = time.monotonic()
                self._write_usage_json(ctx)
            if ctx.get("guard"):
                await self._ingest_usage_spool(task_id, ctx["guard"]["emit"])  # bands and injected, live
            try:
                n = ctx["run"]["events"]
                if n != snapped and time.monotonic() - last >= handoff.HANDOFF_EVERY_SECONDS:
                    snapped, last = n, time.monotonic()
                    row = await handoff.snapshot(task_id, "working", secrets=ctx["secrets"], since=ctx["since"])
                    if row is not None:
                        handoff.write_file(task_id, row.text, ctx["secrets"])
            except Exception as e:  # noqa: BLE001
                log.warning("handoff: working snapshot failed for %s: %s", task_id, e)

    @staticmethod
    def _finish_reason(status: str, error: str | None) -> str:
        if status == Status.CANCELLED or error == "Task exceeded time limit":
            return "cut off"
        return "run ended"

    # ---- co-guard ----------------------------------------------------------

    GUARD_REPORT_CAP = 500  # live /guard/report events per run (the spool still has the rest)

    _GUARD_KEYS = (
        "event", "decision", "rule_ids", "grant_ids", "tool", "summary", "reason", "status", "request_id",
        "tool_use_id", "agent_id", "agent_type", "source", "ts",
        "hook_event", "error",  # guard_error records (a hook other than PreToolUse failed)
        "background", "what",  # Stop: background tasks still running; seen: what the call was
    )

    async def _prepare_guard(self, task_id, guard_project, workspace, sub_env, mcp, emit, owner_id=None):
        """Write the task's policy (0600) into a fresh CO_TASK_DIR, add the
        guard env and return (plugin dir, --setting-sources value or None,
        policy_inputs.PolicyInputs); (None, None, None) when the task must not
        start (it is then finished). The Phase 2 keys come from
        ``policy_inputs.gather``; what it skipped is logged as ``guard``
        events."""
        for k in guard_runtime.HOOK_DISABLING_ENV:  # bare/safe mode would skip plugin hooks
            sub_env.pop(k, None)
        root = guard_runtime.plugin_root()
        try:
            # cheap when unchanged; repairs a tampered or missing plugin (no pruning:
            # running tasks may still use an older version)
            await asyncio.to_thread(ensure_plugin, root, False)
            api_base = guard_runtime.guard_api_base()
            if settings.guard_verify_api and not await asyncio.to_thread(guard_runtime.verify_api_base, api_base):
                raise guard_runtime.GuardConfigError(
                    f"co-guard approval address not verified ({api_base} did not prove it is this server)")
            # once grants a previous attempt used (its spool is about to be wiped) stay spent
            await self._spend_spool_grants(task_id, strict=True)
            inputs = await self._gather_policy(task_id, guard_project, owner_id, mcp)
        except Exception as e:  # noqa: BLE001 - no policy, no task (fail closed)
            msg = f"co-guard could not be set up; task not started: {e}"
            await emit("error", {"message": msg})
            await self._finish(task_id, Status.FAILED, error=msg)
            return None, None, None
        config_dir = sub_env.get("CLAUDE_CONFIG_DIR")
        blockers = guard_runtime.hook_blockers(workspace, config_dir)
        if blockers["user"]:
            msg = "co-guard: the user's Claude settings switch hooks off (disableAllHooks); task not started"
            await emit("error", {"message": msg})
            await self._finish(task_id, Status.FAILED, error=msg)
            return None, None, None
        for ev in inputs.events:
            await emit("guard", ev)
        tdir = guard_runtime.make_task_dir(task_id)
        policy = guard_runtime.build_policy(
            task_id=task_id,
            project=guard_project,
            workspace=workspace,
            cwd=workspace,
            claude_config_dir=config_dir,
            mcp_tools=(mcp or {}).get("tool_policies"),
            extra=inputs.policy,
        )
        if inputs.brief_layers:  # phase 4c: no scope, no task (fail closed like the rest of the setup)
            try:
                brief_event = brief_scope.apply(policy, inputs.brief_layers)
            except Exception as e:  # noqa: BLE001
                msg = f"co-guard could not be set up; task not started: the brief's scope: {e}"
                await emit("error", {"message": msg})
                await self._finish(task_id, Status.FAILED, error=msg)
                return None, None, None
            await emit("guard", brief_event)
        policy_file = guard_runtime.write_policy(task_id, policy)
        sub_env.update(
            {
                "CO_TASK_ID": task_id,
                "CO_API_BASE": api_base,
                "CO_POLICY_FILE": str(policy_file.resolve()),
                "CO_TASK_DIR": str(tdir.resolve()),
            }
        )
        sources = None
        if blockers["project"]:
            # Claude Code ORs disableAllHooks over its sources: a flag setting
            # cannot undo the repo's. Drop project/local settings for this run.
            sources = "user"
            await emit(
                "guard",
                {
                    "event": "settings_override",
                    "reason": "project settings switch hooks off; project and local settings "
                    "(incl. the repo's CLAUDE.md) are not loaded for this run",
                    "files": blockers["project"],
                },
            )
        return str(root.resolve()), sources, inputs

    @staticmethod
    async def _gather_policy(task_id, guard_project, owner_id, mcp):
        async with SessionLocal() as s:
            task = await s.get(Task, task_id)
            proj = await s.get(Project, guard_project.id) if guard_project is not None else None
            return await policy_inputs.gather(s, task=task, project=proj, owner_id=owner_id, mcp=mcp)

    # Ruling R21: co-guard's hook appends {"event":"PreToolUse","tool_use_id":..,
    # "seen":true} to the spool BEFORE it evaluates a call. Every tool_result in
    # the stream (main thread or subagent) must have its tool_use id in the
    # spool: a successful result without one means the call ran unchecked, so
    # the task is killed; an is_error result without one (schema/validation
    # rejections never reach hooks) is only logged. A call with no result and
    # no spool record after the grace window is killed too. Hook stream events
    # carry no tool_use id or plugin name (phase 1 spike), so they are not used.
    # Limit (same OS user, like R18): the spool proves the hook ran only while
    # hooks are on - once they are off, an agent could append forged `seen`
    # lines itself (CO_TASK_DIR is protected only by the hooks).

    async def _guard_violation(self, ctx, reason: str) -> None:
        g = ctx.get("guard")
        if not g or g["violation"]:
            return
        g["violation"] = reason
        await g["emit"]("guard", {"event": "watchdog", "decision": "killed", "reason": reason})
        self._signal_group(g["proc"], signal.SIGKILL)  # claude and every tool it started

    @staticmethod
    def _spool_new_lines(path, state: dict) -> list[dict]:
        """The spool's complete lines after ``state["offset"]`` (advanced past them; a half-written last
        line waits for its newline), as dicts."""
        try:
            with open(path, "rb") as f:
                f.seek(state["offset"])
                data = f.read()
        except OSError:
            return []
        end = data.rfind(b"\n")
        if end < 0:
            return []
        state["offset"] += end + 1
        out = []
        for line in data[: end + 1].splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if isinstance(rec, dict):
                out.append(rec)
        return out

    @classmethod
    def _guard_read_spool(cls, g) -> None:
        """Read the spool's new complete lines; collect the ids co-guard saw."""
        for rec in cls._spool_new_lines(g["spool"], g):
            if rec.get("seen") is True and rec.get("tool_use_id"):
                g["seen"].add(str(rec["tool_use_id"]))

    def _guard_checked(self, g, tid: str) -> bool:
        if tid not in g["seen"]:
            self._guard_read_spool(g)
        return tid in g["seen"]

    # Ruling R24: calls that cannot run in parallel run one at a time, and their
    # hook (so the `seen` record) starts only when they start. A lane is one
    # assistant message (message.id) in one thread (parent_tool_use_id); a call's
    # grace timer starts only once every EARLIER call in its lane has a result.
    # The tool_result check stays definitive.

    @staticmethod
    def _guard_earlier_open(g, tid: str) -> bool:
        c = g["calls"].get(tid)
        lane = g["lanes"].get(c["lane"], []) if c else []
        return any(t not in g["done"] for t in lane[: lane.index(tid)]) if tid in lane else False

    @staticmethod
    def _guard_start_next(g, lane_key) -> None:
        for t in g["lanes"].get(lane_key, []):
            if t in g["done"]:
                continue
            c = g["calls"].get(t)
            if c is not None and c["start"] is None:
                c["start"] = time.monotonic()
            return  # only the first unfinished call can be running now

    async def _guard_watch(self, ctx) -> None:
        g = ctx["guard"]
        while not g["violation"]:
            await asyncio.sleep(min(1.0, settings.guard_hook_grace_seconds / 2))
            now = time.monotonic()
            for tid, c in list(g["calls"].items()):
                if c["start"] is None or c["checked"] or now - c["start"] <= settings.guard_hook_grace_seconds:
                    continue
                if self._guard_checked(g, tid):
                    c["checked"] = True  # seen; may be running long or waiting for a person
                    continue
                if self._guard_earlier_open(g, tid):
                    continue  # still waiting its turn
                await self._guard_violation(ctx, f"no co-guard check for {c['name']} call {tid}")
                return

    async def _guard_on_event(self, obj: dict, ctx) -> None:
        g = ctx.get("guard")
        if not g:
            return
        etype = obj.get("type")
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        content = msg.get("content")
        blocks = [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []
        if etype == "assistant":
            for block in blocks:
                if block.get("type") == "tool_use" and block.get("id"):
                    tid = str(block["id"])
                    key = (str(msg.get("id") or tid), str(obj.get("parent_tool_use_id") or ""))
                    g["lanes"].setdefault(key, []).append(tid)
                    g["calls"][tid] = {"name": str(block.get("name") or ""), "lane": key, "start": None,
                                       "checked": tid in g["seen"]}
                    if not self._guard_earlier_open(g, tid):
                        g["calls"][tid]["start"] = time.monotonic()
        elif etype == "user":
            for block in blocks:
                if block.get("type") != "tool_result":
                    continue
                tid = str(block.get("tool_use_id") or "")
                g["done"].add(tid)
                c = g["calls"].pop(tid, None)
                name = c["name"] if c else "a tool"
                if c is not None:
                    self._guard_start_next(g, c["lane"])
                if self._guard_checked(g, tid):
                    continue
                if block.get("is_error"):
                    await g["emit"]("guard", {"event": "unchecked_error", "tool_use_id": tid, "tool": name,
                                              "reason": "a call rejected before hooks ran (not executed)"})
                else:
                    await self._guard_violation(ctx, f"{name} call {tid} ran without a co-guard check")

    @classmethod
    def guard_payload(cls, rec: dict, secrets: list[str] | None = None) -> dict:
        """A hook record (spool line or /guard/report body) -> the `guard`
        event payload: known keys only, redacted FIRST (so no partial secret
        survives a cut, and both sources key alike), then bounded."""
        payload = redact_obj({k: rec[k] for k in cls._GUARD_KEYS if k in rec}, secrets or [])
        if isinstance(payload.get("summary"), str):  # phase 7e: a stored summary keeps no URL query
            payload["summary"] = strip_query(payload["summary"])
        for k, v in list(payload.items()):
            if k in ("rule_ids", "grant_ids"):
                payload[k] = [str(x)[:64] for x in v][:guard_grants.MAX_GRANT_IDS] if isinstance(v, list) else []
            elif k == "background":
                payload[k] = [{"id": str(b["id"])[:200], "what": str(b.get("what") or "")[:200]}
                              for b in v if isinstance(b, dict) and b.get("id") is not None
                              ][:guard_co_hook.BACKGROUND_MAX] if isinstance(v, list) else []
            elif isinstance(v, str):
                payload[k] = v[:2000]
            elif not isinstance(v, (int, float, bool)) and v is not None:
                payload[k] = str(v)[:2000]
        return payload

    @staticmethod
    def _guard_key(payload: dict) -> str:
        # The hook posts the record it spools, minus the spool's ts. An
        # "approved" record is reported with the stored request's fields (the
        # server never trusts the caller's), so it is keyed by its request id:
        # one approval answers exactly one call.
        if payload.get("decision") == "approved" and payload.get("request_id"):
            return json.dumps({"approved": payload["request_id"], "event": payload.get("event")})
        # A null and a missing key are the same record (the spool keeps agent_id: null).
        return json.dumps({k: v for k, v in payload.items() if k != "ts" and v is not None}, sort_keys=True,
                          default=str)

    async def report_guard(self, task_id: str, rec: dict) -> bool:
        """POST /guard/report: emit the hook's record now as a `guard` event of
        the live run. False (dropped) when the task has no live run here; the
        spool still carries the record for a run that is ending."""
        live = self._guard_live.get(task_id)
        if live is None:
            return False
        payload = self.guard_payload(rec, self._run_secrets.get(task_id))
        if not payload or sum(live["reported"].values()) >= self.GUARD_REPORT_CAP:
            return False
        live["reported"][self._guard_key(payload)] += 1
        await live["emit"]("guard", payload)
        return True

    async def _ingest_guard_spool(self, task_id: str, emit) -> None:
        """The hook's spool -> `guard` events (emit redacts), then drop the task
        dir. Records already reported live (POST /guard/report) are skipped."""
        live = self._guard_live.get(task_id)
        reported = live["reported"] if live else Counter()
        try:
            await self._ingest_usage_spool(task_id, emit)  # bands + injected, before the spool goes
            await self._spend_spool_grants(task_id)  # every granted line, durably (retries wipe the spool)
            outputs = None  # (links of the task's `output` events, its folders), read once on the first Output line
            for rec in guard_runtime.read_spool(task_id):
                if rec.get("seen") is True:
                    continue  # watchdog bookkeeping, not an event
                if rec.get("event") == "Output":  # phase 6c: published outside the project, never a guard event
                    if outputs is None:
                        outputs = (await self._output_links(task_id), await self._output_roots(task_id))
                    await self._ingest_output(task_id, rec, *outputs, emit)
                    continue
                payload = self.guard_payload(rec, self._run_secrets.get(task_id))
                if not payload:
                    continue
                key = self._guard_key(payload)  # same form as report_guard's
                if reported[key] > 0:
                    reported[key] -= 1
                    continue
                if payload.get("decision") == "granted":
                    await self._count_grant_use(task_id, payload.get("grant_ids"))
                await emit("guard", payload)
        finally:
            guard_runtime.remove_task_dir(task_id)

    @staticmethod
    async def _output_links(task_id: str) -> set:
        """The links of the task's stored `output` events (every step of the task counts)."""
        async with SessionLocal() as s:
            rows = await s.execute(select(TaskEvent.payload).where(TaskEvent.task_id == task_id,
                                                                   TaskEvent.type == guard_runtime.OUTPUT_EVENT))
            return {p["link"] for p in rows.scalars() if isinstance(p, dict) and isinstance(p.get("link"), str)}

    @staticmethod
    async def _output_roots(task_id: str) -> list[str]:
        """The folders a kept copy may be in: the task's project folder (when it has one) and its workspace."""
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is None:
                return []
            proj = await s.get(Project, t.project_id) if t.project_id else None
            roots = [getattr(proj, "directory", None), t.workspace_dir or str(settings.workspaces_dir / task_id)]
        return [str(r) for r in roots if r]

    async def _ingest_output(self, task_id: str, rec: dict, links: set, roots: list[str], emit) -> None:
        """One ``Output`` spool line -> an `output` event, checked again (``output_payload``, which also checks
        the kept copy on disk): at most OUTPUTS_MAX per task, each link once, never a link a run secret would
        change. Malformed -> ignored."""
        payload = guard_runtime.output_payload(rec, roots)
        if payload is None or len(links) >= guard_co_hook.OUTPUTS_MAX or payload["link"] in links:
            return
        if redact_obj(payload, self._run_secrets.get(task_id) or []) != payload:
            return
        links.add(payload["link"])
        await emit(guard_runtime.OUTPUT_EVENT, payload)

    @staticmethod
    async def _spend_spool_grants(task_id: str, strict: bool = False) -> None:
        """Spend the once grants the spool's granted lines used. ``strict``
        (before a run): a failure stops the task (fail closed)."""
        try:
            async with SessionLocal() as s:
                await guard_grants.mark_spool_used(s, task_id)
        except Exception:  # noqa: BLE001 - never blocks a finish
            if strict:
                raise

    @staticmethod
    async def _count_grant_use(task_id: str, grant_ids) -> None:
        """An unreported granted record: one more use of each grant it names."""
        try:
            async with SessionLocal() as s:
                task = await s.get(Task, task_id)
                grants = await guard_grants.valid_use(s, task, grant_ids) if task is not None else None
                if grants:
                    await guard_grants.record_use(s, grants, count=True)
                    await s.commit()
        except Exception:  # noqa: BLE001
            pass

    async def _consume_stdout(self, proc, emit, result, ctx) -> None:
        # Read raw chunks and split on newlines ourselves. A single stream-json
        # line can be enormous (big PR diffs / tool results); asyncio's readline
        # caps line length and raises "Separator is not found" past the limit, so
        # we avoid readline entirely — chunked reads have no per-line limit.
        assert proc.stdout is not None
        buf = b""
        while True:
            chunk = await proc.stdout.read(65536)
            if not chunk:
                break
            buf += chunk
            while True:
                nl = buf.find(b"\n")
                if nl == -1:
                    break
                raw, buf = buf[:nl], buf[nl + 1:]
                await self._process_stdout_line(raw, emit, result, ctx)
        if buf:
            await self._process_stdout_line(buf, emit, result, ctx)

    async def _process_stdout_line(self, raw: bytes, emit, result, ctx) -> None:
        line = raw.decode(errors="replace").strip()
        if not line:
            return
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            # Redact before the cut, so no secret prefix survives it.
            await emit("log", {"text": redact(line, ctx.get("secrets") or [])[:2000]})
            return
        await self._handle_stream_event(obj, emit, result, ctx)

    _HELPER_TOOLS = ("Agent", "Task")

    @classmethod
    def _helper_tier_on_call(cls, use: dict, ctx) -> None:
        """A main-thread helper call (phase 7e, F102): its ``model`` input named as an org tier goes on the
        tool_use event (``tier``); without one, the helper's first message names it (a ``subagent_start``
        event). Unknown -> no tier."""
        if use.get("parent") or use.get("name") not in cls._HELPER_TOOLS or not use.get("id"):
            return
        inp = use.get("input") if isinstance(use.get("input"), dict) else {}
        tier = org_tier_map.tier_of(inp.get("model"), ctx.get("tiers") or org_tier_map.DEFAULT_TIERS)
        if tier:
            use["tier"] = tier
        elif "helper_tier_wait" in ctx:
            ctx["helper_tier_wait"].add(str(use["id"]))

    @staticmethod
    async def _helper_tier_from_message(obj: dict, emit, ctx) -> None:
        wait = ctx.get("helper_tier_wait")
        parent = obj.get("parent_tool_use_id")
        if not wait or not parent or str(parent) not in wait:
            return
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
        model = msg.get("model")
        if not isinstance(model, str) or not model or model == "<synthetic>":
            return  # Claude Code's own error text is not the helper's model
        wait.discard(str(parent))
        tier = org_tier_map.tier_of(model, ctx.get("tiers") or org_tier_map.DEFAULT_TIERS)
        if tier:
            await emit("subagent_start", {"tool_use_id": str(parent), "tier": tier, "model": model[:64]})

    async def _handle_stream_event(self, obj: dict, emit, result, ctx) -> None:
        await self._guard_on_event(obj, ctx)
        etype = obj.get("type")
        if etype == "rate_limit_event":
            await self._on_rate_limit(obj.get("rate_limit_info"), emit, ctx)
        elif etype == "system":
            if str(obj.get("subtype") or "").startswith("hook_"):
                return  # hook activity: co-guard's records come from its spool / live report
            sid = obj.get("session_id")
            payload = {"subtype": obj.get("subtype"), "session_id": sid}
            if obj.get("subtype") == "api_retry":  # every documented field (7c)
                for k in self.API_RETRY_FIELDS:
                    if k in obj:
                        payload[k] = obj[k]
                if obj.get("error") == "rate_limit" and ctx.get("plan") is not None:
                    ctx["plan"]["rate_limited"] = True
            await emit("system", payload)
            if sid:
                await self._store_session_id(ctx["task_id"], sid)
        elif etype == "assistant":
            if obj.get("error") == "rate_limit" and ctx.get("plan") is not None:
                ctx["plan"]["rate_limited"] = True
            usage = ctx.get("usage")
            if usage is not None:
                usage.on_assistant(obj)
            await self._helper_tier_from_message(obj, emit, ctx)
            actual = obj.get("message", {}).get("model")
            if actual and not ctx.get("model_stored"):
                ctx["model_stored"] = True
                await self._store_model_used(ctx["task_id"], actual)
            for block in obj.get("message", {}).get("content", []) or []:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and block.get("text"):
                    await emit("text_output", {"text": block["text"]})
                elif block.get("type") == "tool_use":
                    name = block.get("name")
                    if usage is not None and not obj.get("parent_tool_use_id") and block.get("id"):
                        usage.on_tool_use_main(str(block["id"]), str(name or ""), block.get("input") or {})
                    self._remember_test_call(ctx, name, block)
                    self._remember_edit(ctx, name, block, obj)
                    use = {"name": name, "input": block.get("input"), "id": block.get("id"),
                           "parent": obj.get("parent_tool_use_id") or None}
                    self._helper_tier_on_call(use, ctx)
                    await emit("tool_use", use)
                    if name and name.startswith("mcp__"):
                        await self._record_mcp_call(ctx, name, block.get("id"))
        elif etype == "user":
            content = obj.get("message", {}).get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result":
                        flat = _flatten(block.get("content"))
                        if ctx.get("usage") is not None:  # the original length, before _short cuts it
                            ctx["usage"].on_tool_result(str(block.get("tool_use_id") or ""), None, len(flat))
                        await emit(
                            "tool_result",
                            {"content": _short(flat, ctx.get("secrets") or []),
                             "tool_use_id": block.get("tool_use_id"),
                             "is_error": bool(block.get("is_error")),
                             "parent": obj.get("parent_tool_use_id") or None},
                        )
                        await self._emit_test_result(ctx, emit, block, flat)
                        if block.get("is_error"):
                            call_id = ctx["mcp_ids"].get(block.get("tool_use_id"))
                            if call_id is not None:
                                await self._mark_mcp_error(call_id)
        elif etype == "result":
            result["seen"] = True
            result["result_text"] = obj.get("result")
            result["num_turns"] = obj.get("num_turns")
            result["total_cost_usd"] = obj.get("total_cost_usd")
            result["duration_ms"] = obj.get("duration_ms")
            result["is_error"] = bool(obj.get("is_error"))
            result["api_error_status"] = obj.get("api_error_status")
            usage = obj.get("usage") or {}
            if ctx.get("usage") is not None:
                ctx["usage"].on_result(usage)  # the result's output total is authoritative
            # Count cache reads/creations as input so totals reflect real usage.
            result["input_tokens"] = (
                (usage.get("input_tokens") or 0)
                + (usage.get("cache_read_input_tokens") or 0)
                + (usage.get("cache_creation_input_tokens") or 0)
            ) or None
            result["output_tokens"] = usage.get("output_tokens")
        if etype in ("assistant", "user") and ctx.get("usage") is not None:
            await self._usage_tick(ctx)

    # ---- Claude plan limits (phase 7c) --------------------------------------------------

    API_RETRY_FIELDS = ("attempt", "max_retries", "retry_delay_ms", "error_status", "error")

    @staticmethod
    def _new_plan_ctx(owner) -> dict:
        """A run's plan-limit state: whose plan, its own run ref (confirmation by a second run), the reset
        times of its last rejected / allowed_warning events, the signals seen."""
        return {"owner": owner, "run_ref": uuid.uuid4().hex, "rejected": False, "rejected_reset": None,
                "warning_reset": None, "rate_limited": False, "last_status": None, "warned": False}

    async def _on_rate_limit(self, info, emit, ctx) -> None:
        """A ``rate_limit_event``: the owner's latest status is stored (latest wins) and the task gets a
        ``plan_limit`` event when the status changes within the run; ``allowed_warning`` adds the warning
        sentence once; ``rejected`` marks the run as at the limit."""
        plan = ctx.get("plan")
        if plan is None:
            plan = ctx["plan"] = self._new_plan_ctx(None)
        read = planlimits.reading(info)
        await planlimits.record(plan["owner"], read, ctx.get("task_id"), run_ref=plan.get("run_ref"))
        status, resets = read["status"], read["resets_at"]
        if status == planlimits.REJECTED:
            plan["rejected"] = True
            plan["rejected_reset"] = resets  # the last rejected event's reset time wins (M5)
        elif status == planlimits.WARNING and resets is not None:
            plan["warning_reset"] = resets
        if status == plan["last_status"]:
            return
        plan["last_status"] = status
        payload = {"status": status, "resets_at": resets.isoformat() if resets else None,
                   "utilization": read["utilization"], "raw": read["raw"],
                   "credential_owner": (plan["owner"] or {}).get("owner")}
        if status == planlimits.WARNING:
            if plan["warned"]:
                return
            plan["warned"] = True
            payload["warning"] = True
            payload["text"] = (planlimits.WARNING_TEXT.format(hhmm=planlimits.hhmm(resets)) if resets
                               else planlimits.WARNING_TEXT_NO_TIME)
        await emit(planlimits.EVENT, payload)

    @staticmethod
    def _plan_limit_hit(ctx, result: dict, stderr: str) -> str | None:
        """How surely the failed run hit the Claude plan limit: "strong" (a rejected rate_limit_event, or a
        plan-limit sentence in an error result), "weak" (an api_retry / assistant ``rate_limit`` error or
        the stderr rate-limit markers: the old backoff only), or None."""
        plan = ctx.get("plan") or {}
        if (plan.get("rejected") or planlimits.limit_text_in(stderr)
                or (result.get("is_error") and planlimits.limit_text_in(result.get("result_text")))):
            return "strong"
        if plan.get("rate_limited") or planlimits.stderr_says_limit(stderr):
            return "weak"
        return None

    async def _plan_record_hit(self, ctx, result: dict, stderr: str = ""):
        """A strong hit: the owner's row says ``rejected`` until the reset time of the run's last rejected
        event (else its last allowed_warning event; never an allowed one), confirmed by a limit sentence in
        the error result. No reset time from this run: the owner's row as stored. Returns the row."""
        plan = ctx.get("plan") or {}
        owner = plan.get("owner")
        resets = plan.get("rejected_reset") or plan.get("warning_reset")
        sentence = bool((result.get("is_error") and planlimits.limit_text_in(result.get("result_text")))
                        or planlimits.limit_text_in(stderr))
        if resets is not None and resets > _now():
            raw = None if plan.get("last_status") == planlimits.REJECTED else {"noticed_by": "run_end"}
            return await planlimits.record(owner, {"status": planlimits.REJECTED, "resets_at": resets,
                                                   "utilization": None, "raw": raw},
                                           ctx.get("task_id"), run_ref=plan.get("run_ref"), confirmed=sentence)
        try:
            async with SessionLocal() as s:
                return await planlimits.hold_for(s, owner)
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    async def _count_plan_hit(task_id: str, reset: bool = False) -> int:
        """Plan-limit hits in a row: +1 (or back to 0 when ``reset``); returns the new count."""
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            if t is None:
                return 0
            n = 0 if reset else (t.plan_requeues or 0) + 1
            if (t.plan_requeues or 0) != n:
                t.plan_requeues = n
                await s.commit()
            return n

    async def _stop_for_plan(self, task_id, emit, exit_code, result, artifacts, secrets) -> None:
        """The third plan-limit hit in a row: the task fails with the plain sentence."""
        text = planlimits.STOPPED_TEXT
        await emit("error", {"message": text})
        await self._emit_critical_paths(task_id, self._run_ctx.get(task_id) or {}, emit)
        await emit("completed", {"status": Status.FAILED, "num_turns": result["num_turns"],
                                 "cost": result["total_cost_usd"], "artifacts": len(artifacts)})
        await self._finish(task_id, Status.FAILED, exit_code=exit_code, result_text=result["result_text"],
                           num_turns=result["num_turns"], total_cost_usd=result["total_cost_usd"],
                           duration_ms=result["duration_ms"], input_tokens=result["input_tokens"],
                           output_tokens=result["output_tokens"], error=text, artifacts=artifacts,
                           secrets=secrets)

    async def _requeue_for_plan(self, task_id: str, row, emit) -> None:
        """Back to queued, starting at the row's hold time + 1 minute; not counted as a retry attempt."""
        until = planlimits.hold_until(row)
        start = planlimits.start_after(until)
        text = planlimits.paused_text(until)
        await emit(planlimits.EVENT, {"paused": True, "text": text,
                                      "resets_at": planlimits._aware(row.resets_at).isoformat(),
                                      "not_before": start.isoformat()})
        async with SessionLocal() as s:
            t = await s.get(Task, task_id)
            priority, created_at = (t.priority, t.created_at) if t is not None else (Priority.NORMAL, None)
            if t is not None:
                t.status = Status.QUEUED
                t.not_before = start
                t.wait_reason = text
                t.run_pgid = t.run_proc_start = t.heartbeat_at = None
            await auth.revoke_task_tokens(s, task_id)  # this attempt is over
            await s.commit()
        self._usage.pop(task_id, None)  # the next attempt counts afresh
        self._run_ctx.pop(task_id, None)
        self._usage_spool.pop(task_id, None)
        self._wait_then_submit(task_id, min(planlimits.CHECK_EVERY, (start - _now()).total_seconds()),
                               priority, created_at)

    _keeps_own_wait = staticmethod(planlimits.keeps_own_wait)

    async def _plan_wait(self, task_id: str, emit) -> bool:
        """Before a queued task starts (and every CHECK_EVERY seconds while it waits): True when its
        credential's plan holds work now - it stays queued with the paused sentence and a timer checks
        again. When nothing holds any more (reset passed, row removed, credential changed, API key) the
        wait is cleared and it runs. Never raises (a failed check lets the task run)."""
        try:
            async with SessionLocal() as s:
                t = await s.get(Task, task_id)
                if t is None or t.status != Status.QUEUED:
                    return False
                now = _now()
                who = await planlimits.credential_owner(s, t.created_by)
                row = await planlimits.hold_for(s, who, now)
                own = planlimits._aware(t.not_before)
                priority, created_at = t.priority, t.created_at
                if row is None:
                    if own is not None and own > now and t.wait_reason and await self._keeps_own_wait(s, who):
                        # its own reset time is still ahead and the owner's row only moved on (e.g. an
                        # allowed event from another model's task): it keeps waiting, checked again
                        self._wait_then_submit(task_id, min(planlimits.CHECK_EVERY, (own - now).total_seconds()),
                                               priority, created_at)
                        return True
                    if t.not_before is not None or t.wait_reason is not None:
                        t.not_before = t.wait_reason = None
                        await s.commit()
                    return False
                until = planlimits.hold_until(row)
                start = planlimits.start_after(until)
                text = planlimits.paused_text(until)
                new_event = text != t.wait_reason
                t.not_before, t.wait_reason = start, text
                await s.commit()
                resets = planlimits._aware(row.resets_at)
            if new_event:
                await emit(planlimits.EVENT, {"paused": True, "text": text, "resets_at": resets.isoformat(),
                                              "not_before": start.isoformat()})
            self._wait_then_submit(task_id, min(planlimits.CHECK_EVERY, (start - _now()).total_seconds()),
                                   priority, created_at)
            return True
        except Exception:  # noqa: BLE001 - the check never stops a run
            log.warning("plan limits: start check failed for %s", task_id, exc_info=True)
            return False

    # ---- critical-path warning (phase 5b, F64) -----------------------------------

    EDIT_CALLS_MAX = 500

    @staticmethod
    def _remember_edit(ctx, name, block, obj) -> None:
        """Remember the file-edit tool calls (<= 500; only name and the target paths are kept)."""
        try:
            if name not in critical.EDIT_TOOLS or not isinstance(block.get("input"), dict):
                return
            calls = ctx.setdefault("edit_calls", [])
            if len(calls) < WorkerManager.EDIT_CALLS_MAX:
                inp = block["input"]
                calls.append({"name": name, "input": {k: inp[k] for k in ("file_path", "notebook_path") if k in inp}})
        except Exception:  # noqa: BLE001
            log.debug("edit call note failed", exc_info=True)

    @staticmethod
    async def _emit_critical_paths(task_id: str, ctx, emit) -> None:
        """One ``critical_paths`` event when the run changed files matching its project's critical globs.
        Called before the final ``completed`` event. Never raises, never fails the task."""
        try:
            if ctx.get("critical_done"):
                return
            ctx["critical_done"] = True  # at most one event per attempt
            calls = ctx.get("edit_calls")
            if not calls:
                return
            async with SessionLocal() as s:
                task = await s.get(Task, task_id)
                pid = await effective_project_id(s, task) if task is not None else None
                project = await s.get(Project, pid) if pid else None
                row = await launch_store.get_or_none(s, pid) if project is not None else None
                globs = list(row.critical_paths or []) if row is not None else []
                directory = project.directory if project is not None else None
            if not globs or not directory:
                return
            paths, hit_globs = critical.hits(
                await asyncio.to_thread(critical.changed_paths, calls, directory), globs)
            if paths:
                await emit("critical_paths", {"paths": paths[:critical.MAX_PATHS], "globs": hit_globs})
        except Exception:  # noqa: BLE001 - a warning chip never breaks a run
            log.debug("critical path check failed", exc_info=True)

    # ---- test-result chip (F116b) ------------------------------------------------

    TEST_CALLS_MAX = 200

    @staticmethod
    def _remember_test_call(ctx, name, block) -> None:
        """Remember the Bash calls whose command looks like a test run (<= 200)."""
        try:
            cmd = (block.get("input") or {}).get("command")
            tid = block.get("id")
            if name != "Bash" or not tid or not isinstance(cmd, str) or not looks_like_test(cmd):
                return
            calls = ctx.setdefault("test_calls", {})
            calls[str(tid)] = cmd
            while len(calls) > WorkerManager.TEST_CALLS_MAX:
                calls.pop(next(iter(calls)))
        except Exception:  # noqa: BLE001 - never break the stream
            log.debug("test call tracking failed", exc_info=True)

    @staticmethod
    async def _emit_test_result(ctx, emit, block, flat: str) -> None:
        calls = ctx.get("test_calls")
        cmd = calls.pop(str(block.get("tool_use_id") or ""), None) if calls else None
        if cmd is None:
            return
        try:
            res = await asyncio.to_thread(test_results.parse, flat)
            if res.runner is None or (res.passed is None and res.failed is None and res.skipped is None):
                return
            secrets = ctx.get("secrets") or []
            await emit("test_result", {
                "runner": res.runner, "passed": res.passed, "failed": res.failed, "skipped": res.skipped,
                "failing": [redact(n, secrets) for n in res.failing[:10]],
                "command": redact(cmd, secrets)[:200],
            })
        except Exception:  # noqa: BLE001 - a parser error must not break the stream
            log.debug("test result parse failed", exc_info=True)

    # ---- token care (phase 3b): usage.json and the TaskUsage row ---------------

    USAGE_FILE_EVERY = 2.0  # seconds between usage.json writes
    USAGE_SAVE_EVERY = 5.0  # seconds between TaskUsage writes while running

    async def _usage_tick(self, ctx) -> None:
        now = time.monotonic()
        if ctx.get("usage_written") is None or now - ctx["usage_written"] >= self.USAGE_FILE_EVERY:
            ctx["usage_written"] = now
            self._write_usage_json(ctx)
        if ctx.get("usage_saved") is None or now - ctx["usage_saved"] >= self.USAGE_SAVE_EVERY:
            ctx["usage_saved"] = now
            await self._persist_usage(ctx["task_id"], ctx["usage"])

    @staticmethod
    def _write_usage_json(ctx) -> None:
        """co-guard's view of the step (it ignores a file older than 120 s). Never raises."""
        t, meta = ctx["usage"], ctx.get("usage_meta") or {}
        try:
            usage_tracker.write_usage_file(ctx["task_id"], {
                "context_tokens": t.context_tokens, "est_cost_usd": t.est_cost_usd,
                "max_budget_usd": meta.get("max_budget_usd"),
                "fresh_session_tokens": meta.get("fresh_session_tokens"), "ts": time.time()})
        except Exception as e:  # noqa: BLE001 - usage bookkeeping never stops a run
            log.warning("usage: usage.json write failed for %s: %s", ctx["task_id"], e)

    async def _persist_usage(self, task_id: str, tracker, final: bool = False,
                             total_cost_usd: float | None = None) -> None:
        """Upsert the step's TaskUsage row; at finish the estimate becomes the
        result's total_cost_usd when there is one. Bands are left as they are. Never raises."""
        try:
            async with SessionLocal() as s:
                row = await s.get(TaskUsage, task_id)
                if row is None:
                    t = await s.get(Task, task_id)
                    if t is None:
                        return
                    row = TaskUsage(task_id=task_id, root_id=t.root_id or t.id, bands=[])
                    s.add(row)
                row.context_tokens = tracker.context_tokens
                row.peak_context = tracker.peak_context
                row.est_cost_usd = (total_cost_usd if final and total_cost_usd is not None
                                    else tracker.est_cost_usd)
                row.breakdown = tracker.snapshot()
                row.updated_at = _now()
                await s.commit()
        except Exception as e:  # noqa: BLE001
            log.warning("usage: persist failed for %s: %s", task_id, e)

    USAGE_BANDS = ("budget80", "budget95", "fresh")

    @staticmethod
    async def _reset_usage_row(task_id: str) -> None:
        """At a run's start: the step's TaskUsage row (from an earlier attempt: transient retry, Retry,
        recovery re-run) loses its bands and running figures. Never raises."""
        try:
            async with SessionLocal() as s:
                row = await s.get(TaskUsage, task_id)
                if row is not None:
                    row.bands = []
                    row.context_tokens = row.peak_context = row.est_cost_usd = None
                    row.breakdown = {}
                    row.updated_at = _now()
                    await s.commit()
        except Exception as e:  # noqa: BLE001 - usage bookkeeping never stops a run
            log.warning("usage: reset failed for %s: %s", task_id, e)

    @staticmethod
    def _new_usage_spool() -> dict:
        return {"offset": 0, "pending": [], "notes": [], "lock": asyncio.Lock()}

    async def _ingest_usage_spool(self, task_id: str, emit) -> None:
        """co-guard's token-care spool lines since the last read (by byte offset, so each complete line once,
        whether read live by the heartbeat or at the final ingest): ``injected`` chars -> the live tracker,
        each ``band`` -> a ``usage_band`` event {band, value} and a TaskUsage.bands entry {band, ts}, at most
        once per band name (the row decides). With no live state (a crashed run's recovery) the whole spool
        is read and only bands are recorded. Each ``decisions`` nudge -> a ``decision_note`` event {ids, path}
        and each ``code_map`` nudge -> a ``code_map`` event {fresh, decisions, old_code} (both with
        ``partial: true`` when the matching bound left decisions unchecked)
        (live state only: a recovery's re-read would repeat the ones already shown). Never raises."""
        live = task_id in self._usage_spool
        state = self._usage_spool.get(task_id) or self._new_usage_spool()
        async with state["lock"]:
            try:
                self._read_usage_lines(task_id, state, self._usage.get(task_id))
                if not live:
                    state["notes"].clear()
                while state["pending"]:
                    band, value, ts = state["pending"][0]
                    if await self._record_band(task_id, band, ts):
                        await emit("usage_band", {"band": band, "value": value})
                    state["pending"].pop(0)
                shown: list[int] = []
                try:
                    while state["notes"]:  # phase 4a / 6b: decision notes and code map answers co-guard showed
                        etype, payload = state["notes"][0]
                        if etype == "decision_note":
                            shown += [i for i in payload["ids"] if i not in shown]
                        await emit(etype, payload)
                        state["notes"].pop(0)
                finally:
                    # phase 8a: the decision track record (one row per task and number; never raises); numbers
                    # this run already recorded skip the database
                    recorded = state.setdefault("recorded", set())
                    shown = [i for i in shown if i not in recorded]
                    if shown and await decision_track.record_shown(task_id, shown):
                        recorded.update(shown)  # only once committed: a failed write is tried again
            except Exception as e:  # noqa: BLE001 - usage bookkeeping never stops a run
                log.warning("usage: band ingest failed for %s: %s", task_id, e)

    @staticmethod
    def _finite(v) -> bool:
        return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)

    @classmethod
    def _read_usage_lines(cls, task_id: str, state: dict, tracker) -> None:
        for rec in cls._spool_new_lines(guard_runtime.task_dir(task_id) / guard_runtime.SPOOL_NAME, state):
            if rec.get("nudge") == "decisions":
                note = cls._decision_note(rec)
                if note is not None:
                    state.setdefault("notes", []).append(("decision_note", note))
            elif rec.get("nudge") == "code_map":
                note = cls._code_map_line(rec)
                if note is not None:
                    state.setdefault("notes", []).append(("code_map", note))
            band = rec.get("band")
            if band is not None and band not in cls.USAGE_BANDS:
                continue  # not a record co-guard writes
            if tracker is not None and "injected" in rec:
                tracker.add_injected(rec["injected"])
            if band is not None:
                value, ts = rec.get("value"), rec.get("ts")
                state["pending"].append((band, value if cls._finite(value) else None,
                                         float(ts) if cls._finite(ts) else None))

    @staticmethod
    def _decision_note(rec: dict) -> dict | None:
        """co-guard's ``decisions`` nudge line -> the ``decision_note`` payload ``{ids, path}`` (+ ``partial``;
        None when it is not one co-guard writes)."""
        ids = rec.get("ids")
        if not isinstance(ids, list):
            return None
        ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0][:decision_track.MAX_IDS]
        path = rec.get("path")
        if not ids or not isinstance(path, str):
            return None
        note = {"ids": ids, "path": path[:300]}
        if rec.get("partial") is True:  # the matching bound cut it short
            note["partial"] = True
        return note

    @staticmethod
    def _code_map_line(rec: dict) -> dict | None:
        """co-guard's ``code_map`` nudge line -> the ``code_map`` payload ``{fresh, decisions, old_code}``
        (+ ``partial``; None when it is not one co-guard writes)."""
        fresh = rec.get("fresh")
        ids = rec.get("decisions")
        if (fresh is not None and not isinstance(fresh, bool)) or not isinstance(ids, list):
            return None
        ids = [i for i in ids if isinstance(i, int) and not isinstance(i, bool) and i > 0][:3]
        note = {"fresh": fresh, "decisions": ids, "old_code": rec.get("old_code") is True}
        if rec.get("partial") is True:  # the matching bound cut it short
            note["partial"] = True
        return note

    @staticmethod
    async def _record_band(task_id: str, band: str, ts) -> bool:
        """Append {band, ts} to the step's TaskUsage.bands; False when that band is already there (or the
        task is gone)."""
        async with SessionLocal() as s:
            row = await s.get(TaskUsage, task_id)
            if row is None:
                t = await s.get(Task, task_id)
                if t is None:
                    return False
                row = TaskUsage(task_id=task_id, root_id=t.root_id or t.id, bands=[])
                s.add(row)
            bands = list(row.bands or [])
            if any(isinstance(b, dict) and b.get("band") == band for b in bands):
                return False
            row.bands = bands + [{"band": band, "ts": ts}]
            row.updated_at = _now()
            await s.commit()
            return True

    async def _store_model_used(self, task_id: str, model_used: str) -> None:
        async with SessionLocal() as s:
            task = await s.get(Task, task_id)
            if task is not None and task.model_used != model_used:
                task.model_used = model_used
                await s.commit()

    async def _store_session_id(self, task_id: str, session_id: str) -> None:
        async with SessionLocal() as s:
            task = await s.get(Task, task_id)
            if task is not None and task.session_id != session_id:
                task.session_id = session_id
                await s.commit()

    async def _record_mcp_call(self, ctx, name: str, tool_use_id) -> None:
        # name is mcp__<server>__<tool>
        rest = name[len("mcp__"):]
        server, _, tool = rest.partition("__")
        async with SessionLocal() as s:
            call = McpCall(task_id=ctx["task_id"], server=server, tool=tool or rest)
            s.add(call)
            await s.commit()
            call_id = call.id
        if tool_use_id:
            ctx["mcp_ids"][tool_use_id] = call_id

    async def _mark_mcp_error(self, call_id: int) -> None:
        async with SessionLocal() as s:
            call = await s.get(McpCall, call_id)
            if call is not None:
                call.is_error = True
                await s.commit()

    # ---- persistence -----------------------------------------------------

    async def _finish(
        self,
        task_id: str,
        status: str,
        *,
        exit_code: int | None = None,
        result_text: str | None = None,
        num_turns: int | None = None,
        total_cost_usd: float | None = None,
        duration_ms: int | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        error: str | None = None,
        artifacts: list[dict] | None = None,
        secrets: list[str] | None = None,
    ) -> None:
        # every end state (timeout, guard stop, failure, crash): the critical-path warning, once; the normal
        # and cancelled paths already emitted it before their `completed` event
        run_ctx = self._run_ctx.pop(task_id, None)
        self._run_edits.pop(task_id, None)
        self._pausing.discard(task_id)  # (a run that ended before its process existed)
        if run_ctx is not None:
            # the live run's emitter keeps its own seq counter: use it while the run is registered, so a
            # later spool event cannot reuse this seq
            live_run = self._guard_live.get(task_id)
            await self._emit_critical_paths(
                task_id, run_ctx, live_run["emit"] if live_run else self._emit_offline_for(task_id))
        # Agent output (and stderr) can carry the run's credentials: redact
        # before saving (error before its cut). Known token shapes are always
        # scrubbed, even without the run's secret list.
        if result_text is not None and not isinstance(result_text, str):
            # stream-json "result" is normally a string; never store (or skip
            # redacting) anything else raw.
            result_text = json.dumps(result_text, default=str)
        if result_text is not None:
            result_text = redact(result_text, secrets or [])
        if error:
            error = redact(error, secrets or [])
        # token care: the spool's lines not ingested yet (a crash skips _ingest_guard_spool; elsewhere the
        # spool is gone already and this reads nothing) - same lock and offset, so each line once
        live = self._guard_live.get(task_id)
        await self._ingest_usage_spool(task_id, live["emit"] if live else self._emit_offline_for(task_id))
        tracker = self._usage.pop(task_id, None)  # the live run's usage (stored below)
        self._usage_spool.pop(task_id, None)
        context_store.cleanup(task_id)  # drop this task's knowledge snapshot
        mcp_manager.cleanup_task(task_id)  # its MCP config (vault secrets) and its tools' start folders
        await self._spend_spool_grants(task_id)  # a spool not ingested (error paths): its once grants stay spent
        guard_runtime.remove_task_dir(task_id)  # co-guard policy + spool (normally gone already)
        async with SessionLocal() as s:
            await auth.revoke_task_tokens(s, task_id)
            await s.commit()
        # the step's last usage figures (the result's cost replaces the estimate)
        if tracker is not None:
            await self._persist_usage(task_id, tracker, final=True, total_cost_usd=total_cost_usd)
        # where the thread stands now (the run's outside-commit base when one is held), stored before
        # the terminal status: a follow-up created the moment the status flips composes with it
        completed_at = _now()
        ending = {"status": status, "completed_at": completed_at,
                  **({"result_text": result_text} if result_text is not None else {})}
        try:
            # the cut-off callers (cancel, timeout) pass no secrets: use the run's
            await handoff.snapshot(task_id, self._finish_reason(status, error),
                                   secrets=secrets if secrets is not None else self._run_secrets.get(task_id),
                                   since=self._run_since.get(task_id), ending=ending)
        except Exception as e:  # noqa: BLE001 - never breaks a finish
            log.warning("handoff: finish snapshot failed for %s: %s", task_id, e)
        # Questions inbox: the final text's trailing question, filed before the terminal status too, so the
        # task page's refetch on the status change sees it (never raises; the guard is belt and braces)
        try:
            from .questions import service as questions

            await questions.capture_final(task_id, ending=ending)
        except Exception as e:  # noqa: BLE001 - never breaks a finish
            log.warning("questions: capture failed for %s: %s", task_id, e)
        codemap_project = None
        async with SessionLocal() as s:
            task = await s.get(Task, task_id)
            if task is None:
                return
            codemap_project = task.project_id
            task.status = status
            task.completed_at = completed_at
            task.run_pgid = task.run_proc_start = task.heartbeat_at = None
            if exit_code is not None:
                task.exit_code = exit_code
            if result_text is not None:
                task.result_text = result_text
            if num_turns is not None:
                task.num_turns = num_turns
            if total_cost_usd is not None:
                task.total_cost_usd = total_cost_usd
            paused_cost = self._fold_spent(task)  # what its paused segments cost
            if paused_cost:
                # its usage row too, in the same commit (once): this run's figure (stored above; none when it
                # ended before claude started) + the paused segments, as the step's total
                row = await s.get(TaskUsage, task_id)
                if row is not None:
                    this_run = (total_cost_usd if total_cost_usd is not None
                                else tracker.est_cost_usd if tracker is not None else 0.0)
                    row.est_cost_usd = (this_run or 0.0) + paused_cost
                    row.updated_at = _now()
            if duration_ms is not None:
                task.duration_ms = duration_ms
            if input_tokens is not None:
                task.input_tokens = input_tokens
            if output_tokens is not None:
                task.output_tokens = output_tokens
            if error:
                task.error = error[:5000]
            for a in artifacts or []:
                s.add(
                    Artifact(
                        task_id=task_id,
                        filename=a["filename"],
                        rel_path=a["rel_path"],
                        size=a["size"],
                        mime=a["mime"],
                    )
                )
            await s.commit()
        # decision track record (phase 8a): what happened after this task was shown decisions, every finish
        # (failed included; ad-hoc thread steps too; background, never fails the finish)
        try:  # (a task without showings: the job finds nothing to do)
            decision_track.spawn_settle_task(task_id)
        except Exception as e:  # noqa: BLE001
            log.warning("decision track: settle trigger failed for %s: %s", task_id, e)
        # co-guard deny-and-resume: follow-ups deferred while this step was active
        try:
            await guard_grants.after_task_finished(task_id, submit=self.submit)
        except Exception:  # noqa: BLE001 - never breaks a finish
            pass
        # code map: refresh the project's index when its folder moved on (background; never fails the task)
        if codemap_project:
            try:
                from .codemap import indexer as codemap_indexer

                await codemap_indexer.maybe_refresh(codemap_project)
            except Exception as e:  # noqa: BLE001
                log.warning("codemap: refresh trigger failed for %s: %s", task_id, e)
        # token care: a step that crossed the fresh-session threshold continues in a fresh session
        await self._maybe_auto_continue(task_id)
        # phase 7d: a step that completed with nothing left open closes its thread's handoff (after the
        # automatic Continue, whose queued step keeps it open)
        try:
            await handoff.auto_close(task_id)
        except Exception as e:  # noqa: BLE001 - never breaks a finish
            log.warning("handoff: auto close failed for %s: %s", task_id, e)

    AUTO_CONTINUE_MAX = 3  # automatic continues in a row per thread

    # the handoff has an open todo for this step (shared with Home "Open handoffs")
    _open_todo = staticmethod(handoff.open_todo)

    async def _maybe_auto_continue(self, task_id: str) -> None:
        """The automatic fresh Continue: the step completed (not a dispatched child), co-guard fired its
        ``fresh`` band, the step has no open question (the thread waits for the person's answer), and either
        the handoff has an open todo or the step's notes were saved after the band; no step of the thread is
        active and fewer than AUTO_CONTINUE_MAX of the thread's newest main-line steps in a row were
        automatic. The step runs as the parent's owner, mode fresh, with an
        ``auto_continue`` run-log event. Never raises."""
        try:
            from fastapi import HTTPException

            from .resume.texts import AUTO_CONTINUE_LINE
            from .routers import tasks as tasks_router

            async with SessionLocal() as s:
                task = await s.get(Task, task_id)
                if task is None or task.status != Status.COMPLETED or task.origin == "agent":
                    return
                usage = await s.get(TaskUsage, task_id)
                fresh = next((b for b in ((usage.bands or []) if usage is not None else [])
                              if isinstance(b, dict) and b.get("band") == "fresh"), None)
                if fresh is None:
                    return
                # the agent asked a person in this step (filed or captured): the thread waits for the answer
                asked = (await s.execute(select(TaskQuestion.id).where(
                    TaskQuestion.task_id == task_id, TaskQuestion.status == "open").limit(1))).first()
                if asked is not None:
                    return
                root = task.root_id or task.id
                row = (await s.execute(select(TaskHandoff).where(TaskHandoff.root_id == root))
                       ).scalar_one_or_none()
                band_ts = fresh.get("ts")
                noted = task.notes_updated_at
                if noted is not None and noted.tzinfo is None:
                    noted = noted.replace(tzinfo=timezone.utc)
                notes_after = (noted is not None and self._finite(band_ts) and noted.timestamp() > band_ts)
                if not (notes_after or (row is not None and self._open_todo(row.content, task_id))):
                    return
                steps = (await s.execute(
                    select(Task.auto_continued).where(
                        (Task.root_id == root) | (Task.id == root), Task.origin != "agent")
                    .order_by(Task.created_at.desc()))).scalars().all()
                streak = 0
                for auto in steps:
                    if not auto:
                        break
                    streak += 1
                if streak >= self.AUTO_CONTINUE_MAX:
                    log.info("auto-continue: %s reached %d in a row; not continuing", root, streak)
                    return
                try:
                    child = await tasks_router.queue_continue(s, task, mode="fresh", sender=task.created_by,
                                                              auto=True)
                except HTTPException:
                    return  # a step of the thread is active
                child_id, priority, created_at = child.id, child.priority, child.created_at
                # the size co-guard reported with the band (its usage_band event), else the step's peak
                tokens = next((e.get("value") for e in (await s.execute(
                    select(TaskEvent.payload).where(TaskEvent.task_id == task_id, TaskEvent.type == "usage_band")
                )).scalars() if isinstance(e, dict) and e.get("band") == "fresh"), None)
                if not self._finite(tokens):
                    tokens = usage.peak_context or usage.context_tokens
            tokens = tokens if self._finite(tokens) else None
            n = int(tokens) // 1000 if tokens is not None else "?"
            try:  # the step is committed: a failed event never leaves it queued without a submit
                await self._emit_offline(child_id, "auto_continue", {
                    "text": AUTO_CONTINUE_LINE.format(n=n), "context_tokens": tokens, "continued_from": task_id})
            except Exception as e:  # noqa: BLE001
                log.warning("auto-continue: event failed for %s: %s", child_id, e)
            await self.submit(child_id, priority, created_at)
        except Exception as e:  # noqa: BLE001 - never breaks a finish
            log.warning("auto-continue: failed for %s: %s", task_id, e)
