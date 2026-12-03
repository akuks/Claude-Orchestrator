// Pure helpers for the project build screens: plain words, who may act, the banner and its buttons.

export const TEMPLATE_OPTIONS = [
  { value: 'planned', label: 'Planned change', hint: 'A planner thinks first, then builders build and reviewers check each milestone.' },
  { value: 'software', label: 'Software change', hint: 'Builders build and reviewers check each milestone, with no planning step.' },
  { value: 'ui', label: 'UI change', hint: 'Like a software change, with a screens check at the end of each milestone.' },
]

export const SAVED_HINT = "Each milestone runs through this workflow. The build keeps a copy, so later edits to the workflow don't change this build."

export const STOP_OPTIONS = [
  { value: 'ends', label: 'Only at the plan and the end' },
  { value: 'milestone', label: 'After every milestone' },
  { value: 'every_approval', label: 'At every approval step' },
]

const STATUS_WORD = {
  planning: 'Writing the plan',
  plan_ready: 'Plan ready',
  running: 'Building',
  paused: 'Paused',
  waiting: 'Needs you',
  final_review: 'Final review',
  final_ready: 'Review done',
  completed: 'Done',
  failed: 'Could not plan',
  cancelled: 'Stopped',
}
export const statusWord = (s) => STATUS_WORD[s] || String(s || '').replace(/_/g, ' ')

const STATUS_TONE = {
  planning: 'processing',
  plan_ready: 'warning',
  running: 'processing',
  paused: 'default',
  waiting: 'warning',
  final_review: 'processing',
  final_ready: 'warning',
  completed: 'success',
  failed: 'error',
  cancelled: 'default',
}
export const statusTone = (s) => STATUS_TONE[s] || 'default'

export const isOpen = (s) => !['completed', 'failed', 'cancelled'].includes(s)
// Builds that wait for a person (Home "Needs you").
export const waitsForPerson = (s) => ['plan_ready', 'waiting', 'final_ready'].includes(s)

// Contributors, maintainers and admins may act; viewers and people with no role on the project may not.
export function canActOnBuild(user, projects, build) {
  if (!user || !build) return false
  if (user.role === 'admin') return true
  const p = (projects || []).find((x) => x.id === build.project_id)
  return p?.my_role === 'contributor' || p?.my_role === 'maintainer'
}

// The banner at the top of a build page: what it waits for and which buttons answer it.
// null when nothing is needed. Whether the viewer may press them is the page's decision.
export function banner(build) {
  const reason = build?.waiting_reason
  switch (build?.status) {
    case 'plan_ready':
      return { tone: 'warning', title: 'The plan is ready', text: 'Check the milestones below. Change what you like, then approve the plan to start building.', actions: ['approve-plan', 'replan'] }
    case 'failed':
      return { tone: 'error', title: 'The plan could not be made', text: 'Planning did not finish. You can ask for the plan again.', actions: ['replan'] }
    case 'paused':
      return { tone: 'info', title: 'Paused', text: 'No new milestone will start until you resume.', actions: ['resume'] }
    case 'final_ready':
      return { tone: 'warning', title: 'The final review is done', text: 'Read the review below. Accept the project as it is, or add milestones for what is missing.', actions: ['accept', 'add-milestones'] }
    case 'completed':
      return { tone: 'success', title: 'The build is finished', text: 'The work is committed on the project folder. Nothing was pushed or merged; a person publishes it.', actions: [] }
    case 'cancelled':
      return { tone: 'info', title: 'This build was stopped', text: 'Nothing more will run.', actions: [] }
    case 'waiting':
      break
    default:
      return null
  }
  switch (build.waiting_kind) {
    case 'plan_unreadable':
      return { tone: 'warning', title: 'The plan could not be read', text: 'The planner did not give a plan in the expected shape. Ask for it again, or write the milestones yourself.', actions: ['replan', 'write-myself'] }
    case 'milestone_done':
      return { tone: 'warning', title: 'A milestone is done', text: `${reason || 'A milestone is done'}. Open its run to look at the work, then continue.`, actions: ['continue'] }
    case 'milestone_failed':
      return { tone: 'error', title: 'A milestone did not finish', text: reason || 'A milestone did not finish.', actions: ['retry', 'edit-retry', 'skip', 'cancel'] }
    case 'limit':
      return { tone: 'warning', title: 'The spending limit is reached', text: 'Raise the spending limit to carry on, or stop the build.', actions: ['raise-limit', 'continue', 'cancel'] }
    case 'creator_lost':
      return { tone: 'warning', title: 'Nobody is running this build', text: `${reason || 'The person who started this build can no longer work on this project'}. Take over to carry on as yourself.`, actions: ['take-over'] }
    default:
      return { tone: 'warning', title: 'The build is waiting for you', text: reason || 'Open the build to see what it needs.', actions: [] }
  }
}

// A milestone box: Waiting / Running / Done / Needs you (or Skipped).
export function milestoneState(m, needsYou) {
  const needs = (needsYou || []).some((n) => n.run_id && n.run_id === m?.run_id)
  switch (m?.status) {
    case 'running':
      return needs ? { key: 'needs', word: 'Needs you' } : { key: 'running', word: 'Running' }
    case 'done':
      return { key: 'done', word: 'Done' }
    case 'failed':
      return { key: 'needs', word: 'Needs you' }
    case 'skipped':
      return { key: 'skipped', word: 'Skipped' }
    default:
      return { key: 'waiting', word: 'Waiting' }
  }
}

export const NEEDS_WORDS = {
  approval_step: 'An approval step is waiting for you',
  task_approval: 'A task is waiting for your approval',
  allow: 'A check is waiting for "Allow and run"',
  run_limit: 'A milestone hit its own spending limit',
  guard: 'The guard is asking about an action',
}

// Where a person answers a thing the build never answers itself.
export function needsLink(n) {
  if (n?.run_id) return `#/runs/${encodeURIComponent(n.run_id)}${Number.isInteger(n.stage_index) ? `?stage=${n.stage_index}` : ''}`
  if (n?.task_id) return `#/tasks/${encodeURIComponent(n.task_id)}`
  return '#/approvals'
}

export const runLink = (id) => `#/runs/${encodeURIComponent(id)}`

export function moveItem(items, index, dir) {
  const to = index + dir
  if (to < 0 || to >= items.length) return items
  const next = items.slice()
  ;[next[index], next[to]] = [next[to], next[index]]
  return next
}

// Only the fields the server accepts (it refuses anything else).
export function toPayload(items) {
  return (items || []).map((m) => {
    const out = { title: String(m.title ?? '').trim(), goal: String(m.goal ?? ''), done_when: String(m.done_when ?? '') }
    return m.key ? { key: m.key, ...out } : out
  })
}

export const money = (n) => `$${Number(n || 0).toFixed(2)}`

export const emptyMilestone = () => ({ title: '', goal: '', done_when: '' })

// Seconds a milestone has taken (finished - started, or until now while it runs).
export function secondsOf(m, now = Date.now()) {
  if (!m?.started_at) return null
  const parse = (d) => {
    const s = String(d)
    return Date.parse(/[zZ]|[+-]\d\d:?\d\d$/.test(s) ? s : `${s}Z`)
  }
  const a = parse(m.started_at)
  const b = m.finished_at ? parse(m.finished_at) : now
  return Number.isFinite(a) && Number.isFinite(b) ? Math.max(0, (b - a) / 1000) : null
}
