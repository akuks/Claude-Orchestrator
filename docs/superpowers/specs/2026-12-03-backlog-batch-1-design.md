# Backlog batch 1 — small fixes left from pause/resume and builds (short design)

Why: close the known gaps listed in docs/BACKLOG.md section 1 before new features. No new behaviour for people beyond "these edge cases now work".

Fixes (each with a failing test first):
A. Cancel landing while a paused step's row is being committed can strand it `paused`. Fix: after `_stop_for_pause` commits the paused row, re-check `task_id in self._cancelled`; if set, end the row cancelled (conditional on status == paused) and clear the mark. Same after the held branch of `_recover`.
B. Right after Resume, `_reserved` (workflow_runner) counts only ACTIVE tasks, so a new side-by-side branch can be checked against a budget that ignores resumed steps. Fix: count `Status.BUSY` tasks (active + paused) in `_reserved`, using each one's remaining cap (cap minus `spent_before`).
C. A resumed step's usage row shows only the current segment. Fix: when a step finishes, fold the paused segments' cost (`spent_before`) into its usage row's cost too, once (idempotent), matching the step total.
D. Pause then Resume almost at once (API only) lets pause_run's after-lock clean-up (kill checks, pause tasks, release locks) act on the resumed run. Fix: serialise pause_run and resume_run per run (one asyncio lock per run id covering the whole of each call, after-lock part included), so Resume waits until Pause has finished.
E. `POST /workflows/runs/{id}/retry` on a build's run answers 400 "Only a failed run can be retried" before the 409 "This run belongs to a project build…". Fix: refuse build runs first.

Not in this batch: the vague "build page polish" item (needs specifics), section 2+ items.
Approach: one change set, TDD, existing test files; README untouched unless a sentence becomes wrong.
