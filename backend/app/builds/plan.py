"""The plan text of a project build: the planning prompt, reading the planner's answer, and the input each
milestone run gets.

The planner answers with exactly one ```json block (the workflow import rule, shared, not copied):
{"test_command": "<one line>", "milestones": [{"title", "goal", "done_when"}, ...]} — 1 to 20 milestones in order.
Anything else "could not be read"; nothing is ever half-read."""

from ..gates.spec import check_command
from ..redaction import clean_text
from ..workflow_templates import TEMPLATES as WF_TEMPLATES
from ..workflow_templates import extract_json_block
from . import (
    CUSTOM_TEMPLATE,
    M_DONE,
    M_PENDING,
    M_SKIPPED,
    MAX_DONE_SO_FAR,
    MAX_M_DONE_WHEN,
    MAX_M_GOAL,
    MAX_M_TITLE,
    MAX_MILESTONES,
    MAX_PLAN_RAW,
)

__all__ = ["parse_plan", "plan_prompt", "milestone_input", "clean_milestone", "clean_test_command",
           "extract_json_block", "MAX_PLAN_RAW", "MAX_DONE_SO_FAR"]

UNREADABLE = "The plan could not be read"
_TOP_KEYS = {"test_command", "milestones"}
_ITEM_KEYS = {"title", "goal", "done_when"}


def _text(value, field: str, limit: int, where: str, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{where}: {field} must be text")
    out = clean_text(value).strip()
    if len(out) > limit:
        raise ValueError(f"{where}: {field} can be at most {label} characters")
    return out


def clean_milestone(item, where: str = "A milestone") -> dict:
    """{title, goal, done_when} from one milestone object, checked; ValueError with a plain reason otherwise.
    Only those three keys are allowed (a `key` is handled by the caller)."""
    if not isinstance(item, dict):
        raise ValueError(f"{where} must be an object with title, goal and done_when")
    extra = sorted(set(item) - _ITEM_KEYS)
    if extra:
        raise ValueError(f"{where}: unknown key {', '.join(str(k)[:40] for k in extra)}")
    if not isinstance(item.get("title"), str):
        raise ValueError(f"{where}: title must be text")
    title = _text(item.get("title"), "title", MAX_M_TITLE, where, "120")
    if not title:
        raise ValueError(f"{where}: title cannot be empty")
    return {
        "title": title,
        "goal": _text(item.get("goal"), "goal", MAX_M_GOAL, where, "4,000"),
        "done_when": _text(item.get("done_when"), "done_when", MAX_M_DONE_WHEN, where, "1,000"),
    }


def clean_test_command(value) -> str:
    """"" (no tests are run) or one checked command line (the gate's rule); ValueError otherwise."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("The test command must be text")
    if not value.strip():
        return ""
    try:
        return check_command(value)
    except ValueError as e:
        raise ValueError(f"The test command is not usable: {e}") from None


def parse_plan(text: str) -> tuple[dict | None, str | None]:
    """(plan, None) or (None, the plain reason starting "The plan could not be read")."""
    if not isinstance(text, str) or not text.strip():
        return None, f"{UNREADABLE}: the planner wrote nothing"
    if len(text) > MAX_PLAN_RAW:
        return None, f"{UNREADABLE}: it is longer than 60,000 characters"
    try:
        data = extract_json_block(text)
        if not isinstance(data, dict):
            raise ValueError("the json block must be an object with test_command and milestones")
        extra = sorted(set(data) - _TOP_KEYS)
        if extra:
            raise ValueError(f"unknown key {', '.join(str(k)[:40] for k in extra)}")
        if "milestones" not in data or not isinstance(data["milestones"], list):
            raise ValueError("milestones must be a list")
        ms = data["milestones"]
        if not 1 <= len(ms) <= MAX_MILESTONES:
            raise ValueError(f"a plan has 1 to 20 milestones, this one has {len(ms)}")
        milestones = [clean_milestone(m, f"Milestone {i + 1}") for i, m in enumerate(ms)]
        try:
            test_command = clean_test_command(data.get("test_command"))
        except ValueError as e:
            raise ValueError(str(e)[0].lower() + str(e)[1:]) from None
    except ValueError as e:
        return None, f"{UNREADABLE}: {e}"
    return {"test_command": test_command, "milestones": milestones}, None


def plan_prompt(build, description: str | None = None) -> str:
    """The planning task's prompt (Planner, read-only). A build from a saved workflow names that workflow (its name
    at Start) and `description`, the saved workflow's description when it has one."""
    if build.template == CUSTOM_TEMPLATE:
        tpl = {"name": build.source_name, "description": (description or "").strip() or "a saved workflow"}
    else:
        tpl = WF_TEMPLATES.get(build.template) or WF_TEMPLATES["planned"]
    setup = (
        "The project folder is empty: the first milestone sets the project up (its layout, tooling and a first "
        "test), and its done_when must say that the test command runs.\n"
        if getattr(build, "started_empty", False) else ""
    )
    return (
        "Plan a whole project as a list of milestones. Do not change any files: read the project folder if it "
        "has anything in it, then answer in your reply only.\n\n"
        f"The idea:\n{build.goal}\n\n"
        f"Each milestone will be built as one \"{tpl['name']}\" run ({tpl['description']}), one after another in "
        "this project folder, so each milestone must be a change that can be built, tested and reviewed on its "
        "own, and must leave the project working.\n"
        f"{setup}"
        "Milestones are about building and testing the project only; publishing it is a person's later step, so "
        "leave it out of every milestone.\n"
        "Write 1 to 20 milestones, in the order they must be built, each with:\n"
        "- title: a short name (at most 120 characters)\n"
        "- goal: what to build in this milestone (at most 4,000 characters)\n"
        "- done_when: how anyone can check it is finished (at most 1,000 characters)\n"
        "Also give test_command: the one command line that runs the project's tests (no ; & | < > or backticks), "
        "or \"\" when the project has no tests.\n\n"
        "End your answer with exactly one fenced ```json block and no other ```json block, shaped like this:\n"
        "```json\n"
        "{\"test_command\": \"pytest -q\", \"milestones\": [{\"title\": \"...\", \"goal\": \"...\", "
        "\"done_when\": \"...\"}]}\n"
        "```"
    )


