"""A failed agent stops the other agents of the same step (real-run check item 4)."""

import asyncio

from app.constants import Status
from app.database import SessionLocal
from app.models import Task
from app.workflow_runner import WorkflowRunner, STOPPED_SIBLING_WORDS
from _runs7a import (  # noqa: F401 - fixtures
    FakeWorker, _end_runs, _run, _tasks, agents, fakes, make_run,
)


def two_agents(a, b):
    return [{"name": "Dev", "items": [{"agent": a, "prompt": "one {{input}}"},
                                      {"agent": b, "prompt": "two {{input}}"}]}]


def test_failed_agent_cancels_siblings_in_its_step(client, fakes, agents):
    a, b = agents

    async def go():
        rid = await make_run(two_agents(a, b))
        w = FakeWorker()
        r = WorkflowRunner(w, 999)
        await r.start_run(rid)
        t1, t2 = await _tasks(rid, 0)
        async with SessionLocal() as s:
            x = await s.get(Task, t1.id)
            x.status, x.error = Status.FAILED, "boom"
            y = await s.get(Task, t2.id)
            y.status, y.total_cost_usd = Status.RUNNING, 0.25
            await s.commit()
        await r._advance(rid)
        run = await _run(rid)
        assert run.status == "failed"
        assert w.cancelled == [t2.id]
        async with SessionLocal() as s:
            y = await s.get(Task, t2.id)
            assert y.error == STOPPED_SIBLING_WORDS
            assert y.total_cost_usd == 0.25
        # the worker ends it cancelled; the step can be retried
        async with SessionLocal() as s:
            y = await s.get(Task, t2.id)
            y.status = Status.CANCELLED
            await s.commit()
        assert await r.retry_run(rid)
        assert len(await _tasks(rid, 0)) == 4

    asyncio.new_event_loop().run_until_complete(go())
