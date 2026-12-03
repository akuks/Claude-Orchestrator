import { describe, expect, it } from 'vitest'
import {
  banner,
  canActOnBuild,
  milestoneState,
  moveItem,
  needsLink,
  statusWord,
  toPayload,
  TEMPLATE_OPTIONS,
  STOP_OPTIONS,
} from './builds'

describe('defaults offered at Start', () => {
  it('Planned change first, after every milestone is the default stop', () => {
    expect(TEMPLATE_OPTIONS[0]).toMatchObject({ value: 'planned', label: 'Planned change' })
    expect(TEMPLATE_OPTIONS.map((o) => o.value)).toEqual(['planned', 'software', 'ui'])
    expect(STOP_OPTIONS.find((o) => o.value === 'milestone').label).toBe('After every milestone')
  })
})

describe('canActOnBuild', () => {
  const projects = [
    { id: 'p1', my_role: 'viewer' },
    { id: 'p2', my_role: 'contributor' },
    { id: 'p3', my_role: 'maintainer' },
  ]
  it('contributors, maintainers and admins act; viewers and strangers do not', () => {
    expect(canActOnBuild({ role: 'member' }, projects, { project_id: 'p2' })).toBe(true)
    expect(canActOnBuild({ role: 'member' }, projects, { project_id: 'p3' })).toBe(true)
    expect(canActOnBuild({ role: 'member' }, projects, { project_id: 'p1' })).toBe(false)
    expect(canActOnBuild({ role: 'member' }, projects, { project_id: 'zz' })).toBe(false)
    expect(canActOnBuild({ role: 'admin' }, projects, { project_id: 'p2' })).toBe(true)
    expect(canActOnBuild(null, projects, { project_id: 'p2' })).toBe(false)
  })
})

describe('banner', () => {
  const b = (o) => ({ status: 'waiting', milestones: [], ...o })
  it('plan ready: approve or plan again', () => {
    expect(banner(b({ status: 'plan_ready' })).actions).toEqual(['approve-plan', 'replan'])
  })
  it('each wait kind has its own buttons', () => {
    const k = (waiting_kind) => banner(b({ waiting_kind })).actions
    expect(k('plan_unreadable')).toEqual(['replan', 'write-myself'])
    expect(k('milestone_done')).toEqual(['continue'])
    expect(k('milestone_failed')).toEqual(['retry', 'edit-retry', 'skip', 'cancel'])
    expect(k('limit')).toEqual(['raise-limit', 'continue', 'cancel'])
    expect(k('creator_lost')).toEqual(['take-over'])
  })
  it('other statuses', () => {
    expect(banner(b({ status: 'paused' })).actions).toEqual(['resume'])
    expect(banner(b({ status: 'final_ready' })).actions).toEqual(['accept', 'add-milestones'])
    expect(banner(b({ status: 'failed' })).actions).toEqual(['replan'])
    expect(banner(b({ status: 'running' }))).toBeNull()
    expect(banner(b({ status: 'completed' })).actions).toEqual([])
  })
  it('nobody is running it: the reason the server gives, or the plain default', () => {
    const lost = (waiting_reason) => banner(b({ waiting_kind: 'creator_lost', waiting_reason })).text
    expect(lost(undefined)).toBe('The person who started this build can no longer work on this project. Take over to carry on as yourself.')
    const agents = "The person who started this build can no longer use the agents this build's workflow needs (they need a contributor role on every project those agents belong to)"
    expect(lost(agents)).toBe(`${agents}. Take over to carry on as yourself.`)
  })
  it('uses the build waiting reason in plain words', () => {
    expect(banner(b({ waiting_kind: 'limit', waiting_reason: 'The spending limit is reached' })).text).toContain('spending limit')
  })
})

describe('milestoneState', () => {
  const m = (status, run_id = 'r1') => ({ status, run_id })
  it('maps to waiting / running / done / needs you', () => {
    expect(milestoneState(m('pending', null), []).word).toBe('Waiting')
    expect(milestoneState(m('running'), []).word).toBe('Running')
    expect(milestoneState(m('done'), []).word).toBe('Done')
    expect(milestoneState(m('failed'), []).word).toBe('Needs you')
    expect(milestoneState(m('skipped'), []).word).toBe('Skipped')
  })
  it('a running milestone with a step that needs a person shows needs you', () => {
    expect(milestoneState(m('running'), [{ kind: 'approval_step', run_id: 'r1' }]).word).toBe('Needs you')
    expect(milestoneState(m('running'), [{ kind: 'approval_step', run_id: 'other' }]).word).toBe('Running')
  })
})

describe('needsLink and words', () => {
  it('links a step to its run, a plan task to the task', () => {
    expect(needsLink({ run_id: 'r1', stage_index: 2 })).toBe('#/runs/r1?stage=2')
    expect(needsLink({ run_id: 'r1' })).toBe('#/runs/r1')
    expect(needsLink({ run_id: null, task_id: 't9' })).toBe('#/tasks/t9')
    expect(needsLink({ kind: 'guard', run_id: null, task_id: null })).toBe('#/approvals')
  })
  it('plain status words', () => {
    expect(statusWord('plan_ready')).toBe('Plan ready')
    expect(statusWord('final_review')).toBe('Final review')
  })
})

describe('plan editing helpers', () => {
  it('moves items and stays inside the list', () => {
    expect(moveItem([1, 2, 3], 1, -1)).toEqual([2, 1, 3])
    expect(moveItem([1, 2, 3], 0, -1)).toEqual([1, 2, 3])
    expect(moveItem([1, 2, 3], 2, 1)).toEqual([1, 2, 3])
  })
  it('sends only the three fields and the key', () => {
    expect(
      toPayload([{ key: 'a', title: ' T ', goal: 'g', done_when: 'd', status: 'pending', run_id: null, _id: 5 }, { title: 'N', goal: '', done_when: '' }]),
    ).toEqual([{ key: 'a', title: 'T', goal: 'g', done_when: 'd' }, { title: 'N', goal: '', done_when: '' }])
  })
})
