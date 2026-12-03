"""Shared enumerations for task status and priority."""


class Status:
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"  # reserved for Phase 5
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    PAUSED = "paused"  # held with its run; neither active nor terminal

    ALL = {QUEUED, RUNNING, AWAITING_APPROVAL, COMPLETED, FAILED, CANCELLED, PAUSED}
    TERMINAL = {COMPLETED, FAILED, CANCELLED}
    ACTIVE = {QUEUED, RUNNING, AWAITING_APPROVAL}
    # not done yet: a paused step is held with its run, so it is never deleted, followed up or continued beside
    BUSY = ACTIVE | {PAUSED}


# a resumed paused step never gets less than this as its --max-budget-usd (the worker; the run's reserve)
RESUME_BUDGET_FLOOR = 0.01


class Priority:
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"

    ALL = {LOW, NORMAL, HIGH, URGENT}
    # Lower number = dispatched first.
    ORDER = {URGENT: 0, HIGH: 1, NORMAL: 2, LOW: 3}


VALID_MODELS = {"sonnet", "opus", "haiku"}
