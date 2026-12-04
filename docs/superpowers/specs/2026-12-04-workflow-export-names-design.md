# Workflow export by name

## Why

An exported workflow stores agents and projects by their internal id. When it is imported on another server,
those ids don't exist there, so the import fails. This shows up most with a check step's fix-it agent: the
backlog item is "An exported fix-it agent is saved as an id, so importing on another server fails (5c)". The
same problem affects step agents and a check's project.

## Goal

A workflow exported from one server imports on another server that has agents and projects with the same
names. Importing on the same server keeps working exactly as before.

## Design

### Export (`workflow_templates.export_markdown`, called from the export route)

The export route resolves ids to names before writing the JSON. These references change:
- **Step agents** (`items[].agent`): when the value is an existing agent's id, write that agent's name.
- **A check's fix-it agent** (`fix.agent`): when the value is an existing agent's id, write that agent's name.
- **A check's project** (`project`): when the value is an existing project's id, write that project's name.

A value that is not a known id is written as it is: it is already a name, or it refers to something that has
been deleted. Nothing else in the document changes.

Export keeps working without a database session for callers that only need the text. Do the resolving in the
route, or in a helper the route calls, and pass the resolved stages into the export.

### Import (`spec.validate_stages` / `_project`, `_fix`; step agents as today)

- **A check's project:** look it up by id first. If no project has that id, look for exactly one project with
  that exact name.
  - No match: "Step '<name>': unknown project <ref>" (the current wording).
  - Two or more projects with that name: "Step '<name>': project name <ref> is ambiguous, use its id".
  - What gets stored is the resolved project id, as today.
- **Fix-it agent:** `_fix` already resolves a name inside the check's project, and it works once the project
  resolves. Keep it as it is.
- **Step agents:** names are already accepted when a workflow is saved and resolved when it runs. Keep that
  as it is.

The import resolving names applies wherever `validate_stages` runs: save, import and build. A saved workflow
whose check project is written by name now saves with the id. That is a small new allowance, and it is
consistent with how fix-it agents already work.

### Screens

None. The export download and the import box keep working as they are.

## Tests

- An export of a workflow with id references contains names, not ids.
- That export, imported after its agents and project are renamed to new ids, fails. The same export imported
  on a second "server", simulated by deleting the originals and creating same-name agents and a same-name
  project with new ids, succeeds and stores the new ids.
- An ambiguous project name gives the new message, and an unknown one gives the current message.
- Exporting and then importing on the same server round-trips to the same ids.
- An export of a reference to a deleted agent writes the raw value, and the import then fails with the
  current "unknown" message.

## Not in scope

Exporting the agents themselves alongside the workflow.
