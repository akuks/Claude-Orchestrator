import { act } from 'react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { message } from 'antd'
import { render } from '../../home/testRender'

vi.mock('../../api', () => ({ api: { startBuild: vi.fn(), listBuilds: vi.fn(), listWorkflows: vi.fn() } }))

import { api } from '../../api'
import StartBuild from './StartBuild'
import BuildsTab from './BuildsTab'

beforeAll(() => {
  window.matchMedia ||= () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} })
})
let view
const q = (id) => document.querySelector(`[data-testid="${id}"]`)
const click = (el) => act(async () => el.click())
function typeInto(el, value) {
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype
  Object.getOwnPropertyDescriptor(proto, 'value').set.call(el, value)
  return act(async () => {
    el.dispatchEvent(new Event('input', { bubbles: true }))
  })
}
beforeEach(() => {
  vi.clearAllMocks()
  api.startBuild.mockResolvedValue({ id: 'new1' })
  api.listBuilds.mockResolvedValue([])
  api.listWorkflows.mockResolvedValue([])
})
afterEach(async () => {
  await view?.unmount()
  view = null
  // A toast from one test must not close (and remove its node) inside the next one, after the body is cleared.
  await act(async () => message.destroy())
  document.body.innerHTML = ''
})

describe('Build a project form', () => {
  it('uses plain words with Planned change and After every milestone as the defaults', async () => {
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={() => {}} />)
    const t = document.body.textContent
    expect(t).toContain('What do you want built?')
    expect(t).toContain('Planned change')
    expect(t).toContain('Software change')
    expect(t).toContain('UI change')
    expect(q('build-template').querySelector('input:checked').value).toBe('planned')
    expect(q('build-stop').closest('.ant-select').textContent).toContain('After every milestone')
    expect(t).toContain('never answers guard questions')
    expect(t).toContain('never pushes or merges')
  })

  it('needs a name and an idea before it can start, then sends the choices', async () => {
    const started = vi.fn()
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={started} />)
    expect(q('build-start').disabled).toBe(true)
    await typeInto(q('build-title-input'), 'Booking site')
    await typeInto(q('build-goal'), 'A site to book rooms')
    expect(q('build-start').disabled).toBe(false)
    await click(q('build-start'))
    expect(api.startBuild).toHaveBeenCalledWith('p1', { title: 'Booking site', goal: 'A site to book rooms', template: 'planned', stop_mode: 'milestone', budget_usd: null })
    expect(started).toHaveBeenCalledWith({ id: 'new1' })
  })

  it('without a fixed project it asks which one', async () => {
    view = await render(<StartBuild open projects={[{ id: 'p1', name: 'Alpha' }]} onClose={() => {}} onStarted={() => {}} />)
    expect(document.body.textContent).toContain('Which project?')
    await typeInto(q('build-title-input'), 'T')
    await typeInto(q('build-goal'), 'G')
    expect(q('build-start').disabled).toBe(true)
  })
})

