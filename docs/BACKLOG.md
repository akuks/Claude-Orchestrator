# Backlog

Everything that is known, not built yet, or left over from earlier work, in one place.
Items left over from a phase were noted when that phase merged and have not all been re-checked since; check before starting one.
When an item is done, delete it here in the same pull request.

## 1. Now: small fixes left over from recent work

From project builds (PR #41):
- [ ] Small screen polish on the build page and Home, stopped/cancelled box states, untested header buttons.

## 2. Next: features

- [ ] **Milestones side by side** in a project build. Risky: two agents can edit the same files. Wait until builds have been tried for real.

## 3. Needs a decision from the owner

- [ ] **P3 council** (several agents debate a decision). The question is cost; forge never built it.
- [ ] **P7 secrets by name** (agents ask for a secret by name and never see its value). Needs a short test with the real Claude CLI first.

## 4. Needs a run with the real Claude (the owner runs these)

- [ ] README "Check on a real run" item 19: build a small project end to end.
- [ ] README item 20: pause and resume with the real Claude; check how `claude` exits when it is stopped.
- [ ] Not yet checked against the real CLI: per-message usage and price estimate (3b), "Ask about this run" output fields and tools really off (3c), notes reaching the model before edits (4a), suggestion and lesson output (4b), deny wording reaching the model (4c), checks against a real project (5a), plan-limit signals (7c), personal preferences in the prompt (8b), the default code-map build command (6b), connected tools and MCP servers (#26).

## 5. Later: smaller known gaps, by area

Workflow runs and checks:
- [ ] Side-by-side agents in one step can together go over the spending limit (5c).
- [ ] A raise of exactly one cent can be refused (rounding) (5c).
- [ ] A cancelled step that had been paused and resumed shows only its last part's cost on its usage row (the step total is right).
- [ ] An old failure reason stays after cancelling a run that was waiting on its budget (5c).
- [ ] An exported fix-it agent is saved as an id, so importing on another server fails (5c).
- [ ] `{{prev}}` and `{{stageN.name}}` can carry check summaries across projects (5a, 5c).
- [ ] Retry can race with stopping the other branches (7b); two agents in one project share the folder (7b).
- [ ] A reject reason made only of control characters answers 409 (5a); the screen's check-command test is stricter than the server's (5a).
- [ ] Checks aren't sandboxed: plain `ssh` in a check still sees `~/.ssh` (5a).
- [ ] Critical-path risk is a plain text match, so short prefixes match too much (5c).
- [ ] A project build from a saved workflow refuses to start when a check's fix-it agent belongs to another project, because the build moves every check onto its own project.
- [ ] A build from a saved workflow reads the workflow's description live for its planning prompt (no copy is kept), so Plan again after an edit uses the new description, or "a saved workflow" once it is deleted.

- [ ] Builds from a saved workflow: the per-tick access check loads every agent with a project (select only the pinned ids); "can no longer work on this project" is misleading when the lost role is on the workflow's agents' project; a title or test-command edit that fails the stage check gives no hint until the next milestone.

Launch list, decisions, helpers:
- [ ] Admin adding a launch item to a project that doesn't exist gets a 500 (5b); edits are lost after a restart recovery (5b); the modal forgets the item after a failed create (5b).
- [ ] No "Suggest" button for people, REST only (4b); the Decisions badge only refreshes when the project changes (4b); the 3-per-task and 50-pending caps can be passed by two requests at once (4b).
- [ ] Shell commands aren't checked against outside-CAN or wildcard CANNOT globs, only file tools are (4c).
- [ ] No notes before shell-command edits (4a); "Make this a rule" is a text match (4a).

Code map, database tab, health:
- [ ] Database tab doesn't read code migrations (Alembic, Django, Rails, Prisma), so this project shows an empty tab (6c).
- [ ] Code-map: amber dot for "built without history"; no log line when matching stops with zero matches; large decision sets hit the call budget (6b).
- [ ] Health checks don't stop grandchild processes; the first skill-pack update has no size cap; `GET /skills` runs git per pack (6a).

Guard and tool folders:
- [ ] The guard is a seatbelt: archive and copy tools (`tar -C`, `unzip`, `rsync`), inline scripts and unknown variables can still put files above the tool folders (#26).
