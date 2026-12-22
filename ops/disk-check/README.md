# Disk growth check

Finds what fills this Mac's disk fastest. It reports only; nothing is removed unless you approve it.

- **When:** every Monday 09:00 IST (cron `30 3 * * 1`; the scheduler runs in UTC), as the Orchestrator schedule "Disk growth check" (project Claude-Orchestrator).
- **What it reads:** the folders in `config.json` (`~/Projects/Work`, `~/.claude`, `~/Downloads`,
  `~/Library/Caches`), 3 levels deep, plus any single file over 100 MB.
- **Report:** `reports/YYYY-MM-DD.md` (not in git): growth since last week, biggest items, what each is and
  whether it is safe to remove. The first run only sets the starting point.
- **Approving:** the run ends with a numbered question in the Orchestrator's Questions inbox. Answer with the
  numbers to move to the Trash, or `none`. Only those exact paths move, to `~/.Trash`; to restore one, drag it back (Finder's "Put Back" does not work for them). Answers other than numbers or ranges like `3-6` move nothing.
  `trash_items.py` refuses anything outside the folders above, a top folder itself, symlinks, and anything that
  is or holds a protected file (any case: `.env*`, `*.db*`, `*.sqlite*`, keys, Claude settings, credentials), a git repository, or a folder it cannot fully read. You can also just clear things yourself.

## By hand

```
python3 ops/disk-check/disk_check.py              # measure, compare, save a snapshot
python3 ops/disk-check/trash_items.py PATH ...    # move approved paths to the Trash
cd ops/disk-check && python3 -m unittest -v       # tests
```

Change the folders or limits in `config.json`. Snapshots live in `snapshots/` (not in git).
