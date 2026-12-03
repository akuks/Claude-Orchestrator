from datetime import datetime, timezone
from types import SimpleNamespace

from app.constants import Status
from app.gates import runlog
from app.schemas import WorkflowRunSummaryOut


def test_paused_task_status_is_neither_active_nor_terminal():
    assert Status.PAUSED == "paused" and Status.PAUSED in Status.ALL
    assert Status.PAUSED not in Status.ACTIVE and Status.PAUSED not in Status.TERMINAL


def _run(**over):
    t = datetime(2026, 12, 3, tzinfo=timezone.utc)
    base = dict(id="r", workflow_id="w", name="n", input="", status="running", current_stage=0, stages=[],
                project_ids=[], budget_usd=None, created_by=None, created_at=t, updated_at=t,
                held_by_id=None, held_by_name=None, held_at=None)
    return SimpleNamespace(**{**base, **over})


def test_summary_out_carries_the_hold():
    t = datetime(2026, 12, 3, 9, tzinfo=timezone.utc)
    out = WorkflowRunSummaryOut.model_validate(_run(held_by_id="u1", held_by_name="Ann", held_at=t))
    assert (out.held_by_id, out.held_by_name, out.held_at) == ("u1", "Ann", t)
    free = WorkflowRunSummaryOut.model_validate(_run())
    assert (free.held_by_id, free.held_by_name, free.held_at) == (None, None, None)


def test_runlog_details_only_when_given():
    run = SimpleNamespace(log=[])
    runlog.append(run, "Paused by Ann", details="Stopped: Build")
    runlog.append(run, "Resumed by Ann")
    assert run.log[-2]["details"] == "Stopped: Build" and "details" not in run.log[-1]
