# Disk Growth Check Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A weekly Orchestrator schedule that measures disk growth on this Mac, explains it in a report, and moves to the Trash only the exact items the owner approves.

**Architecture:** Two stdlib-only Python scripts in `ops/disk-check/`: `disk_check.py` (read-only measuring and comparing) and `trash_items.py` (moves approved paths to `~/.Trash` with safety checks). An Orchestrator schedule (existing feature, no backend change) runs an agent with the prompt in `ops/disk-check/PROMPT.md`; its final question lands in the Questions inbox and the answer's follow-up step calls `trash_items.py`.

**Tech Stack:** Python 3 standard library, `unittest`; Orchestrator REST API (`POST /schedules`).

**Spec:** `docs/superpowers/specs/2026-12-22-disk-growth-check-design.md`

## Global Constraints
- Nothing is deleted or moved unless the owner approved that exact path. Move to `~/.Trash`, never `rm`.
- Never touch anything outside the configured roots; never touch `backend/*.db`, `backend/.env`, `.secret.key`, `~/.claude/settings*.json`.
- Roots default: `~/Projects/Work`, `~/.claude`, `~/Downloads`, `~/Library/Caches`. Folder depth 3. Big file threshold 100 MB. Top lists: 20.
- Schedule: name "Disk growth check", cron `0 9 * * 1`, project Claude-Orchestrator (`5f3cfe7343204c34b8d5bb47a8b675da`), model `sonnet`, max_turns 25.
- Snapshots and reports are gitignored (`ops/disk-check/snapshots/`, `ops/disk-check/reports/`); scripts, config, prompt, tests are committed.
- Do not follow symlinks; skip unreadable entries and list them; never fail the whole run on one path.

## Review Focus
- A path that disappeared between the report and the approval: `trash_items.py` skips it and says so (test in Task 2).
- An approved path that is a root itself, outside every root, or reached through `..`/symlink: refused (tests in Task 2).
- Same file name already in `~/.Trash`: moved with a unique suffix, nothing overwritten (test in Task 2).
- First run with no earlier snapshot: report shows "baseline" and empty growth, not an error (test in Task 1).
- A permission-denied folder (e.g. parts of `~/Library/Caches`): listed under `skipped`, run continues (test in Task 1).

---

### Task 1: Measuring script

**Files:**
- Create: `ops/disk-check/disk_check.py`, `ops/disk-check/config.json`, `ops/disk-check/test_disk_check.py`
- Modify: `.gitignore` (add `ops/disk-check/snapshots/` and `ops/disk-check/reports/`)

**Interfaces:**
- Produces:
  - `scan(roots: list[str], depth: int, big_file_bytes: int) -> dict` returning `{"sizes": {path: bytes}, "big_files": {path: bytes}, "skipped": [path]}`; `sizes` holds every folder from each root down to `depth` levels (root is level 0).
  - `compare(old: dict | None, new: dict, top: int) -> dict` returning `{"baseline": bool, "growers": [{"path","before","after","change"}], "largest": [{"path","bytes"}], "new_big_files": [{"path","bytes"}]}`; growers sorted by `change` desc, only `change > 0`.
  - CLI: `python3 disk_check.py [--config PATH] [--snapshots DIR]` prints one JSON object `{"date","free_bytes","baseline","growers","largest","new_big_files","skipped"}` and writes `snapshots/YYYY-MM-DD.json`; compares with the newest earlier snapshot file.

- [ ] **Step 1: Write the failing tests** in `test_disk_check.py` (`unittest`, temp dirs):
  - `test_scan_sizes_nested`: root with `a/b/f` (1000 bytes) and `a/g` (500) → `sizes[root/a] == 1500`, `sizes[root/a/b] == 1000`.
  - `test_scan_depth_limit`: folder at level 4 not a key in `sizes`, but its bytes counted in its level-3 parent.
  - `test_scan_big_file`: a sparse/real file ≥ threshold (use threshold 1000 in the test) appears in `big_files`.
  - `test_scan_skips_symlink`: symlink to a 5000-byte file outside root adds 0 bytes.
  - `test_scan_unreadable_dir`: dir with mode 000 → in `skipped`, no exception (skip if running as root).
  - `test_compare_baseline`: `compare(None, new, 20)["baseline"] is True` and `growers == []`.
  - `test_compare_growth_order`: two paths grow by 10 and 300 → first grower change 300; shrunk path absent.
  - `test_compare_new_big_file`: file in new `big_files` but not old → in `new_big_files`.
