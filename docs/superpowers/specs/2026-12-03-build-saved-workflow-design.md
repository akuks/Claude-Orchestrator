# A project build driven by your own saved workflow

## Why

Today a project build runs each milestone through one of three built-in templates (Planned change, Software
change, UI change). People who have tuned their own saved workflow (their own agents, prompts, checks) cannot
use it for a build. This was parked in the 9a design (ruling 1: "custom saved workflows are a later phase").

## Goals

- At Start, a person can pick **one of the saved workflows** instead of a built-in template.
- Every milestone runs as a run of that workflow, with the milestone text as the run input, exactly like a
  built-in build.
- The build keeps working if the saved workflow is later edited or deleted.

## Non-goals

- Changing a running build's workflow.
- Milestones side by side (separate backlog item).
- New agent roles for planning or the final review: those stay the project's Planner and Reviewer.

## Anti-goals

- A build silently running something other than what the person picked.
- A milestone run that never receives its milestone text (a workflow that never uses `{{input}}`).

## Approaches considered

1. **Read the saved workflow live at every milestone.** Edits mid-build would change later milestones, and a
   deleted workflow would break the build. Rejected (anti-goal 1).
2. **Copy the saved workflow's stages into the build at Start (chosen).** The build owns a snapshot. Every later
   milestone uses the snapshot. Cost: a small migration for two columns.
3. **Store `template = "workflow:<id>"` with no snapshot.** No migration, but has approach 1's problems.

## Design

### Data (migration 0029)

On `project_builds`, add:
- `source_workflow_id` (String(32), nullable): the saved workflow that was picked. Kept for display only, with
  no foreign key, so deleting the workflow is allowed.
- `source_name` (String(200), nullable): its name at Start.
- `source_stages` (JSON, nullable): its stages at Start.
- `source_budget_usd` (Float, nullable): its per-run budget at Start.

`template` stays as it is. A build from a saved workflow stores `template = "custom"`, which is added to the
accepted values only for this path. It cannot be picked from the template radio by name.

### API

`POST /projects/{id}/builds` takes a new optional `workflow_id`.
- When it is set, `template` is ignored.
- The workflow must be a saved one (not a build's hidden row). Otherwise the call answers 404
  "Workflow not found".
- At least one agent step's prompt must contain `{{input}}`. Otherwise the call answers 400
  "This workflow never uses the run input ({{input}}), so a milestone's text would never reach it."
- Its stages must validate (`spec.validate_stages` and `flowgraph.validate`), as they do for a run. Otherwise
  the call answers 400 with the problems.

The build output gains `source_workflow_id` and `source_name`.

### Building the hidden workflow row (`make_build_workflow` / `build_stages`)

For a custom build, the stages come from `source_stages`, with the same changes a built-in build gets:
- **Agents.** Agent steps keep the agents the saved workflow names. Each is resolved to an id, by name or id,
  as a run resolves them. An agent that no longer exists makes the milestone fail to start with the
  validation message. This is the existing "Milestone N could not start: …" path.
- **Gates.** Every gate gets `"project": <build project>`.
- **Tests.** A gate named exactly `Test` gets `run = [test_command]`. It is left out when there are no tests
  (first milestone of an empty folder, or no test command). Other gates stay as the person wrote them.
- **Prompts.** The commit-note replacement is skipped: the person's prompts are used as written.
  `NO_PUBLISH` still applies to every build task, because the worker adds it.
- **Budget.** The hidden row's `budget_usd` is `source_budget_usd`. Each milestone run is capped by the smaller
  of this and what is left of the build budget (`_cap` already does this).
- **Name.** The name is `f"{source_name} (build: {title})"`.

`ensure_agents` for a custom build only makes sure of `BUILD_ROLES` (Planner, Reviewer), which the planning task
and the final review need. The saved workflow's own agents are used as they are; no copies are made.

### Planning prompt

`plan_prompt` names the workflow. For a custom build it uses `source_name`, and the saved workflow's
description when it has one. Otherwise it says "a saved workflow".

### Screens

- **StartBuild.** A fourth radio option, "One of your saved workflows". When it is picked, a Select lists
  `GET /workflows`, showing name and description, and the hint says: "Each milestone runs through this
  workflow. The build keeps a copy, so later edits to the workflow don't change this build." Start sends
  `workflow_id` and leaves `template` out.
  - Start is disabled until a workflow is picked.
  - When the list is empty, the option is disabled with "You have no saved workflows yet".
- **BuildPage.** "Kind" shows `source_name` (plain words) for a custom build. Under Details, it shows the source
  workflow id.

### Errors (plain words)

- The picked workflow was deleted between list and Start: 404 "Workflow not found". The form shows "That
  workflow no longer exists. Pick another."
- An agent in the copy was deleted mid-build: the milestone fails with "Milestone N could not start: Unknown
  agent …". The build waits on the failed milestone like any other failure (Retry / Skip / Stop).

## Left to the builder

- Exact component layout and test names.
- Where the `{{input}}` check lives (a small helper next to `spec`).
- README: one line in the builds section, and the migration 0029 note.
