# Spec: stop siblings when an agent fails; ask before the edit on a decision

Two trust bugs from the real run (docs/research/real-run-check-2026-12-09.md items 4 and 9).

## A. A failed agent stops the others of its step

Today (`backend/app/workflow_runner.py`, `_stop_others`): when a step fails, every OTHER step in
flight is stopped like Cancel does (gates killed, agent tasks cancelled, status "stopped"). The failed
step's own agents were left alone, so a second agent in the same step ran on.

Wanted: when an agent item in an agent step ends failed, every other queued or running (or paused)
task of that step's current attempt is cancelled through `worker.cancel` (the Cancel / Pause path,
which kills the CLI process group). The task keeps its spend and gets the plain reason
"stopped: another agent in this step failed" in `tasks.error`. A rerun is a new attempt, so it is
unaffected (Retry and "Run again from here" still work).

Steps side by side (different steps, `after`): already stops the whole run. The failed run starts no
new step, running sibling steps are cancelled ("stopped because X failed"). Kept, documented in the
README.

Test: `backend/tests/test_step_stop_siblings.py`.

## B. Decision memory asks before the edit

Today `co_hook.py` shows the decisions covering a file as context on an allowed edit, so the edit
already ran and the agent reverted it afterwards.

Wanted: for the first Edit/Write/MultiEdit/NotebookEdit (and a shell command whose verdict reports
`writes`) in a session that touches a file covered by an active decision, the hook denies once, quoting
the decision(s) (number, title, why, see) and saying: if the change goes against it, do not make it,
stop and ask (file a question); if it is consistent, retry the same edit.

Retry key: session id + helper (agent_id) + decision number. Kept in an `asked-<hash>.json` file in
`$CO_TASK_DIR`, written the same way as the `shown` file (under the task lock, stdlib only). The retry,
and any later edit under the same decisions, is allowed and gets the context as before (the `shown`
logic is unchanged). A different decision on another file asks once more. At most 3 decisions per ask,
within 2000 characters; the rest ask on the next edit.

Only own-trust projects with the decisions switch on (the policy carries `decisions` only then). Any
error inside the ask lets the call through; fail-closed rules elsewhere are unchanged.
README "Decision memory" updated.
