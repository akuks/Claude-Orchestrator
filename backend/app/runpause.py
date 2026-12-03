"""A person's pause of a workflow run (the run's hold): the shared checks the worker and the runner use."""
from __future__ import annotations

PAUSE_WHY = "paused by a person"


async def task_run_held(s, task) -> bool:
    """True when the task's workflow run is held by a person (``held_at`` set)."""
    from .models import WorkflowRun

    run_id = getattr(task, "workflow_run_id", None)
    if not run_id:
        return False
    run = await s.get(WorkflowRun, run_id)
    return run is not None and run.held_at is not None
