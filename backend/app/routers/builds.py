"""Project builds (phase 9a): start, read, edit and act on a build. Anyone with a role on the project reads; a
contributor acts; the build's owner (its acting user) or a maintainer cancels. Every state change is in
app/builds/service.py; this router checks access, commits and hands the after-commit effects on."""

from datetime import datetime
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm.exc import StaleDataError

from ..access import ALL, require_project_role, visible_project_ids
from ..builds import DEFAULT_STOP_MODE, DEFAULT_TEMPLATE
from ..builds import driver
from ..builds import service as svc
from ..database import SessionLocal
from ..models import Project, ProjectBuild, Task, User, Workflow

router = APIRouter(tags=["builds"])


class BuildCreate(BaseModel):
    title: str
    goal: str
    template: str = DEFAULT_TEMPLATE
    stop_mode: str = DEFAULT_STOP_MODE
    budget_usd: Optional[float] = None
    # One of the person's saved workflows instead of a built-in template (template is then ignored).
    workflow_id: Optional[str] = None


class BuildPatch(BaseModel):
    version: int
    title: Optional[str] = None
    stop_mode: Optional[str] = None
    budget_usd: Optional[float] = None
    test_command: Optional[str] = None
    milestones: Optional[list[dict[str, Any]]] = None


class ApprovePlan(BaseModel):
    version: int
    milestones: Optional[list[dict[str, Any]]] = None
    test_command: Optional[str] = None


class AddMilestones(BaseModel):
    milestones: list[dict[str, Any]]


class RetryBody(BaseModel):
    title: Optional[str] = None
    goal: Optional[str] = None
    done_when: Optional[str] = None


_FIELDS = ("id", "project_id", "created_by", "title", "goal", "status", "stop_mode", "template", "test_command",
           "started_empty", "source_workflow_id", "source_name", "budget_usd", "spent_usd", "plan_task_id", "plan_raw", "milestones", "current",
           "final_task_id", "past_task_ids", "waiting_reason", "waiting_kind", "resume_status", "log", "version", "created_at",
           "updated_at", "finished_at")


def _val(v):
    return v.isoformat() if isinstance(v, datetime) else v


async def _can_cancel(s, p, build: ProjectBuild, role: str | None = None) -> bool:
    if build.created_by == p.user.id:
        return True
    role = role or await require_project_role(s, p, build.project_id)
    return role == "maintainer"


async def _out(s, p, build: ProjectBuild, role: str | None = None, full: bool = True) -> dict:
    out = {k: _val(getattr(build, k)) for k in _FIELDS}
    # Spend is worked out when read (spec ruling 11); the stored value only changes when the build finishes or waits.
    total, running = await driver.live_spend(s, build)
    out["spent_usd"] = total
    if running:
        out["milestones"] = [{**m, "spent_usd": running[m["key"]]} if m.get("key") in running else m
                             for m in out["milestones"] or []]
    out["can_cancel"] = await _can_cancel(s, p, build, role)
    if full:
        out["agents"] = await svc.build_agents(s, build)
        out["workflow_id"] = await svc.hidden_workflow_id(s, build)
        out["needs_you"] = await driver.needs_you(s, build)
        out["run_hold"] = await driver.run_hold(s, build)
        out["final_review"] = await _final_review(s, build)
    return out


async def _final_review(s, build: ProjectBuild) -> dict | None:
    """The final review task's answer and the milestones it says are missing (to prefill Add milestones)."""
    task = await s.get(Task, build.final_task_id) if build.final_task_id else None
    if task is None:
        return None
    return {"task_id": task.id, "status": task.status, "text": task.result_text,
            "missing": driver.review_suggestions(task.result_text) if task.status == "completed" else []}


