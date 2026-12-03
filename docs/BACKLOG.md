# Backlog

Everything that is known, not built yet, or left over from earlier work, in one place.
Items left over from a phase were noted when that phase merged and have not all been re-checked since; check before starting one.
When an item is done, delete it here in the same pull request.

## 1. Now: small fixes left over from recent work

From pause and resume (PR #42):
- [ ] A Cancel that lands while a paused step's row is being saved can still leave that step stuck as "paused" (a very short window).
- [ ] For one moment right after Resume, a run with side-by-side steps doesn't count the resumed steps' spending limits when it checks the budget.
- [ ] A resumed step's usage row shows only what it spent since Resume (the step total and run budget are right).
- [ ] Pause then Resume pressed almost at once (only possible through the API, not the screen) can let the pause's clean-up act on the resumed run.

From project builds (PR #41):
- [ ] Small screen polish on the build page and Home, stopped/cancelled box states, untested header buttons.
- [ ] Retry on a build's run that hasn't failed answers 400 before the 409 "use Try again on the build page".

## 2. Next: features

- [ ] **Your own saved workflows can drive a project build** (today only the built-in templates can).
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
- [ ] An old failure reason stays after cancelling a run that was waiting on its budget (5c).
- [ ] An exported fix-it agent is saved as an id, so importing on another server fails (5c).
- [ ] `{{prev}}` and `{{stageN.name}}` can carry check summaries across projects (5a, 5c).
- [ ] Retry can race with stopping the other branches (7b); two agents in one project share the folder (7b).
- [ ] A reject reason made only of control characters answers 409 (5a); the screen's check-command test is stricter than the server's (5a).
- [ ] Checks aren't sandboxed: plain `ssh` in a check still sees `~/.ssh` (5a).
- [ ] Critical-path risk is a plain text match, so short prefixes match too much (5c).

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
