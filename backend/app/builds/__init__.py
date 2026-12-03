"""Project builds (phase 9a): an idea → a plan of milestones → one ordinary workflow run per milestone, in order, on
one project → a final review. `plan` reads and writes the plan text, `setup` makes the project's agents and the
build's hidden workflow, `service` holds every state change a person (or the driver) makes."""

# ---- build status -------------------------------------------------------------
PLANNING = "planning"  # the planning task is running
PLAN_READY = "plan_ready"  # waits for a person to approve the plan
RUNNING = "running"  # milestones run one after another
PAUSED = "paused"  # no new milestone starts (the current run keeps going)
WAITING = "waiting"  # waits for a person: waiting_kind / waiting_reason say why
FINAL_REVIEW = "final_review"  # the final review task is running
FINAL_READY = "final_ready"  # waits for a person to accept or add milestones
COMPLETED = "completed"
FAILED = "failed"  # planning could not run
CANCELLED = "cancelled"

STATUSES = (PLANNING, PLAN_READY, RUNNING, PAUSED, WAITING, FINAL_REVIEW, FINAL_READY, COMPLETED, FAILED, CANCELLED)
FINISHED = frozenset({COMPLETED, FAILED, CANCELLED})
OPEN = frozenset(STATUSES) - FINISHED
# The statuses the driver advances each tick (spec ruling 7).
DRIVEN = frozenset({PLANNING, RUNNING, FINAL_REVIEW})

# ---- what a waiting build waits for (waiting_kind) -----------------------------
W_PLAN_UNREADABLE = "plan_unreadable"  # Plan again / Write the milestones myself
W_MILESTONE_DONE = "milestone_done"  # Continue (Stop for me: milestone)
W_MILESTONE_FAILED = "milestone_failed"  # Try again / Skip it / Edit and try again / Stop the build
W_LIMIT = "limit"  # Raise the limit (PATCH budget_usd), then Continue / Stop
W_CREATOR_LOST = "creator_lost"  # Take over
WAIT_KINDS = (W_PLAN_UNREADABLE, W_MILESTONE_DONE, W_MILESTONE_FAILED, W_LIMIT, W_CREATOR_LOST)
# Waits a plain Continue answers.
CONTINUABLE = frozenset({W_MILESTONE_DONE, W_LIMIT})

# ---- Stop for me ---------------------------------------------------------------
STOP_ENDS = "ends"  # only the plan and the final approval
STOP_MILESTONE = "milestone"  # also after every milestone
STOP_EVERY_APPROVAL = "every_approval"  # also at every approval step inside milestone runs
STOP_MODES = (STOP_ENDS, STOP_MILESTONE, STOP_EVERY_APPROVAL)
DEFAULT_STOP_MODE = STOP_MILESTONE
# Modes in which the build approves its own runs' approval steps (spec ruling 3).
BUILD_APPROVES = frozenset({STOP_ENDS, STOP_MILESTONE})

# ---- milestone status ----------------------------------------------------------
M_PENDING = "pending"
M_RUNNING = "running"
M_DONE = "done"
M_FAILED = "failed"
M_SKIPPED = "skipped"
MILESTONE_STATUSES = (M_PENDING, M_RUNNING, M_DONE, M_FAILED, M_SKIPPED)

# ---- templates (spec ruling 1: built-ins only in this phase) -------------------
TEMPLATES = ("planned", "software", "ui")
DEFAULT_TEMPLATE = "planned"
# A build from one of the person's saved workflows: set only when Start names a workflow_id, never accepted as a
# template by itself. The build runs its own copy (ProjectBuild.source_stages).
CUSTOM_TEMPLATE = "custom"

# ---- limits (spec) -------------------------------------------------------------
MAX_TITLE = 120
MAX_GOAL = 20_000
MAX_MILESTONES = 20  # in one plan or one add
MAX_TOTAL_MILESTONES = 40  # on a build, after milestones are added at the final review
MAX_M_TITLE = 120
MAX_M_GOAL = 4_000
MAX_M_DONE_WHEN = 1_000
MAX_SUMMARY = 4_000
MAX_PLAN_RAW = 60_000
MAX_DONE_SO_FAR = 12_000
MAX_LOG = 200
BUDGET_MAX = 10_000.0
