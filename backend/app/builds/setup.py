"""What a build needs before it runs (spec ruling 1): the project's own agents for each role, and the build's one
hidden workflow row (the template's stages, agents by id, every gate on the build's project)."""

import copy

from sqlalchemy import select

from .. import flowgraph
from ..gates import spec
from ..models import Agent, Workflow
from ..workflow_templates import COMMIT_NOTE
from ..workflow_templates import TEMPLATES as WF_TEMPLATES
from . import CUSTOM_TEMPLATE, DEFAULT_TEMPLATE

# Spec ruling 9: the template's commit note ("Do not merge or push") trips the keyword risk check, so every Build step
# would wait for a person. A build's steps say this instead; publishing is denied by tool (NO_PUBLISH), not prompt.
BUILD_COMMIT_NOTE = "Commit on the current branch. A person publishes the work later."
# Added to --disallowedTools of every task a build starts (planning, milestone run steps, final review).
NO_PUBLISH = ("Bash(git push:*)", "Bash(git merge:*)", "Bash(gh pr merge:*)")

# What a prompt's reference to the left-out Test step reads instead (a gate's output is its summary, {{stageN}}).
NO_TEST_STEP = "(no test step in this run)"

# Roles every build uses besides its template's: the planning task and the final review.
BUILD_ROLES = ("Planner", "Reviewer")


def _template(key: str) -> dict:
    return WF_TEMPLATES.get(key) or WF_TEMPLATES[DEFAULT_TEMPLATE]


def template_roles(template_key: str) -> list[str]:
    """The agent names the template's stages use, plus the planning and final-review roles, in a stable order. A
    build from a saved workflow only needs the planning and final-review roles: its steps use the workflow's own
    agents as they are."""
    if template_key == CUSTOM_TEMPLATE:
        return list(BUILD_ROLES)
    seen: list[str] = []
    for st in _template(template_key)["stages"]:
        for item in st.get("items") or []:
            if item["agent"] not in seen:
                seen.append(item["agent"])
    for r in BUILD_ROLES:
        if r not in seen:
            seen.append(r)
    return seen


def _preset(name: str) -> dict:
    from ..routers.agents import PRESETS  # the presets live with the agents router

    for p in PRESETS:
        if p.get("name") == name:
            return p
    raise ValueError(f"No agent preset named {name}")


async def ensure_agents(s, project_id: str, template_key: str, user) -> dict[str, "Agent"]:
    """{role: agent} for every role the build uses: the project's own agent with that name (oldest first), or a
    new one made from the preset with that project, requires_approval false. Flushed, not committed."""
    roles = template_roles(template_key)
    rows = (await s.execute(
        select(Agent).where(Agent.project_id == project_id, Agent.name.in_(roles)).order_by(Agent.created_at)
    )).scalars().all()
    out: dict[str, Agent] = {}
    for a in rows:
        out.setdefault(a.name, a)
    for role in roles:
        if role in out:
            continue
        p = _preset(role)
        agent = Agent(
            name=role,
            description=p.get("description"),
            system_prompt=p.get("system_prompt", ""),
            default_prompt=p.get("default_prompt"),
            project_id=project_id,
            model=p.get("model") or "",
            tier=p.get("tier"),
            max_turns=p.get("max_turns", 25),
            max_budget_usd=p.get("max_budget_usd"),
            priority=p.get("priority", "normal"),
            tags=list(p.get("tags") or []) + ["build"],
            requires_approval=False,
            allow_remote=False,
            read_only=bool(p.get("read_only", False)),
            created_by=getattr(user, "id", None),
        )
        s.add(agent)
        out[role] = agent
    await s.flush()
    return out


