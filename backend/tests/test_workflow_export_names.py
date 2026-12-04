import asyncio
import json
import tempfile
import uuid

from sqlalchemy import select

from app.database import SessionLocal
from app.models import Agent, Project


def _run(coro):
    return asyncio.run(coro)


def _mk_project(name=None):
    async def go():
        async with SessionLocal() as s:
            n = name or f"en-p-{uuid.uuid4().hex[:8]}"
            p = Project(name=n, slug=uuid.uuid4().hex, directory=tempfile.mkdtemp(prefix="en-"))
            s.add(p)
            await s.commit()
            return p.id, n
    return _run(go())


def _mk_agent(name=None, pid=None):
    async def go():
        async with SessionLocal() as s:
            n = name or f"en-a-{uuid.uuid4().hex[:8]}"
            a = Agent(name=n, system_prompt="x", default_prompt="x", project_id=pid)
            s.add(a)
            await s.commit()
            return a.id, n
    return _run(go())


def _delete(*objs):
    async def go():
        async with SessionLocal() as s:
            for model, oid in objs:
                o = await s.get(model, oid)
                if o is not None:
                    await s.delete(o)
            await s.commit()
    _run(go())


def _stages(step_agent, pid, fix_agent):
    return [
        {"name": "Do", "items": [{"agent": step_agent, "prompt": "p"}]},
        {"name": "Test", "kind": "gate", "project": pid, "run": ["pytest -q"], "retry": None, "before": [],
         "timeout_min": 1, "fix": {"agent": fix_agent, "rounds": 1}},
    ]


def _save(client, stages):
    r = client.post("/workflows", json={"name": f"en-{uuid.uuid4().hex[:6]}", "description": "d", "stages": stages})
    assert r.status_code == 201, r.text
    return r.json()


def _exported(client, wid):
    md = client.get(f"/workflows/{wid}/export").text
    return md, json.loads(md.split("```json\n")[1].split("\n```")[0])


def _world():
    pid, pname = _mk_project()
    sid, sname = _mk_agent()
    fid, fname = _mk_agent(pid=pid)
    return pid, pname, sid, sname, fid, fname


def test_export_writes_names(client):
    pid, pname, sid, sname, fid, fname = _world()
    wf = _save(client, _stages(sid, pid, fid))
    md, doc = _exported(client, wf["id"])
    st = doc["stages"]
    assert st[0]["items"][0]["agent"] == sname
    assert st[1]["project"] == pname and st[1]["fix"]["agent"] == fname
    assert pid not in md and fid not in md and sid not in md


def test_same_server_round_trip_keeps_ids(client):
    pid, pname, sid, sname, fid, fname = _world()
    wf = _save(client, _stages(sid, pid, fid))
    md, _ = _exported(client, wf["id"])
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    st = r.json()["stages"]
    assert st[1]["project"] == pid and st[1]["fix"]["agent"] == fid


def test_second_server_import(client):
    pid, pname, sid, sname, fid, fname = _world()
    wf = _save(client, _stages(sid, pid, fid))
    md, _ = _exported(client, wf["id"])
    _delete((Agent, sid), (Agent, fid), (Project, pid))
    assert client.post("/workflows/import", json={"text": md}).status_code == 422
    pid2, _ = _mk_project(pname)
    _mk_agent(sname)
    fid2, _ = _mk_agent(fname, pid=pid2)
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    st = r.json()["stages"]
    assert st[1]["project"] == pid2 and st[1]["fix"]["agent"] == fid2


def test_project_name_ambiguous_and_unknown(client):
    pid, pname, sid, sname, fid, fname = _world()
    _mk_project(pname)
    stages = _stages(sid, pname, fid)
    r = client.post("/workflows", json={"name": "amb", "description": "d", "stages": stages})
    assert r.status_code == 422
    assert f"Step 'Test': project name {pname} is ambiguous, use its id" in r.text
    stages = _stages(sid, "no-such-project", fid)
    r = client.post("/workflows", json={"name": "unk", "description": "d", "stages": stages})
    assert r.status_code == 422 and "Step 'Test': unknown project no-such-project" in r.text


def test_deleted_agent_written_raw(client):
    pid, pname, sid, sname, fid, fname = _world()
    wf = _save(client, _stages(sid, pid, fid))
    _delete((Agent, sid))
    md, doc = _exported(client, wf["id"])
    assert doc["stages"][0]["items"][0]["agent"] == sid
    assert doc["stages"][1]["fix"]["agent"] == fname
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 422 and sid in r.text


def test_ambiguous_step_agent_keeps_id(client):
    pid, pname, sid, sname, fid, fname = _world()
    _mk_agent(sname)
    wf = _save(client, _stages(sid, pid, fid))
    md, doc = _exported(client, wf["id"])
    assert doc["stages"][0]["items"][0]["agent"] == sid
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    assert r.json()["stages"][0]["items"][0]["agent"] == sid


def test_ambiguous_fix_agent_keeps_id(client):
    pid, pname, sid, sname, fid, fname = _world()
    _mk_agent(fname, pid=pid)  # same name, same project
    wf = _save(client, _stages(sid, pid, fid))
    md, doc = _exported(client, wf["id"])
    assert doc["stages"][1]["fix"]["agent"] == fid
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    assert r.json()["stages"][1]["fix"]["agent"] == fid


def test_fix_agent_name_in_other_project_still_named(client):
    pid, pname, sid, sname, fid, fname = _world()
    pid2, _ = _mk_project()
    _mk_agent(fname, pid=pid2)  # same name, other project: unique inside the check's project
    wf = _save(client, _stages(sid, pid, fid))
    md, doc = _exported(client, wf["id"])
    assert doc["stages"][1]["fix"]["agent"] == fname
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    assert r.json()["stages"][1]["fix"]["agent"] == fid


def test_ambiguous_project_keeps_id(client):
    pid, pname, sid, sname, fid, fname = _world()
    _mk_project(pname)
    wf = _save(client, _stages(sid, pid, fid))
    md, doc = _exported(client, wf["id"])
    assert doc["stages"][1]["project"] == pid
    r = client.post("/workflows/import", json={"text": md})
    assert r.status_code == 201, r.text
    assert r.json()["stages"][1]["project"] == pid
