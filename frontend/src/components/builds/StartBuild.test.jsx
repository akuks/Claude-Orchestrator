import { act } from 'react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import { render } from '../../home/testRender'

vi.mock('../../api', () => ({ api: { startBuild: vi.fn(), listBuilds: vi.fn() } }))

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
})
afterEach(async () => {
  await view?.unmount()
  view = null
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