def renumber_refs(prompt: str, removed: set[int]) -> str:
    """`prompt` with its {{stageN}} / {{stageN.name}} references (N is 1-based, the runner's placeholder syntax) kept
    on the same step after the steps at the 0-based indexes in `removed` are left out: a later step's N goes down by
    how many removed steps come before it; a reference to a removed step becomes NO_TEST_STEP. {{input}} and
    {{prev}} are left alone."""
    if not removed or not isinstance(prompt, str):
        return prompt
    from ..workflow_runner import _PLACEHOLDER

    def sub(m):
        num, name = m.group(2), m.group(3)
        if num is None:  # {{input}} or {{prev}}
            return m.group(0)
        i = int(num) - 1
        if i in removed:
            return NO_TEST_STEP
        n = i - sum(1 for r in removed if r < i) + 1
        return "{{stage" + str(n) + (f".{name}" if name else "") + "}}"

    return _PLACEHOLDER.sub(sub, prompt)


def _renumber(stages: list[dict], removed: set[int]) -> None:
    """Every agent item's prompt in the kept `stages`, references renumbered (renumber_refs)."""
    if not removed:
        return
    for st in stages:
        for item in st.get("items") or []:
            if isinstance(item.get("prompt"), str):
                item["prompt"] = renumber_refs(item["prompt"], removed)


def build_stages(template_key: str, agents: dict[str, "Agent"], project_id: str, test_command: str,
                 include_tests: bool) -> list[dict]:
    """The template's stages with agents by id and every gate on the project. The Test step runs `test_command`;
    without tests (include_tests false, or no test command) only the Test step is left out — other checks (the UI
    template's Screens) stay (spec ruling 2)."""
    tests = include_tests and bool((test_command or "").strip())
    out = []
    removed: set[int] = set()
    for i, st in enumerate(copy.deepcopy(_template(template_key)["stages"])):
        if spec.stage_kind(st) == "gate":
            if st.get("name") == "Test":
                if not tests:
                    removed.add(i)
                    continue
                st["run"] = [test_command]
            st["project"] = project_id
        for item in st.get("items") or []:
            item["agent"] = agents[item["agent"]].id
            if isinstance(item.get("prompt"), str):
                item["prompt"] = item["prompt"].replace(COMMIT_NOTE, BUILD_COMMIT_NOTE)
        out.append(st)
    _renumber(out, removed)
    return out


def _drop(stages: list[dict], drop: set[int]) -> list[dict]:
    """`stages` without the ones in `drop`. A kept step that says what it waits for (`after`) gets it in the new
    numbering, waiting for what it waited for before, through the dropped steps. A step without `after` keeps none
    (so its {{prev}} works as before). max_parallel stays on stage 0."""
    if not drop:
        return stages
    mp = stages[0].get("max_parallel") if stages else None
    reach: dict[int, set[int]] = {}
    for i in range(len(stages)):
        reach[i] = set()
        for j in flowgraph.deps(stages, i):
            reach[i] |= reach[j] if j in drop else {j}
    new = {}
    for i in range(len(stages)):
        if i not in drop:
            new[i] = len(new)
    out = []
    for i, st in enumerate(stages):
        if i in drop:
            continue
        st.pop("max_parallel", None)
        if "after" in st:
            st["after"] = sorted(new[j] for j in reach[i])
        out.append(st)
    if out and mp is not None:
        out[0]["max_parallel"] = mp
    return out


async def pin_agents(s, stages: list, project_id: str) -> list[dict]:
    """A copy of a saved workflow's stages with every agent named by id, done once at Start so a later agent with
    the same name can never take a step's place. Step agents are found as a run finds them (id, else exact name);
    ValueError for one that does not exist. A check's fixer is found as the check finds it (id, else the one agent
    of that name in the check's project, which is the build's project); left as it is otherwise, for the check's
    own validation to explain."""
    from ..workflow_runner import agent_finder

    find = await agent_finder(s)
    out = copy.deepcopy(list(stages or []))
    for st in out:
        kind = spec.stage_kind(st)
        if kind == "agent":
            for item in st.get("items") or []:
                agent = find(item.get("agent"))
                if agent is None:
                    raise ValueError(f"Unknown agent in stage '{st.get('name')}': {item.get('agent')}")
                item["agent"] = agent.id
        elif kind == "gate" and isinstance(st.get("fix"), dict):
            ref = st["fix"].get("agent")
            if isinstance(ref, str) and ref and await s.get(Agent, ref) is None:
                named = (await s.execute(select(Agent.id).where(Agent.name == ref, Agent.project_id == project_id))
                         ).scalars().all()
                if len(named) == 1:
                    st["fix"]["agent"] = named[0]
    return out


