# Phase 9a — build a whole project — design

Owner request (2026-12-02): "How can we plan the Agents in this to create a complete project instead of working on
the PR's?" Owner wants **both**: the agents carry a project from an idea to the end on their own, **and** the owner
can step in where they choose. Owner picked **approach B** (a project build that drives ordinary workflow runs).

## Intent

Today a workflow run is one change. Building a whole project means a person starts run after run and carries what
was learned between them. A **project build** does that layer: idea → a plan of milestones → each milestone run as an
ordinary workflow run, one after another, in the same project folder → a final review. A single setting decides how
often it stops for the owner.

## Goals

- Start from an idea (free text) on an existing app project (its folder may be empty or a fresh git repo).
- A planning step writes 1–20 milestones; the owner reads, edits and approves them before anything is built.
- Each milestone runs as a normal workflow run (default template **Planned change**), so gates, retries, the fix-it
  round, approvals, spending limits, co-guard, decisions and handoffs all work unchanged.
- What earlier milestones did reaches later ones (summaries in the run input; project decisions as today).
- **Stop for me** (per build): `ends` (only the plan and the final approval), `milestone` (also after every
  milestone), `every_approval` (also at every approval step inside milestone runs).
- At any time: pause, resume, cancel, edit/add/remove/reorder milestones that have not started, answer questions.
- A spending limit for the whole build.
- A visual screen: the milestones as a connected vertical flow; each box opens its run's canvas.

## Non-goals

- Milestones side by side (one at a time in this phase).
- Creating repositories, pushing, opening PRs or deploying. Those stay a person's step (and co-guard's).
- Changing how a workflow run works inside. The build only starts, watches, and (in `ends`/`milestone` mode)
  approves approval steps of its own runs on the owner's recorded choice.

## Anti-goals

- A build that quietly keeps spending after things go wrong: any failed milestone, an unreadable plan, or the
  spending limit stops the build and waits for a person.
- Weakening safety: co-guard asks, critical-task approval (`CO_GATE_CRITICAL_APPROVAL`) and command-gate
  "Allow and run" are **never** answered by the build in any mode.

## Approaches (considered)

- A. One big workflow with a "repeat for each milestone" step — rejected: the run engine assumes a fixed step list
  (run again from here, side by side, fix-it round); runs would grow to hundreds of steps.
- **B. A project build driving normal runs — chosen.** Runs stay untouched; only the layer above is new.
- C. Template only, person starts each run — rejected: it is the PR-by-PR way the owner wants to leave.

## Data (migration 0027)

Table `project_builds`:
`id, project_id` (FK projects, CASCADE), `created_by`, `title` (1–120), `goal` (idea text, ≤ 20,000),
`status`, `stop_mode` (`ends|milestone|every_approval`, default `milestone`), `workflow_id` (null = built-in
Planned change), `budget_usd` (null = none), `spent_usd` (float, 0), `plan_task_id`, `plan_raw` (planner text,
capped 60,000), `milestones` (JSON list), `current` (int, index of the active milestone or -1), `final_task_id`,
`waiting_reason` (plain words or null), `log` (JSON, newest 200, like runs), `version` (int, optimistic edits),
`created_at, updated_at, finished_at`.

Milestone item: `{key (stable short id), title (1–120), goal (≤ 4,000), done_when (≤ 1,000), status
(pending|running|done|failed|skipped), run_id, summary (≤ 4,000), started_at, finished_at, spent_usd}`.

Build `status`:
`planning → plan_ready (waits for you) → running ⇄ paused → waiting (for you) → final_review → final_ready
(waits for you) → completed`; also `failed` (planning could not run) and `cancelled`.

## How it runs