def _done_entries(milestones: list, index: int) -> list[str]:
    out = []
    for n, m in enumerate(milestones[:index], start=1):
        if m.get("status") == M_DONE:
            out.append(f"{n}. {m.get('title')}\n{(m.get('summary') or 'No summary.').strip()}")
        elif m.get("status") == M_SKIPPED:
            out.append(f"{n}. {m.get('title')} (skipped)")
    return out


def milestone_input(build, index: int) -> str:
    """The run input of milestone `index`: the idea, this milestone, "Done so far" (newest last, at most 12,000
    characters, oldest left out first) and "Still to come" (so it does not build them now)."""
    ms = list(build.milestones or [])
    m = ms[index]
    parts = [
        f"Project idea:\n{build.goal}",
        f"This milestone ({index + 1} of {len(ms)}): {m.get('title')}\n{m.get('goal') or ''}".rstrip(),
        f"Done when: {m.get('done_when') or 'the goal above is met'}",
    ]
    entries = _done_entries(ms, index)
    if entries:
        dropped = 0
        while entries and sum(len(e) + 2 for e in entries) > MAX_DONE_SO_FAR:
            entries.pop(0)
            dropped += 1
        head = "Done so far:"
        if dropped:
            head += f"\n({dropped} earlier milestone{'s' if dropped != 1 else ''} left out)"
        parts.append(head + "\n" + "\n\n".join(entries))
    later = [x.get("title") for x in ms[index + 1:] if x.get("status") == M_PENDING]
    if later:
        parts.append("Still to come (later milestones, do not build them now):\n" + "\n".join(f"- {t}" for t in later))
    return "\n\n".join(parts)
