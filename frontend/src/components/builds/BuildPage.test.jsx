import { act } from 'react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { render } from '../../home/testRender'

vi.mock('../../api', () => ({
  api: {
    getBuild: vi.fn(),
    patchBuild: vi.fn(),
    buildAction: vi.fn(),
    buildMilestoneAction: vi.fn(),
    resumeWorkflowRun: vi.fn(),
  },
}))

import { api } from '../../api'
import BuildPage from './BuildPage'

beforeAll(() => {
  window.matchMedia ||= () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} })
})

const contributor = { id: 'u1', role: 'member' }
const projects = [{ id: 'p1', my_role: 'contributor' }]
const viewerProjects = [{ id: 'p1', my_role: 'viewer' }]

const ms = (key, status, extra = {}) => ({
  key,
  title: `Milestone ${key}`,
  goal: `goal ${key}`,
  done_when: `works ${key}`,
  status,
  run_id: status === 'pending' ? null : `run-${key}`,
  summary: null,
  started_at: status === 'pending' ? null : '2026-12-02T10:00:00',
  finished_at: status === 'done' ? '2026-12-02T10:05:00' : null,
  spent_usd: status === 'pending' ? 0 : 0.42,
  tries: [],
  ...extra,
})

const base = (o = {}) => ({
  id: 'b-secret-id-123',
  project_id: 'p1',
  title: 'Booking site',
  goal: 'Build a booking site',
  status: 'running',
  stop_mode: 'milestone',
  template: 'planned',
  test_command: 'npm test',
  budget_usd: 10,
  spent_usd: 1.5,
  plan_raw: 'RAW-PLANNER-TEXT',
  plan_task_id: 'task-plan-77',
  final_task_id: null,
  past_task_ids: [],
  waiting_kind: null,
  waiting_reason: null,
  log: [{ at: '2026-12-02T10:00:00+00:00', text: 'Plan approved' }],
  version: 4,
  can_cancel: true,
  agents: [{ role: 'Builder', id: 'ag-1', name: 'Builder' }],
  workflow_id: 'wf-hidden-9',
  needs_you: [],
  final_review: null,
  milestones: [ms('a', 'done'), ms('b', 'running'), ms('c', 'pending')],
  ...o,
})

