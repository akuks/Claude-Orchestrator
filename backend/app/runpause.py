"""A person's pause of a workflow run (the run's hold): the shared checks the worker and the runner use."""
from __future__ import annotations

PAUSE_WHY = "paused by a person"
PAUSED_STEP_WORDS = "This step is paused. Resume its run first."


async def thread_busy_words(s, root: str, active_words: str) -> str | None:
    """The 409 sentence when the thread ``root`` has a busy step (``Status.BUSY``): ``active_words`` for a
    queued / running / waiting step, PAUSED_STEP_WORDS when the busy ones are all paused; None when none."""
    from sqlalchemy import or_, select

    from .constants import Status
    from .models import Task

    found = set((await s.execute(select(Task.status).where(
        or_(Task.root_id == root, Task.id == root), Task.status.in_(Status.BUSY)).distinct())).scalars().all())
    if not found:
        return None
    return PAUSED_STEP_WORDS if found == {Status.PAUSED} else active_words


async def task_run_held(s, task) -> bool:
    """True when the task's workflow run is held by a person (``held_at`` set)."""
    from .models import WorkflowRun

    run_id = getattr(task, "workflow_run_id", None)
    if not run_id:
        return False
    run = await s.get(WorkflowRun, run_id)
    return run is not None and run.held_at is not None
