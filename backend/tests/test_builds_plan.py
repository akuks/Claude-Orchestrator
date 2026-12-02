"""Phase 9a Task 1: the plan text (parse, prompts) and the build's hidden workflow."""

import asyncio
import json
import uuid
from types import SimpleNamespace

import pytest

from app.builds import plan


def _block(obj) -> str:
    return "Here is the plan.\n\n```json\n" + json.dumps(obj) + "\n```\n\nThat is all."


def _ms(n: int) -> list[dict]:
    return [{"title": f"M{i}", "goal": f"goal {i}", "done_when": f"done {i}"} for i in range(1, n + 1)]


# ---- parse_plan -------------------------------------------------------------


def test_parse_good_plan():
    data, err = plan.parse_plan(_block({"test_command": "pytest -q", "milestones": _ms(3)}))
    assert err is None
    assert data == {"test_command": "pytest -q", "milestones": _ms(3)}


def test_parse_strips_and_defaults():
    data, err = plan.parse_plan(_block({"milestones": [{"title": "  Set up  ", "goal": " g "}]}))
    assert err is None
    assert data == {"test_command": "", "milestones": [{"title": "Set up", "goal": "g", "done_when": ""}]}


@pytest.mark.parametrize("text", [
    "no json at all",
    "",
    "```json\n{\"milestones\": []}\n```\n```json\n{\"milestones\": []}\n```",  # two blocks
    "```json\n{not json}\n```",
    "```json\n[1, 2]\n```",  # not an object
])
def test_parse_unreadable_text(text):
    data, err = plan.parse_plan(text)
    assert data is None and err.startswith("The plan could not be read")


@pytest.mark.parametrize("obj, words", [
    ({"test_command": "x"}, "milestones"),
    ({"milestones": []}, "1 to 20"),
    ({"milestones": _ms(25)}, "1 to 20"),
    ({"milestones": "lots"}, "milestones"),
    ({"milestones": _ms(1), "extra": 1}, "extra"),
    ({"milestones": [{"title": "a", "goal": "b", "done_when": "c", "owner": "me"}]}, "owner"),
    ({"milestones": [{"title": "", "goal": "b"}]}, "title"),
    ({"milestones": [{"title": "   ", "goal": "b"}]}, "title"),
    ({"milestones": [{"goal": "b"}]}, "title"),
    ({"milestones": [{"title": "x" * 121}]}, "120"),
    ({"milestones": [{"title": "a", "goal": "g" * 4001}]}, "4,000"),
    ({"milestones": [{"title": "a", "done_when": "d" * 1001}]}, "1,000"),
    ({"milestones": [{"title": 5}]}, "title"),
    ({"milestones": ["just a string"]}, "object"),
    ({"milestones": _ms(1), "test_command": 3}, "test command"),
    ({"milestones": _ms(1), "test_command": "npm test; rm x"}, "test command"),
    ({"milestones": _ms(1), "test_command": "line1\nline2"}, "test command"),
])
def test_parse_rejects_cleanly(obj, words):
    data, err = plan.parse_plan(_block(obj))
    assert data is None
    assert err.startswith("The plan could not be read") and words in err, err


def test_parse_huge_text_is_refused_not_crashed():
    data, err = plan.parse_plan("x" * (plan.MAX_PLAN_RAW + 1))
    assert data is None and "could not be read" in err
    data, err = plan.parse_plan(None)  # type: ignore[arg-type]
    assert data is None and "could not be read" in err


def test_import_rule_is_shared():
    """The plan uses the workflow import's block rule (one function), not a copy of it."""
    from app import workflow_templates as wft

    assert plan.extract_json_block is wft.extract_json_block
    with pytest.raises(ValueError, match="exactly one"):
        wft.parse_import("nothing here")


# ---- prompts ----------------------------------------------------------------


def _build(**kw):
    base = dict(title="Todo app", goal="A small todo app with a CLI.", template="planned", started_empty=True,
                test_command="pytest -q", milestones=[])
    base.update(kw)
    return SimpleNamespace(**base)


def test_plan_prompt_asks_for_one_json_block():
    p = plan.plan_prompt(_build())
    assert "A small todo app with a CLI." in p
    assert "```json" in p and "test_command" in p and "done_when" in p
    assert "1 to 20" in p
    assert "empty" in p  # first milestone sets the project up
    assert "Do not change any files" in p
    p2 = plan.plan_prompt(_build(started_empty=False))
    assert "empty" not in p2