- [ ] **Step 2:** `cd ops/disk-check && python3 -m unittest test_disk_check -v` → fails (module missing).
- [ ] **Step 3:** Implement with `os.scandir` + `stat(follow_symlinks=False)`, using allocated size `st_blocks*512` where available. Free space via `shutil.disk_usage(Path.home())`. `config.json` holds `roots`, `depth: 3`, `big_file_mb: 100`, `top: 20`; `~` expanded.
- [ ] **Step 4:** tests pass; then `python3 ops/disk-check/disk_check.py | python3 -m json.tool | head -40` runs on the real Mac, prints `"baseline": true`, writes today's snapshot. Note the run time in the commit message.
- [ ] **Step 5:** `git add ops/disk-check/disk_check.py ops/disk-check/config.json ops/disk-check/test_disk_check.py .gitignore && git commit -m "feat(ops): disk growth measuring script"`

### Task 2: Trash script for approved items

**Files:**
- Create: `ops/disk-check/trash_items.py`, `ops/disk-check/test_trash_items.py`

**Interfaces:**
- Consumes: `config.json` roots (Task 1).
- Produces:
  - `trash(paths: list[str], roots: list[str], trash_dir: str) -> dict` returning `{"moved": [{"path","to","bytes"}], "refused": [{"path","reason"}], "missing": [path], "freed_bytes": int}`.
  - CLI: `python3 trash_items.py PATH [PATH ...]` (trash dir `~/.Trash`, roots from `config.json`), prints that JSON, exit 0 even when some are refused.

- [ ] **Step 1: Write the failing tests** (temp roots and temp trash dir):
  - `test_moves_approved_file`: file inside root → in `moved`, gone from source, present in trash, `freed_bytes > 0`.
  - `test_missing_path`: nonexistent path → in `missing`, nothing else changes.
  - `test_refuses_outside_root`: path in another temp dir → `refused` with reason `outside roots`.
  - `test_refuses_root_itself`: a root → `refused`, reason `is a root`.
  - `test_refuses_dotdot_and_symlink`: `root/x/../../other` and a symlink inside root pointing outside → both `refused` (resolve with `os.path.realpath` before the root check).
  - `test_refuses_protected`: a path ending `backend/.env`, `.secret.key`, `claude_orchestrator.db` → `refused`, reason `protected`.
  - `test_name_clash_in_trash`: same name already in trash → moved as `name (1)`, existing file unchanged.
- [ ] **Step 2:** `python3 -m unittest test_trash_items -v` → fails.
- [ ] **Step 3:** Implement with `shutil.move`; protected names: `.env`, `.secret.key`, `*.db`, `settings.json`, `settings.local.json`.
- [ ] **Step 4:** both test files pass: `cd ops/disk-check && python3 -m unittest -v`.
- [ ] **Step 5:** `git add ops/disk-check/trash_items.py ops/disk-check/test_trash_items.py && git commit -m "feat(ops): move owner-approved items to the Trash"`

### Task 3: Prompt, schedule and first real run

**Files:**
- Create: `ops/disk-check/PROMPT.md`, `ops/disk-check/README.md` (what it does, how to approve, how to run by hand, how to change roots)

**Interfaces:**
- Consumes: Task 1 CLI, Task 2 CLI.

- [ ] **Step 1:** Write `PROMPT.md`. The agent must:
  1. Run `python3 /Users/ashutosh/Projects/Work/Claude-Orchestrator/ops/disk-check/disk_check.py`.
  2. Write `ops/disk-check/reports/YYYY-MM-DD.md`: free space; top growers and largest items as a table with plain-language "what it is", "why it grows", "safe to remove: yes / no / ask you", "how to get it back"; skipped folders; on a baseline run say growth starts next week.
  3. Not delete, move or edit anything outside `ops/disk-check/`.
  4. End its reply with one numbered question: candidate paths (only "safe: yes" or "ask you"), and "Reply with the numbers to move to the Trash, or none."
  5. In the follow-up step after the answer: run `trash_items.py` with exactly the paths of the numbers given, nothing else; report moved, refused, missing and space freed; on "none" do nothing.
- [ ] **Step 2:** Create the schedule via `POST /schedules` with the Global Constraints values, `prompt` = contents of `PROMPT.md`, `enabled: true`, `notify: "on_failure"`. Verify `GET /schedules` shows it with `next_run_at` on the next Monday 09:00.
- [ ] **Step 3:** Run it once now (`POST /schedules/{id}/run` if available, else a one-off task with the same prompt in the project). Check: report file exists, a question is in `GET /questions?status=open`, `git status` shows no change outside `ops/disk-check/reports` and `snapshots`. Dismiss or answer "none" to the question; nothing is moved.
- [ ] **Step 4:** `git add ops/disk-check/PROMPT.md ops/disk-check/README.md && git commit -m "docs(ops): disk growth check prompt and README"`
