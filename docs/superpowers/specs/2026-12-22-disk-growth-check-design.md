# Disk growth check (scheduled, report-only, delete on approval)

Date: 2026-12-22 · Status: draft for owner approval

## Intent
The owner wants to know which files and folders on this Mac fill the disk fastest, so they can clear them
before space runs out. They clear things themselves, or approve specific items for Claude to remove.
**Nothing is ever deleted without the owner's explicit approval of that exact item.**

## Goals
- A weekly report: biggest growth since the last run, biggest items now, what each is, and whether it is safe to remove.
- Exact, repeatable sizes (same method every run).
- An approval step inside the Orchestrator (Questions inbox) for anything to remove.

## Non-goals
- No automatic cleanup, no "delete everything older than N days" rules.
- No checking the Canonizer server (this Mac only).
- No new Orchestrator feature: it uses the existing schedules and Questions inbox.

## Anti-goals (failure even if it works)
- Deleting or moving anything the owner did not approve by exact path.
- Permanent deletion (`rm`) when moving to the Trash would do.
- Touching anything outside the scanned folders, or the Orchestrator's own database or config.

## Approaches
- **A. Script measures, scheduled agent explains (chosen).** Exact sizes from a script; the agent only reads its
  output and writes the report. Cheap per run (cents), consistent numbers, approvals in the app.
- B. Agent alone: no script, but costlier and its numbers may differ run to run.
- C. Script + macOS launchd, no Orchestrator: cheapest, but bare numbers and no approval flow.

## Design
1. **Script** `ops/disk-check/disk_check.py` (Python 3, standard library only, read-only):
   - Scans the roots in `ops/disk-check/config.json` (default: `~/Projects/Work`, `~/.claude`, `~/Downloads`,
     `~/Library/Caches`). Sizes each folder to depth 3 and lists any single file over 100 MB.
   - Saves a snapshot to `ops/disk-check/snapshots/YYYY-MM-DD.json` and compares with the newest earlier one.
   - Prints JSON: free disk space, top 20 growers (path, size then, size now, change), top 20 largest items,
     new items over 100 MB. Skips folders it cannot read and lists them, never fails the run on one.
   - Snapshots are gitignored (they hold this machine's paths); the script and config are committed.
2. **Schedule** in the Orchestrator, project Claude-Orchestrator: "Disk growth check", Mondays 09:00, normal priority.
   Prompt: run the script, write the report to `ops/disk-check/reports/YYYY-MM-DD.md` in plain words (what each
   top item is, why it grows, safe to remove yes/no/ask, how to recover it), and end with one question listing the
   candidate paths as numbered options. It must not delete, move or edit anything outside `ops/disk-check/`.
3. **Approval:** the final question lands in the Questions inbox. The owner answers with the item numbers (or
   "none"). The follow-up step moves only those exact paths to `~/.Trash`, after re-checking each still exists and
   lies inside a scanned root; anything else it refuses and reports. It reports what moved and the space freed.
   The owner can also just clear things by hand and ignore the question.

## Calls I made (owner can change)
- Weekly on Mondays 09:00; roots and thresholds as above, editable in `config.json`.
- Move to Trash, never `rm`; files stay recoverable until the Trash is emptied.
- First run creates the baseline; growth appears from the second run.

## Left to the builder
- Exact report layout; how the script handles symlinks (do not follow) and iCloud placeholders (skip).