async def custom_stages(s, build, include_tests: bool) -> list[dict]:
    """The build's copy of its saved workflow with a built-in build's changes: agents by id (found as a run finds
    them at Start and pinned by id, see pin_agents; ValueError for one that no longer exists), every gate on the build's project, the gate named exactly
    Test runs the test command (left out without tests). Prompts are used as written, except that their {{stageN}}
    references are renumbered to stay on the same step when the Test step is left out."""
    tests = include_tests and bool((build.test_command or "").strip())
    stages = copy.deepcopy(list(build.source_stages or []))
    problems = flowgraph.validate(stages, None)  # before any step is left out and the waits renumbered
    if problems:
        raise ValueError("; ".join(problems))
    drop: set[int] = set()
    for i, st in enumerate(stages):
        if spec.stage_kind(st) == "gate":
            if st.get("name") == "Test":
                if not tests:
                    drop.add(i)
                    continue
                st["run"] = [build.test_command]
            st["project"] = build.project_id
        elif spec.stage_kind(st) == "agent":
            for item in st.get("items") or []:
                ref = item.get("agent")  # an id since Start (pin_agents)
                if not isinstance(ref, str) or await s.get(Agent, ref) is None:
                    raise ValueError(f"Unknown agent in stage '{st.get('name')}': {ref}")
    out = _drop(stages, drop)
    _renumber(out, drop)
    return out


async def make_build_workflow(s, build, include_tests: bool = True) -> Workflow:
    """The build's one hidden workflow row (Workflow.build_id = build.id), made or brought up to date with the
    build's template, agents and test command. Runs snapshot the stages when they start, so updating the row
    never changes a run in flight. Flushed, not committed; ValueError when the stages do not validate."""
    from ..models import User

    who = await s.get(User, build.created_by) if build.created_by else None
    agents = await ensure_agents(s, build.project_id, build.template, who)
    custom = build.template == CUSTOM_TEMPLATE
    if custom:
        stages = await custom_stages(s, build, include_tests)
    else:
        stages = build_stages(build.template, agents, build.project_id, build.test_command, include_tests)
    stages = await spec.validate_stages(s, stages)
    problems = flowgraph.validate(stages, None)
    if problems:
        raise ValueError("; ".join(problems))
    wf = (await s.execute(
        select(Workflow).where(Workflow.build_id == build.id).order_by(Workflow.created_at)
    )).scalars().first()
    if wf is None:
        wf = Workflow(build_id=build.id, created_by=build.created_by)
        s.add(wf)
    source = build.source_name if custom else _template(build.template)["name"]
    wf.name = f"{source} (build: {build.title})"[:200]
    wf.description = f"Milestone runs of the project build \"{build.title}\""[:500]
    wf.stages = stages
    wf.budget_usd = build.source_budget_usd if custom else None
    await s.flush()
    return wf


async def is_build_task(s, task) -> bool:
    """A task a project build started: its planning or final review task (tagged "build" and on the build's
    project), or a step of a run of a build's hidden workflow. The worker denies such tasks git push and merge
    (spec ruling 9)."""
    from ..models import ProjectBuild, WorkflowRun

    if task.workflow_run_id:
        wf_id = (await s.execute(select(WorkflowRun.workflow_id).where(WorkflowRun.id == task.workflow_run_id))
                 ).scalar()
        if wf_id and (await s.execute(select(Workflow.build_id).where(Workflow.id == wf_id))).scalar():
            return True
    if "build" in (task.tags or []) and task.project_id:
        hit = (await s.execute(select(ProjectBuild.id).where(
            (ProjectBuild.plan_task_id == task.id) | (ProjectBuild.final_task_id == task.id)).limit(1))).scalar()
        return hit is not None
    return False
