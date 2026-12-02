# Phase 9a Implementation Plan — build a whole project

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A project build: idea → approved milestones → one ordinary workflow run per milestone, in order, on one project → final review, with a "Stop for me" setting.

**Architecture:** `project_builds` table + `workflows.build_id` (migration 0027); `app/builds/` (`plan.py` parse/prompt, `setup.py` agents + hidden workflow, `driver.py` the tick, `service.py` actions); routes in `app/routers/builds.py`; the workflow runner loop calls the build driver each tick; a Builds tab and build page in the UI.

**Tech Stack:** FastAPI, async SQLAlchemy, Alembic, pytest (SQLite, mock `claude`), React 18 + antd 5 + vitest.

**Spec:** `docs/superpowers/specs/2026-12-02-project-builds-phase9a-design.md` — binding. Its **Rulings** section overrides the sections above it (template not workflow_id; hidden workflow; what the build approves; acting user; live spend; plan JSON shape).

## Global Constraints
- **Commands.** Backend from `backend/`: `env -u CO_DATABASE_URL /Users/ashutosh/Projects/Work/Claude-Orchestrator/backend/.venv/bin/python -m pytest -o addopts="" -q -p no:cacheprovider <paths>`. Frontend: `npx vitest run --maxWorkers=2 --minWorkers=1 <files>` (add `--testTimeout=30000` for WorkflowsView under load), `npm run build`.
- **Hard rules.** No Postgres server. Never run the real `claude`, npm/npx with a package, or the app; never ports 8200/5200 (scratch 8336/5336/9336, and stop any server you start before reporting). Install nothing. Migration `0027` (`down_revision "0026"`), idempotent like 0026. Lockdown and scoping-coverage tests stay exact (add new routes with reasons, never loosen).
- **Limits (spec):** title 1–120; goal ≤ 20,000; 1–20 milestones; milestone title 1–120, goal ≤ 4,000, done_when ≤ 1,000, summary ≤ 4,000; plan_raw ≤ 60,000; "Done so far" ≤ 12,000 chars; log newest 200; stop modes `ends|milestone|every_approval` (default `milestone`); templates `planned` (default), `software`, `ui`.
- **Safety (spec ruling 3):** the build approves only approval steps of its own runs in `ends`/`milestone`; never tasks awaiting approval, co-guard asks, or "Allow and run".
- **Plain words** on screens; ids and raw text under **Details**.
- **Commits.** No trailers; by path; never `.superpowers/`; never `git stash`.

## Review Focus
1. **Restart mid-build** (server stops while a milestone run is starting or running) → no duplicate run for a milestone, the build carries on after restart (Task 2: test creating the run and setting `run_id` in one transaction; a second tick never starts a second run).
2. **Stale or concurrent edits** (two people edit pending milestones; editing a milestone that just started) → 409, never a lost edit or an edit to a running/done milestone (Task 1).
3. **Hostile or broken planner output** (no JSON, two blocks, 0 or 25 milestones, huge fields, extra keys) → "could not be read" or clean rejection, never a 500 or a partial plan (Task 1).
4. **The creator loses access / is disabled mid-build** → build waits with the plain reason; Take over by another contributor works; a viewer cannot act (Task 2).
5. **Spending limit crossed during a milestone** → build waits; the next milestone does not start; raising the limit continues (Task 2).

### Task 1: Data, plan and actions (backend)
**Files:** `backend/app/models.py` (ProjectBuild, `Workflow.build_id`), `backend/migrations/versions/0027_project_builds.py`, new `backend/app/builds/{__init__,plan,setup,service}.py`, new `backend/app/routers/builds.py`, `backend/app/main.py`, Workflows list/export filter (`build_id IS NULL`), `backend/tests/test_lockdown.py`, `test_scoping_coverage.py`, new `backend/tests/test_builds_plan.py`, `test_builds_api.py`.

**Interfaces — Produces:**
- `plan.parse_plan(text: str) -> tuple[dict | None, str | None]` → (`{"test_command": str, "milestones": [{"title","goal","done_when"}]}`, error words); exactly one ```json block (reuse the import rule).
- `plan.plan_prompt(build) -> str`, `plan.milestone_input(build, index: int) -> str` (idea, goal, done when, "Done so far", "Still to come").
- `setup.ensure_agents(s, project_id, template_key, user) -> dict[str, Agent]`, `setup.make_build_workflow(s, build) -> Workflow` (hidden row; agents by id; gates `"project"` = build project; test step per spec ruling 2 via `include_tests: bool`).
- `service` actions used by the router and by Task 2: `start_build`, `approve_plan`, `replan`, `pause`, `resume`, `cancel`, `continue_build`, `retry_milestone`, `skip_milestone`, `accept`, `add_milestones`, `take_over`, `edit_build(version, …)`.
- Status and stop-mode constants in `app/builds/__init__.py`.

- [ ] Test-first: parse cases (Review Focus 3), start creates planning task + agents + no duplicate agents on a second build, approve-plan with edited milestones/test command, PATCH version 409, editing a non-pending milestone refused, viewer 403 / contributor ok / build owner or maintainer cancel, hidden workflow absent from the Workflows list and export, migration up/down. Run new tests, lockdown, scoping, workflows, migration tests, then the full suite once.
- [ ] Commit `feat(builds): project builds — plan, milestones and actions`.

### Task 2: The driver (backend)
**Files:** new `backend/app/builds/driver.py`, `backend/app/workflow_runner.py` (call `driver.tick_builds()` from the tick; `build:<id>` lock key), Home "Waiting for you" source (leave out runs whose build answers them), new `backend/tests/test_builds_driver.py`.

**Interfaces — Consumes:** Task 1's service, `setup`, `plan`. **Produces:** `driver.tick_builds() -> None`; `driver.build_spent(s, build) -> float`.

- [ ] Test-first with the mock `claude`: planning task done → `plan_ready` (bad text → `waiting` "The plan could not be read"); milestone runs start one at a time with the composed input and budget = min(template budget, left); `milestone` mode waits after each ("Milestone N is done — check it and continue"); `ends` mode approves approval steps when reached and logs "<name> (through the project build)"; `every_approval` leaves them to a person; a task awaiting approval is never approved by the build; failed run → milestone failed + build waits with Try again / Skip / Stop working; spend limit (Review Focus 5); restart idempotence (Review Focus 1); creator lost access + Take over (Review Focus 4); milestone 1 without the test step on an empty folder; final review → `final_ready`; accept → `completed`; add milestones → `running`; cancel cancels the active run. Full suite once.
- [ ] Commit `feat(builds): drive milestones through workflow runs`.

### Task 3: Screens and README
**Files:** new `frontend/src/components/builds/` (`BuildsTab.jsx`, `StartBuild.jsx`, `BuildPage.jsx` + tests), project page tab, Workflows page "Build a project", Home "Waiting for you", `frontend/src/api.js`, routes in `App.jsx`, `README.md` (section, upgrade note 0027 + backup, "Check on a real run" item 19: build a small real project end to end; Contents and "What it does" rows).

- [ ] Test-first: start form (plain words, defaults Planned change / after every milestone), plan review with edit/reorder/add/remove and test command, the vertical connected flow with states and spend, the "needs you" banner with the right buttons per reason, milestone box opens its run, Take over, viewer sees no action buttons, ids under Details. Tests + `npm run build`.
- [ ] Commits `feat(ui): build a whole project` and `docs(readme): project builds`.
