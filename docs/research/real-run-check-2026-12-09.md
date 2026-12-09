# Real-run check, 2026-12-09

The items in the README's "Check on a real run" section, run against the real
`claude` CLI 2.1.340 (Claude Code) on macOS, with `haiku` (claude-haiku-5-5).

| # | Item | Result |
|---|---|---|
| 1 | Token care | **Fixed (PR #50).** Before: the panel showed 42 output tokens for a run that used 1,420. After: the panel and Claude both show 605. The cost estimate now prices 1-hour cache writes at 2× input, which matches the real cost exactly. |
| 2 | Plan limits | **Fixed (PR #50).** The event arrives and `resetsAt` (seconds) was already read right. Usage is now read from the window and shows 58 %. A run that hits the limit was not tried. |
| 3 | Ask about this run | **Pass.** The JSON has `result` and `total_cost_usd`. Bash was really off: asked to write a file, it wrote nothing. |
| 4 | Decision memory | **Partly passes.** The agent saw D-001 before editing `calc.py`. Asked to break it, the agent made the edit first, then reverted it and filed a question. The end state is right, but it does not stop *before* the edit. |
| 5 | Suggested decisions | **Pass (after a run).** A committed change produced one sensible suggestion. No agent filed a suggestion on its own. Thread-close lessons were not seen. |
| 6 | Briefs | **Pass.** The agent kept to the brief. When made to try, the block message reached the model word for word ("…the task's brief says CANNOT change (README.md) (brief-scope)…") and it stopped. |
| 7 | Command gates | **Pass.** `python3 -m unittest` passed (exit 0). After a test was broken, it failed (exit 1) and stopped the run. |
| 8 | Workflow run control | **Pass.** An approval given ahead was used, and "Run again from here" re-ran the check. The project check lock was not tested. |
| 9 | Steps side by side | **Pass.** Two steps started together. When one failed, the other was stopped within a second. *Note:* two agents inside **one** step are not stopped: the run showed "failed" while the other agent ran on for about 70 s. |
| 10 | Code map | **npm part fixed (PR #50).** Not built end to end here: the jspark-forge plugin's code-map tool was already running on this machine with a different cache folder, so a second copy refuses to start. |
| 11 | Connected tools | **Pass.** A real stdio tool (shadcn) started from its private folder and the agent called it. |
| 12 | Recommended tools | **Pass (start-up only).** Both presets start. Whether agents load the design skills was not checked. |
| 13 | Published links | Not checked (needs a tool that publishes). |
| 14 | Upkeep | **Pass (handoff).** The handoff closed after a real success. The code-map note was not checked (see 10). |
| 15 | Guard plugin check | **Pass.** `claude plugin validate` passes on co-guard, and `PostToolUseFailure` fires with `tool_use_id`. |
| 16 | UI checks | Not checked (the test projects have no UI). |
| 17 | Personal preferences | **Pass.** `--append-system-prompt-file` works. |
| 18 | Editor connections | Not checked (needs Cursor). |
| 19 | Project builds | **Pass.** Plan → approve → 2 milestones (each its own run) → stop after each → final review, with nothing pushed. A server restart during milestone 2 started nothing twice. The review found no gaps, so "gaps become milestones" was not tested. Cost: $0.66. |
| 20 | Pause and resume | **Pass.** Pause killed the step's `claude` and its `bash build.sh`, and the step showed "paused", not failed. On resume the agent carried on in the same conversation (it remembered a code word and knew the first build was cut off). |

The agent runs went through a scratch copy of the app (its own SQLite file, two
throwaway projects) with the real CLI and `haiku`. Total spend for all checks was
$0.72 (22 agent runs at $0.71, plus about $0.01 of direct CLI calls).

## Details

**1a. Output tokens far too low while a step runs.** Real stream-json sends each
message's `usage` once, at the start of the message, where `output_tokens` is
1–3. It does not grow in later events. `app/usage/tracker.py` assumes it grows
("LAST usage seen (output grows)"). Real run: the tracker counted 5 output
tokens, and the result said 269 (173 of them thinking). Input, cache-write and
cache-read sums matched the result exactly.

**1b. The price table underestimates cache writes.** The real run's cache writes
were all 1-hour (`usage.cache_creation.ephemeral_1h_input_tokens`). The table
prices them at the 5-minute rate (1.25× input), but 1-hour writes cost 2× input.
At 2× the estimate equals the real `total_cost_usd` exactly ($0.00446936). At
the table's rate it is $0.00300581, 33 % low.

**2. Plan-limit utilization is not read.** The real event:
`rate_limit_info = {status, resetsAt (seconds), rateLimitType: "five_hour",
overageStatus, unifiedWindows: {five_hour: {utilization: 0.4, resetsAt,
status}, seven_day: {utilization: 0.15, ...}}}`. There is no top-level
`utilization`, so `planlimits.reading()` stores None. The window
(`rateLimitType`) and the per-window figures (`unifiedWindows`, 0–1 scale) are
in the event and are not used. A run that hits the limit was not tried.

**10. Code map cannot start.** `index_env()` sets both `npm_config_userconfig`
and `npm_config_globalconfig` to `/dev/null`. npm 10.9.4 exits with: `double-loading
config "/dev/null" as "global", previously loaded as "user"`. With the global
config pointed at an empty file instead, codebase-memory-mcp then refused to
start, because an account-wide CBM process with a different cache folder was
already running (here, from the jspark-forge plugin). That second problem only
hits machines that run another CBM session.

## Fixed

Items 1a, 1b, 2 and the npm part of 10 are fixed on branch `fix/real-cli-findings`.
The CBM conflict in item 10 is a setup limit of machines that also run another CBM session.