async def _load(s, p, build_id: str) -> tuple[ProjectBuild, str]:
    """The build and the caller's role on its project; 404 when the build or the project is not visible."""
    build = await s.get(ProjectBuild, build_id)
    if build is None:
        raise HTTPException(404, "Build not found")
    try:
        role = await require_project_role(s, p, build.project_id)
    except HTTPException as e:
        if e.status_code == 404:
            raise HTTPException(404, "Build not found") from None
        raise
    return build, role


async def _commit(s) -> None:
    try:
        await s.commit()
    except StaleDataError:
        await s.rollback()
        raise HTTPException(409, svc.STALE) from None


async def _act(request: Request, build_id: str, fn, *, owner_or_maintainer: bool = False) -> dict:
    """Load, check access, run the service action, commit, then hand on its effects; the build as it is now."""
    p = request.state.principal
    async with SessionLocal() as s:
        build, role = await _load(s, p, build_id)
        if owner_or_maintainer and not await _can_cancel(s, p, build, role):
            raise HTTPException(403, "Only the person running this build or a maintainer can do that")
        user = await s.get(User, p.user.id)
        try:
            fx = await fn(s, build, user)
        except svc.BuildError as e:
            raise HTTPException(e.status_code, e.detail) from None
        except StaleDataError:
            raise HTTPException(409, svc.STALE) from None
        await _commit(s)
    await svc.apply_effects(fx, request.app.state.worker, request.app.state.workflow_runner)
    async with SessionLocal() as s:
        build = await s.get(ProjectBuild, build_id)
        return await _out(s, p, build, role)


@router.get("/projects/{project_id}/builds")
async def list_builds(project_id: str, request: Request):
    p = request.state.principal
    async with SessionLocal() as s:
        role = await require_project_role(s, p, project_id)
        rows = (await s.execute(
            select(ProjectBuild).where(ProjectBuild.project_id == project_id)
            .order_by(ProjectBuild.created_at.desc())
        )).scalars().all()
        return [await _out(s, p, b, role, full=False) for b in rows]


NOT_YOURS = "This workflow uses agents from a project you do not work on, so it cannot run in your build."


async def _may_use(s, p, build: ProjectBuild) -> None:
    """A build from a saved workflow needs what running that workflow needs: a contributor role on every project
    its steps touch (its agents' projects). Nothing is committed when it is refused."""
    from .workflows import workflow_projects

    wf = await s.get(Workflow, await svc.hidden_workflow_id(s, build))
    for pid in await workflow_projects(s, wf):
        try:
            await require_project_role(s, p, pid)
        except HTTPException:
            raise HTTPException(403, NOT_YOURS) from None


@router.post("/projects/{project_id}/builds", status_code=201)
async def start_build(project_id: str, payload: BuildCreate, request: Request):
    p = request.state.principal
    async with SessionLocal() as s:
        role = await require_project_role(s, p, project_id)
        project = await s.get(Project, project_id)
        if project is None:
            raise HTTPException(404, "Not found")
        user = await s.get(User, p.user.id)
        try:
            build, fx = await svc.start_build(
                s, user, project, title=payload.title, goal=payload.goal, template=payload.template,
                stop_mode=payload.stop_mode, budget_usd=payload.budget_usd, workflow_id=payload.workflow_id)
        except svc.BuildError as e:
            raise HTTPException(e.status_code, e.detail) from None
        if payload.workflow_id is not None:
            await _may_use(s, p, build)
        build_id = build.id
        await _commit(s)
    await svc.apply_effects(fx, request.app.state.worker, request.app.state.workflow_runner)
    async with SessionLocal() as s:
        return await _out(s, p, await s.get(ProjectBuild, build_id), role)


WAITING_MAX = 50
_WAITS = ("waiting", "plan_ready", "final_ready")
_MAY_NEED = ("running", "paused")