let view
async function open(build, { user = contributor, projs = projects } = {}) {
  api.getBuild.mockResolvedValue(build)
  view = await render(<BuildPage id={build.id} user={user} projects={projs} />)
  await act(async () => {})
  return view.container
}
const q = (c, id) => c.querySelector(`[data-testid="${id}"]`)
const click = async (el) => act(async () => el.click())
function typeInto(el, value) {
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  return act(async () => {
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

beforeEach(() => {
  vi.clearAllMocks()
  api.buildAction.mockImplementation(async (id, a) => base({ status: 'running', note: a }))
  api.buildMilestoneAction.mockImplementation(async () => base())
  api.patchBuild.mockImplementation(async () => base())
})
afterEach(async () => {
  await view?.unmount()
  view = null
  document.body.innerHTML = ''
})

describe('the vertical connected flow', () => {
  it('shows Plan, every milestone and Final review with state, spend and time', async () => {
    const c = await open(base())
    const flow = q(c, 'build-flow')
    expect(flow).not.toBeNull()
    const order = [...flow.querySelectorAll('[data-testid^="flow-"], [data-testid^="milestone-"]')]
      .map((e) => e.getAttribute('data-testid'))
      .filter((t) => !t.endsWith('-state'))
    expect(order).toEqual(['flow-plan', 'milestone-a', 'milestone-b', 'milestone-c', 'flow-final'])
    expect(q(c, 'milestone-a-state').textContent).toBe('Done')
    expect(q(c, 'milestone-b-state').textContent).toBe('Running')
    expect(q(c, 'milestone-c-state').textContent).toBe('Waiting')
    expect(q(c, 'milestone-a').textContent).toContain('$0.42')
    expect(q(c, 'milestone-a').textContent).toContain('5 min')
    expect(q(c, 'flow-final-state').textContent).toBe('Waiting')
  })

  it('a milestone box opens that milestone\'s run', async () => {
    const c = await open(base())
    expect(q(c, 'milestone-b').getAttribute('href')).toBe('#/runs/run-b')
    expect(q(c, 'milestone-c').getAttribute('href')).toBeNull()
  })

  it('a running milestone with a step that needs a person shows Needs you, and the build says so plainly', async () => {
    const c = await open(base({ needs_you: [{ kind: 'task_approval', run_id: 'run-b', stage_index: 1, task_id: 't1', text: 'Build step' }] }))
    expect(q(c, 'milestone-b-state').textContent).toBe('Needs you')
    expect(q(c, 'needs-you').textContent).toContain('A step needs you')
    expect(q(c, 'needs-you').textContent).toContain('never answers these for you')
    expect(q(c, 'needs-you').querySelector('a').getAttribute('href')).toBe('#/runs/run-b?stage=1')
  })

  it('lists a guard ask the build never answers', async () => {
    const c = await open(base({ needs_you: [{ kind: 'guard', run_id: null, stage_index: null, task_id: 't9', text: 'Bash: rm' }] }))
    expect(q(c, 'needs-guard').textContent).toContain('The guard is asking')
  })

  it('Final review: state and the review text once it is ready', async () => {
    const c = await open(base({
      status: 'final_ready',
      milestones: [ms('a', 'done')],
      final_review: { task_id: 'tf', status: 'completed', text: 'All good, one gap', missing: [{ title: 'Add docs', goal: 'g', done_when: 'd' }] },
    }))
    expect(q(c, 'flow-final-state').textContent).toBe('Needs you')
    expect(q(c, 'final-review-text').textContent).toContain('All good, one gap')
  })
})

describe('technical strings live under Details', () => {
  it('ids and the raw planner text are not on the page until Details is opened', async () => {
    const c = await open(base())
    const text = c.textContent
    for (const s of ['b-secret-id-123', 'RAW-PLANNER-TEXT', 'task-plan-77', 'wf-hidden-9', 'run-b']) expect(text).not.toContain(s)
    expect(q(c, 'build-details')).not.toBeNull()
    await click(c.querySelector('.ant-collapse-header'))
    const body = q(c, 'build-details-body')
    expect(body.textContent).toContain('b-secret-id-123')
    expect(body.textContent).toContain('RAW-PLANNER-TEXT')
    expect(body.textContent).toContain('wf-hidden-9')
  })
})

describe('a build from a saved workflow', () => {
  const custom = base({ template: 'custom', source_name: 'My careful flow', source_workflow_id: 'wf-saved-42' })

  it('names the workflow in plain words; its id is only under Details', async () => {
    const c = await open(custom)
    expect(q(c, 'build-kind').textContent).toBe('Each milestone runs through your workflow "My careful flow"')
    expect(c.textContent).not.toContain('wf-saved-42')
    expect(c.textContent).not.toContain('custom')
    await click(c.querySelector('.ant-collapse-header'))
    const body = q(c, 'build-details-body')
    expect(body.textContent).toContain('KindMy careful flow')
    expect(body.textContent).toContain('Saved workflow idwf-saved-42')
  })

  it('a built-in build shows no saved workflow', async () => {
    const c = await open(base())
    expect(q(c, 'build-kind')).toBeNull()
    await click(c.querySelector('.ant-collapse-header'))
    const body = q(c, 'build-details-body')
    expect(body.textContent).toContain('Kindplanned')
    expect(body.textContent).not.toContain('Saved workflow id')
  })
})

describe('plan review', () => {
  const plan = base({
    status: 'plan_ready',
    test_command: 'npm test',
    milestones: [ms('a', 'pending'), ms('b', 'pending')],
  })

  it('edit, reorder, add and remove, then approve with the test command', async () => {
    const c = await open(plan)
    expect(q(c, 'plan-editor')).not.toBeNull()
    expect(q(c, 'plan-test-command').value).toBe('npm test')
    await typeInto(q(c, 'ms-title-0'), 'First, renamed')
    await click(q(c, 'ms-down-0'))
    expect(q(c, 'ms-title-1').value).toBe('First, renamed')
    await click(q(c, 'ms-add'))
    await typeInto(q(c, 'ms-title-2'), 'Brand new')
    await click(q(c, 'ms-remove-0'))
    await typeInto(q(c, 'plan-test-command'), 'pytest -q')
    await click(q(c, 'banner-approve-plan'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'approve-plan', {
      version: 4,
      milestones: [
        { key: 'a', title: 'First, renamed', goal: 'goal a', done_when: 'works a' },
        { title: 'Brand new', goal: '', done_when: '' },
      ],
      test_command: 'pytest -q',
    })
  })

  it('Plan again asks for a new plan', async () => {
    const c = await open(plan)
    await click(q(c, 'banner-replan'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'replan', undefined)
  })

  it('an empty test command says no tests are run', async () => {
    const c = await open(plan)
    await typeInto(q(c, 'plan-test-command'), '')
    expect(q(c, 'plan-editor').textContent).toContain('No tests are run')
  })

  it('a milestone without a title cannot be approved', async () => {
    const c = await open(plan)
    await typeInto(q(c, 'ms-title-0'), '')
    expect(q(c, 'banner-approve-plan').disabled).toBe(true)
  })
})

describe('the banner and its buttons for each reason', () => {
  const buttons = (c) => [...c.querySelectorAll('[data-testid^="banner-"]')].map((e) => e.getAttribute('data-testid').replace('banner-', '')).filter((t) => !['text', 'actions'].includes(t))
  const waiting = (kind, extra = {}) => base({ status: 'waiting', waiting_kind: kind, waiting_reason: 'reason words', ...extra })

  it('the plan could not be read: Plan again and Write the milestones myself', async () => {
    const c = await open(waiting('plan_unreadable', { milestones: [] }))
    expect(buttons(c)).toEqual(['replan', 'write-myself'])
    await click(q(c, 'banner-write-myself'))
    expect(q(c, 'plan-editor')).not.toBeNull()
    await typeInto(q(c, 'ms-title-0'), 'Mine')
    await click(q(c, 'editor-save'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'approve-plan', { version: 4, milestones: [{ title: 'Mine', goal: '', done_when: '' }], test_command: '' })
  })

  it('a milestone is done: Continue', async () => {
    const c = await open(waiting('milestone_done', { waiting_reason: 'Milestone 1 is done — check it and continue' }))
    expect(buttons(c)).toEqual(['continue'])
    await click(q(c, 'banner-continue'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'continue', undefined)
  })

  it('a milestone failed: Try again, Edit and try again, Skip it, Stop the build', async () => {
    const failed = waiting('milestone_failed', { milestones: [ms('a', 'done'), ms('b', 'failed'), ms('c', 'pending')], waiting_reason: 'Milestone 2 did not finish: tests fail' })
    api.buildMilestoneAction.mockImplementation(async () => failed)
    const c = await open(failed)
    expect(buttons(c)).toEqual(['retry', 'edit-retry', 'skip', 'cancel'])
    await click(q(c, 'banner-retry'))
    expect(api.buildMilestoneAction).toHaveBeenCalledWith('b-secret-id-123', 'b', 'retry')
    await click(q(c, 'banner-skip'))
    expect(api.buildMilestoneAction).toHaveBeenCalledWith('b-secret-id-123', 'b', 'skip')
    await click(q(c, 'banner-edit-retry'))
    await typeInto(document.querySelector('[data-testid="retry-title"]'), 'Smaller step')
    await click(document.querySelector('[data-testid="retry-save"]'))
    expect(api.buildMilestoneAction).toHaveBeenCalledWith('b-secret-id-123', 'b', 'retry', { title: 'Smaller step', goal: 'goal b', done_when: 'works b' })
  })

  it('the limit is reached: Raise the limit (with the version), Continue, Stop', async () => {
    const c = await open(waiting('limit'))
    expect(buttons(c)).toEqual(['raise-limit', 'continue', 'cancel'])
    await typeInto(c.querySelector('[data-testid="raise-input"]'), '25')
    await click(q(c, 'banner-raise-limit'))
    expect(api.patchBuild).toHaveBeenCalledWith('b-secret-id-123', { version: 4, budget_usd: 25 })
  })

  it('nobody is running it: Take over', async () => {
    const c = await open(waiting('creator_lost'))
    expect(buttons(c)).toEqual(['take-over'])
    await click(q(c, 'banner-take-over'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'take-over', undefined)
  })

  it('paused: Resume; final review ready: Accept and Add milestones prefilled from the review', async () => {
    let c = await open(base({ status: 'paused' }))
    expect(buttons(c)).toEqual(['resume'])
    await view.unmount()
    c = await open(base({
      status: 'final_ready',
      milestones: [ms('a', 'done')],
      final_review: { task_id: 'tf', status: 'completed', text: 'x', missing: [{ title: 'Add docs', goal: 'g', done_when: 'd' }] },
    }))
    expect(buttons(c)).toEqual(['accept', 'add-milestones'])
    await click(q(c, 'banner-add-milestones'))
    expect(q(c, 'ms-title-0').value).toBe('Add docs')
    await click(q(c, 'editor-save'))
    expect(api.buildAction).toHaveBeenCalledWith('b-secret-id-123', 'add-milestones', { milestones: [{ title: 'Add docs', goal: 'g', done_when: 'd' }] })
  })

  it('Stop the build is only offered to the owner or a maintainer', async () => {
    const c = await open(waiting('limit', { can_cancel: false }))
    expect(buttons(c)).toEqual(['raise-limit', 'continue'])
  })
})

describe('editing milestones still to do', () => {
  it('saves the pending ones with the version', async () => {
    const c = await open(base())
    await click(q(c, 'edit-milestones'))
    expect(q(c, 'ms-title-0').value).toBe('Milestone c')
    await typeInto(q(c, 'ms-title-0'), 'Changed c')
    await click(q(c, 'editor-save'))
    expect(api.patchBuild).toHaveBeenCalledWith('b-secret-id-123', { version: 4, milestones: [{ key: 'c', title: 'Changed c', goal: 'goal c', done_when: 'works c' }] })
    expect(q(c, 'plan-editor')).toBeNull()
    expect(q(c, 'edit-milestones')).not.toBeNull()
  })
})

describe('drafts keep the version they started from', () => {
  it('a pending edit sends the version it was opened at, even after the page polled a newer one', async () => {
    vi.useFakeTimers()
    try {
      const c = await open(base({ version: 4 }))
      await click(q(c, 'edit-milestones'))
      api.getBuild.mockResolvedValue(base({ version: 5 }))
      await act(async () => { await vi.advanceTimersByTimeAsync(3100) })
      expect(api.getBuild.mock.calls.length).toBeGreaterThanOrEqual(2)
      await click(q(c, 'editor-save'))
      expect(api.patchBuild.mock.calls[0][1].version).toBe(4)
    } finally {
      vi.useRealTimers()
    }
  })

  it('Approve plan sends the version the plan was opened at', async () => {
    vi.useFakeTimers()
    try {
      const plan = base({ status: 'plan_ready', version: 4, milestones: [ms('a', 'pending')] })
      const c = await open(plan)
      api.getBuild.mockResolvedValue({ ...plan, version: 9 })
      await act(async () => { await vi.advanceTimersByTimeAsync(3100) })
      await click(q(c, 'banner-approve-plan'))
      expect(api.buildAction.mock.calls[0][2].version).toBe(4)
    } finally {
      vi.useRealTimers()
    }
  })

  it('a 409 shows the reload path: the build is read again and the editor starts over', async () => {
    const err = Object.assign(new Error('This build was changed by someone else'), { status: 409 })
    api.patchBuild.mockRejectedValueOnce(err)
    const c = await open(base())
    const before = api.getBuild.mock.calls.length
    await click(q(c, 'edit-milestones'))
    await click(q(c, 'editor-save'))
    expect(api.getBuild.mock.calls.length).toBeGreaterThan(before)
    expect(q(c, 'plan-editor')).toBeNull()
  })
})

describe('pausing', () => {
  it('no longer says the running milestone carries on', async () => {
    const c = await open(base({ status: 'paused' }))
    expect(q(c, 'pause-run-note')).toBeNull()
  })
  it('a held run shows who paused it, Resume and a link', async () => {
    api.resumeWorkflowRun.mockResolvedValue({})
    const c = await open(base({ status: 'running', run_hold: { run_id: 'r1', by_id: 'u2', by_name: 'Ann', at: '2026-12-03T10:00:00' } }))
    const note = q(c, 'run-hold-note')
    expect(note.textContent).toContain('Its current run is paused by Ann')
    expect(note.textContent).toContain('Nothing in it is running or spending.')
    expect(q(c, 'pause-build')).not.toBeNull()
    expect(note.querySelector('a').getAttribute('href')).toBe('#/runs/r1')
    await click(q(c, 'resume-run'))
    expect(api.resumeWorkflowRun).toHaveBeenCalledWith('r1')
  })
  it('a paused build with a held run has one Resume, the build one', async () => {
    const c = await open(base({ status: 'paused', run_hold: { run_id: 'r1', by_id: 'u2', by_name: 'Ann', at: '2026-12-03T10:00:00' } }))
    expect(c.textContent).not.toContain('carries on.')
    expect(q(c, 'banner-resume')).not.toBeNull()
    expect(q(c, 'resume-run')).toBeNull()
    expect(q(c, 'run-hold-note').textContent).toContain('Resuming the build carries the run on too.')
    expect(q(c, 'run-hold-note').querySelector('a').getAttribute('href')).toBe('#/runs/r1')
  })
  it('viewers see the note without the button', async () => {
    const c = await open(base({ status: 'paused', run_hold: { run_id: 'r1', by_id: 'u2', by_name: 'Ann', at: '2026-12-03T10:00:00' } }), { projs: viewerProjects })
    expect(q(c, 'run-hold-note').textContent).toContain('paused by Ann')
    expect(q(c, 'resume-run')).toBeNull()
  })
})

describe('a viewer', () => {
  it('sees the build and what it waits for, but no action buttons or editors', async () => {
    const c = await open(base({ status: 'waiting', waiting_kind: 'milestone_failed', waiting_reason: 'Milestone 2 did not finish', milestones: [ms('a', 'done'), ms('b', 'failed')] }), { projs: viewerProjects })
    expect(q(c, 'build-banner').textContent).toContain('A milestone did not finish')
    expect(q(c, 'viewer-note')).not.toBeNull()
    expect(q(c, 'build-banner').querySelectorAll('button').length).toBe(0)
    expect(q(c, 'banner-actions')).toBeNull()
    for (const id of ['stop-build', 'pause-build', 'edit-milestones', 'build-stop-mode', 'plan-editor']) expect(q(c, id)).toBeNull()
  })

  it('a viewer sees a ready plan but no editor and no Approve button', async () => {
    const c = await open(base({ status: 'plan_ready', milestones: [ms('a', 'pending')] }), { projs: viewerProjects })
    expect(q(c, 'plan-editor')).toBeNull()
    expect(q(c, 'banner-approve-plan')).toBeNull()
    expect(q(c, 'milestone-a')).not.toBeNull()
  })
})

describe('safety words', () => {
  it('says plainly what the build never does', async () => {
    const c = await open(base())
    const t = q(c, 'build-safety').textContent
    expect(t).toContain('never answers the guard')
    expect(t).toContain('never pushes or merges')
  })
})

describe('errors', () => {
  it('a stale edit reloads the build', async () => {
    api.patchBuild.mockRejectedValueOnce(Object.assign(new Error('This build was changed by someone else — reload'), { status: 409 }))
    const c = await open(base())
    await click(q(c, 'edit-milestones'))
    await click(q(c, 'editor-save'))
    expect(api.getBuild.mock.calls.length).toBeGreaterThanOrEqual(2)
  })
})