def _m(i, status="pending", summary=None):
    return {"key": f"k{i}", "title": f"Step {i}", "goal": f"goal {i}", "done_when": f"done {i}",
            "status": status, "summary": summary}


def test_milestone_input_carries_what_came_before_and_after():
    b = _build(milestones=[_m(1, "done", "Made the skeleton."), _m(2, "skipped"), _m(3, "running"), _m(4), _m(5)])
    text = plan.milestone_input(b, 2)
    assert "A small todo app with a CLI." in text
    assert "Step 3" in text and "goal 3" in text and "done 3" in text
    assert "Done so far" in text and "Made the skeleton." in text and "Step 1" in text
    assert "Still to come" in text and "Step 4" in text and "Step 5" in text
    assert text.index("Done so far") < text.index("Still to come")
    first = plan.milestone_input(_build(milestones=[_m(1), _m(2)]), 0)
    assert "Done so far" not in first or "Nothing yet" in first


def test_done_so_far_is_capped_keeping_the_newest():
    ms = [_m(i, "done", f"summary-{i} " + "s" * 3990) for i in range(1, 6)] + [_m(6)]
    text = plan.milestone_input(_build(milestones=ms), 5)
    done = text[text.index("Done so far"):text.index("Still to come") if "Still to come" in text else None]
    assert len(done) <= plan.MAX_DONE_SO_FAR + 200
    assert "summary-5" in done and "summary-1" not in done


# ---- the hidden workflow ----------------------------------------------------


def test_make_build_workflow_shapes(client):
    from app.builds import setup
    from app.database import SessionLocal
    from app.models import Project, ProjectBuild, User, Workflow

    pid = client.post("/projects", json={"name": f"bw-{uuid.uuid4().hex[:6]}"}).json()["id"]
    me = client.get("/auth/me").json()["id"]

    async def go():
        async with SessionLocal() as s:
            user = await s.get(User, me)
            b = ProjectBuild(project_id=pid, created_by=me, title="t", goal="g", status="planning",
                             template="planned", test_command="pytest -q", milestones=[])
            s.add(b)
            await s.flush()
            agents = await setup.ensure_agents(s, pid, "planned", user)
            again = await setup.ensure_agents(s, pid, "planned", user)
            assert {k: a.id for k, a in agents.items()} == {k: a.id for k, a in again.items()}
            assert set(agents) >= {"Planner", "Builder", "Reviewer"}
            for a in agents.values():
                assert a.project_id == pid and a.requires_approval is False
            wf = await setup.make_build_workflow(s, b, include_tests=True)
            kinds = [st.get("kind", "agent") for st in wf.stages]
            gates = [st for st in wf.stages if st.get("kind") == "gate"]
            assert gates and all(g["project"] == pid and g["run"] == ["pytest -q"] for g in gates)
            ids = {a.id for a in agents.values()}
            for st in wf.stages:
                for it in st.get("items") or []:
                    assert it["agent"] in ids
            assert wf.build_id == b.id
            no_tests = await setup.make_build_workflow(s, b, include_tests=False)
            assert no_tests.id == wf.id  # one hidden row per build
            assert "gate" not in [st.get("kind", "agent") for st in no_tests.stages]
            assert len(no_tests.stages) == len(kinds) - 1
            b.test_command = ""
            empty = await setup.make_build_workflow(s, b, include_tests=True)
            assert "gate" not in [st.get("kind", "agent") for st in empty.stages]
            rows = (await s.execute(Workflow.__table__.select().where(Workflow.build_id == b.id))).all()
            assert len(rows) == 1
            # without tests only the Test step goes: the UI template keeps its Screens check (spec ruling 2)
            b.template = "ui"
            await setup.ensure_agents(s, pid, "ui", user)
            for flag, cmd in ((False, "pytest -q"), (True, "")):
                b.test_command = cmd
                ui = await setup.make_build_workflow(s, b, include_tests=flag)
                gates = [st for st in ui.stages if st.get("kind") == "gate"]
                assert [g["name"] for g in gates] == ["Screens"] and gates[0]["project"] == pid
            b.test_command = "pytest -q"
            ui = await setup.make_build_workflow(s, b, include_tests=True)
            assert [st["name"] for st in ui.stages if st.get("kind") == "gate"] == ["Test", "Screens"]
            await s.rollback()
            assert (await s.get(Project, pid)) is not None

    asyncio.run(go())