@router.get("/builds/waiting")
async def waiting_builds(request: Request):
    """Builds the caller can see that wait for a person (Home "Waiting for you"): waiting, plan ready, final
    review ready, and running or paused builds where a step needs a person. Newest change first, at most 50.
    Declared before /builds/{build_id} so "waiting" is not taken as an id."""
    p = request.state.principal
    async with SessionLocal() as s:
        visible = await visible_project_ids(s, p)
        q = (select(ProjectBuild, Project.name).join(Project, Project.id == ProjectBuild.project_id)
             .where(ProjectBuild.status.in_(_WAITS + _MAY_NEED))
             .order_by(ProjectBuild.updated_at.desc(), ProjectBuild.id.desc()))
        if visible is not ALL:
            if not visible:
                return []
            q = q.where(ProjectBuild.project_id.in_(visible))
        out = []
        for build, project_name in (await s.execute(q)).all():
            needs = len(await driver.needs_you(s, build))
            reason = driver.person_reason(build, needs)
            if reason is None:
                continue
            out.append({"id": build.id, "title": build.title, "project_id": build.project_id,
                        "project_name": project_name, "status": build.status, "waiting_kind": build.waiting_kind,
                        "waiting_reason": reason, "needs_you": needs, "updated_at": _val(build.updated_at)})
            if len(out) >= WAITING_MAX:
                break
        return out


@router.get("/builds/{build_id}")
async def get_build(build_id: str, request: Request):
    p = request.state.principal
    async with SessionLocal() as s:
        build, role = await _load(s, p, build_id)
        return await _out(s, p, build, role)


@router.patch("/builds/{build_id}")
async def edit_build(build_id: str, payload: BuildPatch, request: Request):
    sent = payload.model_fields_set - {"version"}
    changes = {k: getattr(payload, k) for k in sent}

    async def fn(s, build, user):
        return await svc.edit_build(s, build, user, payload.version, **changes)

    return await _act(request, build_id, fn)


@router.post("/builds/{build_id}/approve-plan")
async def approve_plan(build_id: str, payload: ApprovePlan, request: Request):
    async def fn(s, build, user):
        return await svc.approve_plan(s, build, user, payload.version, payload.milestones, payload.test_command)

    return await _act(request, build_id, fn)


@router.post("/builds/{build_id}/replan")
async def replan(build_id: str, request: Request):
    return await _act(request, build_id, svc.replan)


@router.post("/builds/{build_id}/pause")
async def pause(build_id: str, request: Request):
    return await _act(request, build_id, svc.pause)


@router.post("/builds/{build_id}/resume")
async def resume(build_id: str, request: Request):
    return await _act(request, build_id, svc.resume)


@router.post("/builds/{build_id}/cancel")
async def cancel(build_id: str, request: Request):
    return await _act(request, build_id, svc.cancel, owner_or_maintainer=True)


@router.post("/builds/{build_id}/continue")
async def continue_build(build_id: str, request: Request):
    return await _act(request, build_id, svc.continue_build)


@router.post("/builds/{build_id}/milestones/{key}/retry")
async def retry_milestone(build_id: str, key: str, request: Request, payload: Optional[RetryBody] = None):
    edits = payload.model_dump(exclude_unset=True) if payload is not None else {}

    async def fn(s, build, user):
        return await svc.retry_milestone(s, build, user, key, edits or None)

    return await _act(request, build_id, fn)


@router.post("/builds/{build_id}/milestones/{key}/skip")
async def skip_milestone(build_id: str, key: str, request: Request):
    async def fn(s, build, user):
        return await svc.skip_milestone(s, build, user, key)

    return await _act(request, build_id, fn)


@router.post("/builds/{build_id}/accept")
async def accept(build_id: str, request: Request):
    return await _act(request, build_id, svc.accept)


@router.post("/builds/{build_id}/add-milestones")
async def add_milestones(build_id: str, payload: AddMilestones, request: Request):
    async def fn(s, build, user):
        return await svc.add_milestones(s, build, user, payload.milestones)

    return await _act(request, build_id, fn)


@router.post("/builds/{build_id}/take-over")
async def take_over(build_id: str, request: Request):
    return await _act(request, build_id, svc.take_over)