1. **Start** (contributor on the project): title, idea, workflow for milestones, Stop for me, spending limit.
   Creates the build and a **planning task** (Planner tier/preset, read-only brief: no file edits) on the project.
   Its prompt asks for the milestones in one fenced ```json block: `[{"title","goal","done_when"}]`, ordered,
   1–20, first milestone sets the project up when the folder is empty.
2. **Plan ready.** Parsed and checked (counts, lengths, no empty titles). If the text can't be read: status
   `waiting`, reason "The plan could not be read", with the raw text under Details and **Plan again** /
   **Write the milestones myself**. Owner edits and presses **Approve plan** → `running`.
3. **Driver.** The existing workflow runner loop also advances builds (same process, per-build lock, restart-safe,
   idempotent: a milestone's `run_id` is written in the same transaction that creates its run). For the next
   pending milestone it starts a run of the chosen workflow on the build's project with input:
   - the project idea, this milestone's goal and "done when",
   - "Done so far": earlier milestones' titles and summaries (newest last, total capped at 12,000 chars),
   - "Still to come": later milestone titles (so it does not build them now).
   Run budget = min(workflow budget, what is left of the build's limit).
4. **Approval steps inside a milestone run.** `every_approval`: they wait for a person as today. `ends` and
   `milestone`: the build approves them ahead as the build's owner, logged "Approved by the project build (Stop for
   me: …)". A run's approval step that cannot be approved ahead is approved when reached, same log line.
5. **A milestone finishes.** Run completed → milestone `done`; `summary` = the run's last review stage output (or
   the handoff text), cut to 4,000; spend added. Mode `milestone` → status `waiting`, reason "Milestone N is done —
   check it and continue". Run failed or cancelled → milestone `failed`, build `waiting`, reason in plain words,
   with **Try again** (new run), **Skip it**, **Edit and try again**, **Stop the build**.
6. **Limit.** When `spent_usd` reaches the limit, the build waits ("The spending limit is reached") with **Raise
   the limit** / **Stop**.
7. **Final review.** After the last milestone: a Reviewer task (read-only) checks the project against the idea and
   every "done when", and lists what is missing. Status `final_ready`; **Accept** → `completed`, or **Add
   milestones** (from the review's list or by hand) → back to `running`.

Pause stops starting new milestones (the current run keeps going; **Pause the run too** offers the run's own pause).
Cancel cancels the current run and the build. A user losing access, project deletion → builds cascade/stop.

## Routes

`GET/POST /projects/{id}/builds`, `GET /builds/{id}`, `PATCH /builds/{id}` (title, stop mode, limit, pending
milestones; send `version`, 409 when stale), `POST /builds/{id}/approve-plan | replan | pause | resume | cancel |
continue | milestones/{key}/retry | milestones/{key}/skip | accept | add-milestones`. Viewer can read; contributor
acts; owner of the build or maintainer can cancel. Lockdown and scoping tests get the new routes.

## Screens

- Project page → new **Builds** tab, plus "Build a project" on the Workflows page. Start form in plain words.
- Build page: the idea at the top; a vertical connected flow (Plan → milestones → Final review) with each box's state
  (waiting / running / done / needs you), its spend and time; clicking a milestone opens its run canvas. A banner
  says plainly when it waits for you and what to do, with the buttons above. Edit milestones in place (pending
  only). Technical ids under **Details**.
- Home "Waiting for you" and the notifications include builds that wait.
- README: section, upgrade note (0027, backup), "Check on a real run" item: a real small project built end to end.

## Rulings (designer, 2026-12-02, after the builder check; these override anything above)

1. **Which workflow, on which project.** This phase offers only the built-in templates **Planned change** (default),
   **Software change** and **UI change**; custom saved workflows are a later phase (`workflow_id` column becomes
   `template` (string)). At Start the build:
   - makes sure the project has its own agents for each role the template names (Planner, Builder, Reviewer):
     an agent with that name and `project_id` = the build's project; missing ones are created from the presets with
     that project, `requires_approval` false, and listed on the build page;
   - saves one hidden `Workflow` row for the build (new nullable column `workflows.build_id`; hidden from the
     Workflows list and from export) whose stages are the template with agents referenced **by id** and every gate
     given `"project": <build project>`. Each milestone run is a run of that row (`WorkflowRun.workflow_id` stays
     required).
2. **The test step.** The plan step also proposes a `test_command` (one line) beside the milestones; the owner can
   edit it when approving the plan. The hidden workflow's gate uses it. Milestone 1 runs **without** the test step
   when the project folder was empty at Start (that milestone sets the project up; its "done when" must say the
   test command runs). An empty `test_command` → the build drops the test step from every run and the build page
   says "No tests are run".
3. **What the build approves.** Only **approval steps** of its own runs (`waiting_approval`), and only in `ends` /
   `milestone` mode. Never tasks waiting for approval (agent `requires_approval`, critical risk, fix-it tasks), never
   co-guard asks, never "Allow and run". Those wait for a person; the build page shows "A step needs you" and links
   to it.
4. **Approve when reached.** In `ends` / `milestone` mode the build approves an approval step when reached even
   when the template does not allow approving ahead (the owner's recorded choice). Those runs are left out of Home
   "Waiting for you"; in `every_approval` mode they show as today.
5. **Acting user.** The build acts as its creator (`created_by` on runs and tasks; approvals logged
   "<name> (through the project build)"). Every driver tick checks the creator is active and still contributor on
   the project; if not, the build waits ("The person who started this build can no longer work on this project")
   and another contributor can press **Take over** (becomes the acting user, logged).
6. **Spend.** `spent_usd` is worked out live each tick: planning task + every milestone run's spend (the runner's
   own spend function) + final review task. Checked each tick; a milestone run's own budget is fixed at its start
   to min(template budget, what is left).
7. **Driver.** The same runner loop: one more query per tick for builds in `planning, running, final_review`;
   per-build lock in the same lock map under key `build:<id>`; planning and final tasks are watched by their task
   status. Single process, like the rest of the app.
8. **Plan format.** Reuse the import rule: exactly one ```json block, an object
   `{"test_command": str, "milestones": [{"title","goal","done_when"}]}`; anything else is "could not be read".

## Left to the builder

Exact prompt wording; component split; how the summary is picked when a custom workflow has no review stage (use
the last agent stage's output).

## Rulings (designer, 2026-12-02, after Task 2)

9. **No accidental "critical" on every step.** The keyword risk check (`task_service._CRITICAL_PATTERNS`) stays
   unchanged. The build's hidden workflow replaces the template commit note ("Do not merge or push", which trips
   the check) with "Commit on the current branch. A person publishes the work later." Instead, every task the build
   starts (planning, milestone run tasks, final review) carries `Bash(git push:*)` and `Bash(git merge:*)` in
   `--disallowedTools`, so publishing stays a person's step by tool, not by prompt. The planning prompt asks for
   milestones about building and testing only, leaving publishing and deploying out. If the idea or a milestone
   itself mentions a risky word, that step still waits for a person (shown under "A step needs you") — by design.
10. **Spend is never lost.** The build keeps every planning and final-review task id it ever started
    (`past_task_ids`), and `build_spent` counts them all.
11. **Few writes, few 409s.** The driver writes a build only when its state changes (status, a milestone's
    status/run/summary, waiting reason, log line). Spend is worked out when the build is read and when the limit
    is checked; `spent_usd` is stored only when the build finishes or waits.
