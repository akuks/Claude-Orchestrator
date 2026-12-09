# Real-run check, 2026-12-09

The items in the README's "Check on a real run" section, run against the real
`claude` CLI 2.1.340 (Claude Code) on macOS, with `haiku` (claude-haiku-5-5).
Total spend was about $0.01.

| # | Item | Result |
|---|---|---|
| 1 | Token care | **Bug ×2.** See below. |
| 2 | Plan limits | **Partly works.** The event arrives, and `resetsAt` is read correctly, but `utilization` is always empty. |
| 3 | Ask about this run | **Pass.** The JSON has `result` and `total_cost_usd`. Bash was really off: asked to write a file, it wrote nothing. |
| 10 | Code map | **Bug.** npm refuses the app's environment. A second blocker exists on machines running another CBM session. |
| 12 | Recommended tools | **Pass (start-up only).** `chrome-devtools-mcp@1.13.0` and `shadcn@4.23.0 mcp` both start. Whether agents load the design skills is not checked. |
| 15 | Guard plugin check | **Pass.** `claude plugin validate` exists and passes on co-guard (exit 0, warnings only). `PostToolUseFailure` fires with `tool_use_id`. |
| 17 | Personal preferences | **Pass.** `--append-system-prompt-file` works. |

Not checked yet: 4–9, 11, 13, 14, 16, 18–20. They need full agent runs
through the app, or Cursor (item 18).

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
