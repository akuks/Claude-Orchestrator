# Backlog batch 2: small known gaps

These are small, safe fixes taken from docs/BACKLOG.md section 5 ("Later"). Most of the items were noted when a
phase merged and have not been checked since. For each item, the first step is to reproduce it with a failing
test. If an item cannot be reproduced, it is reported as "not reproduced", its backlog line is removed, and no
code changes for it.

There is no migration in this batch. Built-in behaviour outside each item stays the same.

## Items

A. **One-cent raise refused (5c).**
   - Current behaviour: raising a run's budget by exactly $0.01 can be refused because of float rounding.
   - Expected: compare in whole cents, rounding each amount to 2 decimals before comparing, so a raise of $0.01
     or more is accepted.

B. **Old failure reason after cancel (5c).**
   - Current behaviour: cancelling a run that was waiting on its budget keeps the old "waiting on budget" or
     failure reason on the run.
   - Expected: a cancelled run shows only the cancel reason, and the stale reason is cleared.

C. **Reject reason of only control characters (5a).**
   - Current behaviour: rejecting a gate or approval with a reason made only of control characters answers 409.
   - Expected: the reason is cleaned, as it already is, and when nothing is left it is treated the same as an
     empty reason.
     - If an empty reason is allowed, the rejection goes through with no reason.
     - If an empty reason is refused, the answer is 400 with the same plain sentence an empty reason gets.

D. **Launch item for a project that doesn't exist (5b).**
   - Current behaviour: an admin adding a launch item to a project that doesn't exist gets a 500.
   - Expected: 404 "Project not found".

E. **Usage row of a cancelled step that had been paused and resumed.**
   - Current behaviour: the usage row shows only the cost of the last part.
   - Expected: when such a step ends cancelled, its usage row also includes `spent_before`, once. This covers
     `_end_cancelled_queued` and the cancelled branch of `_stop_for_pause`.
   - Use the same approach the finish path uses (fix C of batch 1): a plain assignment in the same commit that
     sets `spent_before` to 0.

F. **Saved-workflow build follow-ups.** These are the three items on one backlog line.
   1. **Lighter per-tick check.** When every agent reference is an id, which is always true for a pinned copy,
      the per-tick access check selects only those agents (`Agent.id.in_(ids)`) instead of every agent that has
      a project.
   2. **Clearer message when the lost role is on another project.** When the acting person lost their role on
      a project that one of the workflow's agents belongs to, rather than on the build's own project, the build
      waits with this reason: "<name> can no longer use the agents this build's workflow needs (they need a
      contributor role on every project those agents belong to)". Use the same wording style as the existing
      CREATOR_LOST message, and the same "<name>" placeholder it uses.
   3. **A hint on edit.** When a title or test-command edit on a custom build fails the stage check, the edit
      still goes through, and the build log gets one line: "The workflow's steps no longer check out: <problem>.
      The next milestone will fail to start until this is fixed."

## Not in this batch

The other "Later" items: side-by-side spending, the fix-it agent export id, carrying `{{prev}}` across projects,
sandboxing, the critical-path matching, launch-list edits lost after a restart, the modal forgetting the item, and
the Decisions badge. Several of these need design choices, or are bigger than this batch.

## Done means

- Each item has a failing test first, then the fix.
- Each fixed or not-reproduced item is removed from docs/BACKLOG.md.
- The full backend suite and vitest pass.