describe('Build with one of your saved workflows', () => {
  const flows = [
    { id: 'wf-mine-1', name: 'My careful flow', description: 'Write, test twice, review' },
    { id: 'wf-mine-2', name: 'Quick flow', description: null },
  ]
  // Let the closing dropdown finish its motion before the next step (or the teardown) removes nodes.
  const settle = () => act(async () => new Promise((r) => setTimeout(r, 400)))
  const pickSaved = () => click(q('build-template').querySelector('input[value="saved"]'))
  async function pickFlow(name) {
    const sel = q('build-workflow').closest('.ant-select').querySelector('.ant-select-selector')
    await act(async () => sel.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })))
    const opt = [...document.body.querySelectorAll('.ant-select-item-option')].find((o) => o.textContent.includes(name))
    await act(async () => opt.dispatchEvent(new MouseEvent('click', { bubbles: true })))
    await settle()
  }
  async function fill() {
    await typeInto(q('build-title-input'), 'Booking site')
    await typeInto(q('build-goal'), 'A site to book rooms')
  }

  it('offers a fourth choice and lists the saved workflows with their descriptions', async () => {
    api.listWorkflows.mockResolvedValue(flows)
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={() => {}} />)
    await act(async () => {})
    expect(document.body.textContent).toContain('One of your saved workflows')
    expect(q('build-workflow')).toBeNull()
    await pickSaved()
    expect(q('template-hint').textContent).toBe("Each milestone runs through this workflow. The build keeps a copy, so later edits to the workflow don't change this build.")
    const sel = q('build-workflow').closest('.ant-select').querySelector('.ant-select-selector')
    await act(async () => sel.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })))
    const opts = [...document.body.querySelectorAll('.ant-select-item-option')].map((o) => o.textContent)
    expect(opts[0]).toContain('My careful flow')
    expect(opts[0]).toContain('Write, test twice, review')
    expect(opts[1]).toContain('Quick flow')
    expect(opts.join(' ')).not.toContain('wf-mine-1')
    const first = document.body.querySelector('.ant-select-item-option')
    await act(async () => first.dispatchEvent(new MouseEvent('click', { bubbles: true })))
    await settle()
    expect(q('build-workflow').closest('.ant-select').textContent).toContain('My careful flow')
  })

  it('Start waits for a workflow, then sends workflow_id and no template', async () => {
    api.listWorkflows.mockResolvedValue(flows)
    const started = vi.fn()
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={started} />)
    await act(async () => {})
    await fill()
    await pickSaved()
    expect(q('build-start').disabled).toBe(true)
    await pickFlow('My careful flow')
    expect(q('build-start').disabled).toBe(false)
    await click(q('build-start'))
    expect(api.startBuild).toHaveBeenCalledWith('p1', { title: 'Booking site', goal: 'A site to book rooms', workflow_id: 'wf-mine-1', stop_mode: 'milestone', budget_usd: null })
    expect(started).toHaveBeenCalledWith({ id: 'new1' })
  })

  it('with no saved workflows the choice is off and says why', async () => {
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={() => {}} />)
    await act(async () => {})
    expect(q('build-template').querySelector('input[value="saved"]').disabled).toBe(true)
    expect(q('no-saved-workflows').textContent).toBe('You have no saved workflows yet')
  })

  it('a workflow deleted before Start says so in plain words and asks for another', async () => {
    api.listWorkflows.mockResolvedValue(flows)
    api.startBuild.mockRejectedValue(Object.assign(new Error('Workflow not found'), { status: 404 }))
    const started = vi.fn()
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={started} />)
    await act(async () => {})
    await fill()
    await pickSaved()
    await pickFlow('Quick flow')
    api.listWorkflows.mockResolvedValue([flows[0]])
    await click(q('build-start'))
    expect(started).not.toHaveBeenCalled()
    expect(q('workflow-gone').textContent).toBe('That workflow no longer exists. Pick another.')
    expect(q('build-start').disabled).toBe(true)
  })
})

describe('saved workflow errors', () => {
  const flows = [{ id: 'wf-mine-1', name: 'My careful flow', description: null }]

  it('a failed list says so in plain words, not that there are none', async () => {
    api.listWorkflows.mockRejectedValue(new Error('Internal Server Error'))
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={() => {}} />)
    await act(async () => {})
    expect(q('saved-workflows-error').textContent).toBe("Couldn't load your saved workflows. Try again.")
    expect(q('no-saved-workflows')).toBeNull()
    expect(q('build-template').querySelector('input[value="saved"]').disabled).toBe(true)
  })

  it('another 404 (not the workflow) shows the normal error', async () => {
    api.listWorkflows.mockResolvedValue(flows)
    api.startBuild.mockRejectedValue(Object.assign(new Error('Not found'), { status: 404 }))
    view = await render(<StartBuild open projectId="p1" onClose={() => {}} onStarted={() => {}} />)
    await act(async () => {})
    await typeInto(q('build-title-input'), 'Booking site')
    await typeInto(q('build-goal'), 'A site to book rooms')
    await click(q('build-template').querySelector('input[value="saved"]'))
    const sel = q('build-workflow').closest('.ant-select').querySelector('.ant-select-selector')
    await act(async () => sel.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })))
    const opt = document.body.querySelector('.ant-select-item-option')
    await act(async () => opt.dispatchEvent(new MouseEvent('click', { bubbles: true })))
    await act(async () => new Promise((r) => setTimeout(r, 400)))
    await click(q('build-start'))
    expect(q('workflow-gone')).toBeNull()
    expect(document.body.textContent).toContain('Not found')
    expect(q('build-start').disabled).toBe(false)
  })
})

describe('project Builds tab', () => {
  it('lists builds with their state and links to the build page', async () => {
    api.listBuilds.mockResolvedValue([{ id: 'b1', title: 'Booking site', status: 'waiting', spent_usd: 2.5, milestones: [{ status: 'done' }, { status: 'pending' }] }])
    view = await render(<BuildsTab project={{ id: 'p1' }} canAct />)
    await act(async () => {})
    const row = q('build-row-b1')
    expect(row.textContent).toContain('Booking site')
    expect(row.textContent).toContain('Needs you')
    expect(row.textContent).toContain('1 of 2 milestones done')
    expect(row.querySelector('a').getAttribute('href')).toBe('#/builds/b1')
    expect(q('builds-new')).not.toBeNull()
  })

  it('a viewer gets no Build a project button', async () => {
    view = await render(<BuildsTab project={{ id: 'p1' }} canAct={false} />)
    await act(async () => {})
    expect(q('builds-new')).toBeNull()
    expect(q('builds-empty')).not.toBeNull()
  })
})
