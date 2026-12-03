# Pause and resume a workflow run — design

Date: 2026-12-03. Status: approved approach (option 1, "stop it now, carry on later").

## Why

A person can only stop a running workflow run by cancelling it, which ends it for good. Project builds
(phase 9a) made this hurt: pausing a build stops new milestones, but the milestone's run keeps working
and spending until it finishes (a step can run up to 30 minutes). The owner wants Pause to actually stop
the spending now, and Resume to carry on without losing the work.

## Goals

- A **Pause** button on any run that is still going (pending, running, or waiting on the app for an
  approval / budget / lock). Pause stops every agent step and test command in flight **right away**.
- A **Resume** button on a run a person paused. Each stopped agent step carries on in **its own Claude
  conversation** (the same resume the app already uses after a restart), told it was paused and should
  continue. A stopped test command (gate) runs again from the start.
- Pausing a **project build** pauses its current milestone run; resuming the build resumes that run.
- Plain words on screen: "Paused by <name> at 14:02 — nothing is running or spending." It never looks
  like "waiting for your approval". Technical details (task ids, which steps were stopped) go under Details.

## Non-goals

- "Pause after this step" (option 2) — not built.
- Pausing single tasks outside a run, or a build's planning / final-review task (they are one short task;
  the build's pause keeps its current behaviour for those).
- Pausing on a timer or automatically.

## Anti-goals (a failure even if it "works")

- Pause that fails the step, burns a retry / recovery attempt, or counts a stopped gate as a failed try.
- A paused run that silently starts again (after a server restart, an approval click, a budget raise,
  a lock freeing up, or the build driver ticking).
- A paused run that holds a project lock and blocks other runs on the same folder indefinitely.
- Resume that starts the step from scratch with a fresh conversation (losing what the agent did).

## Behaviour

1. **Who:** anyone who may manage the run (same check as Cancel). Pausing an already paused run or a
   finished run answers 409 with a plain sentence.
2. **Pause, in one locked step on the run:** mark the run as held by a person (who, when); stop every
   in-flight agent task (process killed, task kept with its session, not failed, no retry, no recovery
   count); kill every live gate command without recording a failed attempt; release the run's project
   locks; queued-but-not-started steps are taken out of the queue. Spending stops.
3. **While held:** the runner does nothing for this run. Approvals, rejections, "Allow and run", and a
   budget raise are still accepted and recorded, but no step starts until Resume. A server restart keeps
   the run held. The build driver never resumes it.
4. **Resume:** clears the hold; the run goes back to what it was doing. Each stopped agent step is queued
   again to resume its own session with a short note ("A person paused this step; carry on from where you
   stopped."). Gates start again. Project locks are taken again the normal way (the run waits if another
   run has the folder). A step that had been waiting for approval/budget before the pause is still waiting.
5. **Cancel** works on a held run as today (it ends it).
6. **Builds:** Pause on a build pauses its running milestone run (if any); Resume on the build resumes it.
   A person may also pause/resume the build's run directly from the run page (unlike Retry, which stays
   refused for build runs). If a build's run is paused directly, the build page says so and links to it.
   The old "Pause the run too" note on the build page goes away.
7. **History:** the run's activity log gets "Paused by X" / "Resumed by X" lines; the step's own log shows
   where it was stopped.

## Constraints

- Existing stack and patterns: FastAPI + async SQLAlchemy, Alembic (next migration 0028), React + antd.
- The app's `paused` run status already means "waiting on the app" and many code paths flip it back to
  running (approve, budget raise, lock free). The person's hold must not be erased by those paths —
  it is stored separately from status (builder's call how, but the anti-goals above must hold).
- Tests on SQLite with the stand-in Claude; never the real `claude`. CI checks Postgres.
- Plain-language UI rule: plain words up front, ids and technical strings under Details.

## Approaches considered

1. **Stop now, carry on later** — chosen. Stops spending at once; reuses the app's existing
   "resume the same conversation with a note" mechanism. Cost: a file can be half-edited while paused.
2. Finish the current step, then hold — rejected: keeps spending up to 30 minutes, the problem today.
3. Both as two buttons — rejected: two buttons to explain for little gain.

## Left to the builder

- How the hold is stored (new columns on the run vs. a status), and how a stopped task is marked
  so the worker and recovery leave it alone until Resume.
- Exact wording beyond the sentences above, button placement, confirm text.
- How a held run shows in lists and filters (a distinct "Paused by you" tag is expected).

## Calls made after the builder check (owner may overrule)

- **C1 — conversation can't be continued on Resume** (killed before Claude reported a session, session
  file gone, or the credential changed): the step starts a fresh conversation with the app's usual
  recovery record and note — exactly what a server restart does today. The anti-goal is about the normal
  case; failing or staying stuck would be worse. The run log says "started a new conversation" with the
  reason under Details. A pause never counts toward the recovery limit.
- **C2 — one hold, on the run.** The build's own status stays its own:
  - Pausing a build = build goes PAUSED **and** its running milestone run gets the hold.
  - Resuming a build = build goes RUNNING **and** the hold on its current run is cleared (whoever set it).
  - Pausing the build's run directly does not change the build's status; the build page shows
    "Its current run is paused by <name>" with Resume (run) and a link. The driver starts nothing new
    while that run is unfinished, as today, and never auto-approves steps of a held run.
  - Resuming the run directly while the build is paused: the run carries on; the build stays paused,
    so no next milestone starts until the build is resumed (today's behaviour).
- **C3 — build Pause stays allowed only while the build is running.** A waiting build's run can be
  paused from its run page (or the run link on the build page) — no change to the build state machine.
- Builder's own calls (fine as builder sees fit): time spent paused does not count toward the step time
  limit; open co-guard asks of a stopped step are closed the way a restart closes them; the partial cost
  of a killed step is kept; a step that finishes just as Pause lands keeps its result.
