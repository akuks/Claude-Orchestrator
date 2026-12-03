import { useCallback, useEffect, useRef, useState } from 'react'
import { Alert, Button, Collapse, Form, Input, InputNumber, Modal, Popconfirm, Select, Skeleton, Space, Tag, message } from 'antd'
import { CheckCircleFilled, ClockCircleOutlined, LoadingOutlined, MinusCircleFilled, ExclamationCircleFilled } from '@ant-design/icons'
import { api } from '../../api'
import { plainDuration } from '../../flow/flow'
import MilestoneEditor from './MilestoneEditor'
import {
  NEEDS_WORDS,
  STOP_OPTIONS,
  banner,
  canActOnBuild,
  emptyMilestone,
  isOpen,
  milestoneState,
  money,
  needsLink,
  runLink,
  secondsOf,
  statusTone,
  statusWord,
  toPayload,
} from './builds'
import './builds.css'

const POLL_MS = 3000
const STATE_ICON = {
  waiting: <ClockCircleOutlined />,
  running: <LoadingOutlined />,
  done: <CheckCircleFilled />,
  needs: <ExclamationCircleFilled />,
  skipped: <MinusCircleFilled />,
}
const BUTTON_TEXT = {
  'approve-plan': 'Approve plan',
  replan: 'Plan again',
  'write-myself': 'Write the milestones myself',
  continue: 'Continue',
  retry: 'Try again',
  'edit-retry': 'Edit and try again',
  skip: 'Skip it',
  cancel: 'Stop the build',
  'take-over': 'Take over',
  resume: 'Resume',
  accept: 'Accept the project',
  'add-milestones': 'Add milestones',
}

function FlowBox({ testId, state, title, lines, href, children }) {
  const body = (
    <>
      <div className="co-bld-box-head">
        <span className="co-bld-box-icon">{STATE_ICON[state.key]}</span>
        <span className="co-bld-box-title">{title}</span>
        <span className="co-bld-box-state" data-testid={`${testId}-state`}>{state.word}</span>
      </div>
      {lines.filter(Boolean).map((l, i) => (
        <div key={i} className="co-bld-box-line">{l}</div>
      ))}
      {children}
    </>
  )
  return href ? (
    <a className={`co-bld-box co-bld-${state.key} co-bld-link`} href={href} data-testid={testId}>{body}</a>
  ) : (
    <div className={`co-bld-box co-bld-${state.key}`} data-testid={testId}>{body}</div>
  )
}

const Connector = ({ on }) => <div className={`co-bld-conn${on ? ' co-bld-conn-on' : ''}`} aria-hidden="true" />

function planState(b) {
  if (b.status === 'planning') return { key: 'running', word: 'Running' }
  if (b.status === 'plan_ready' || (b.status === 'waiting' && b.waiting_kind === 'plan_unreadable')) return { key: 'needs', word: 'Needs you' }
  if (b.status === 'failed') return { key: 'needs', word: 'Needs you' }
  return { key: 'done', word: 'Done' }
}
function finalState(b) {
  if (b.status === 'final_review') return { key: 'running', word: 'Running' }
  if (b.status === 'final_ready') return { key: 'needs', word: 'Needs you' }
  if (b.status === 'completed') return { key: 'done', word: 'Done' }
  return { key: 'waiting', word: 'Waiting' }
}

function Details({ build }) {
  const agents = build.agents || []
  return (
    <Collapse
      className="co-bld-details"
      data-testid="build-details"
      items={[
        {
          key: 'details',
          label: 'Details',
          children: (
            <div data-testid="build-details-body">
              <dl className="co-bld-dl">
                <dt>Build id</dt><dd>{build.id}</dd>
                <dt>Project id</dt><dd>{build.project_id}</dd>
                <dt>Kind</dt><dd>{build.template === 'custom' ? build.source_name : build.template}</dd>
                {build.source_workflow_id && (<><dt>Saved workflow id</dt><dd>{build.source_workflow_id}</dd></>)}
                <dt>Version</dt><dd>{build.version}</dd>
                {build.plan_task_id && (<><dt>Planning task</dt><dd>{build.plan_task_id}</dd></>)}
                {build.final_task_id && (<><dt>Final review task</dt><dd>{build.final_task_id}</dd></>)}
                {(build.past_task_ids || []).length > 0 && (<><dt>Earlier tasks</dt><dd>{build.past_task_ids.join(', ')}</dd></>)}
                {build.workflow_id && (<><dt>Steps template</dt><dd>{build.workflow_id}</dd></>)}
                {agents.length > 0 && (<><dt>Agents</dt><dd>{agents.map((a) => `${a.role}: ${a.name} (${a.id})`).join('; ')}</dd></>)}
                {(build.milestones || []).filter((m) => m.run_id).map((m) => (
                  <span key={m.key} style={{ display: 'contents' }}>
                    <dt>Run of "{m.title}"</dt>
                    <dd>{[m.run_id, ...(m.tries || [])].join(', ')}</dd>
                  </span>
                ))}
              </dl>
              {build.plan_raw && (<><div className="co-bld-label">What the planner wrote</div><pre className="co-bld-pre">{build.plan_raw}</pre></>)}
              {(build.log || []).length > 0 && (
                <>
                  <div className="co-bld-label">Log</div>
                  <pre className="co-bld-pre">{build.log.map((l) => `${l.at ? String(l.at).slice(0, 19).replace('T', ' ') : ''}  ${l.text}`).join('\n')}</pre>
                </>
              )}
            </div>
          ),
        },
      ]}
    />
  )
}

export default function BuildPage({ id, user, projects = [] }) {
  const [build, setBuild] = useState(null)
  const [loadError, setLoadError] = useState(null)
  const [busy, setBusy] = useState(false)
  const [draft, setDraft] = useState(null) // {mode: plan | write | pending | add, items, test}
  const [retry, setRetry] = useState(null) // the failed milestone being edited, or null
  const [raiseTo, setRaiseTo] = useState(null)
  const buildRef = useRef(null)
  buildRef.current = build

  const load = useCallback(async () => {
    try {
      const b = await api.getBuild(id)
      setBuild(b)
      setLoadError(null)
    } catch (e) {
      if (!buildRef.current) setLoadError(e.message || 'Could not load this build')
    }
  }, [id])

  useEffect(() => {
    load()
  }, [load])
  useEffect(() => {
    if (!build || !isOpen(build.status)) return undefined
    const t = setInterval(() => {
      if (document.visibilityState !== 'hidden') load()
    }, POLL_MS)
    return () => clearInterval(t)
  }, [build?.status, load]) // eslint-disable-line react-hooks/exhaustive-deps

  const canAct = canActOnBuild(user, projects, build)

  // The plan is shown for editing as soon as it is ready; the draft is dropped when the plan is no longer open.
  useEffect(() => {
    if (!build) return
    const planOpen = build.status === 'plan_ready'
    if (planOpen && canAct && !draft) setDraft({ mode: 'plan', version: build.version, items: (build.milestones || []).map((m) => ({ ...m })), test: build.test_command || '' })
    if (!planOpen && draft?.mode === 'plan') setDraft(null)
    if (draft?.mode === 'write' && !(build.status === 'waiting' && build.waiting_kind === 'plan_unreadable')) setDraft(null)
    if (draft?.mode === 'add' && build.status !== 'final_ready') setDraft(null)
    if (draft?.mode === 'pending' && !['plan_ready', 'running', 'paused', 'waiting'].includes(build.status)) setDraft(null)
  }, [build?.status, build?.waiting_kind, canAct, draft === null]) // eslint-disable-line react-hooks/exhaustive-deps

  const run = async (fn) => {
    setBusy(true)
    try {
      setBuild(await fn())
      return true
    } catch (e) {
      message.error(e.message || 'That did not work')
      if (e.status === 409) {
        setDraft(null) // the editor starts again from what is saved now
        load()
      }
      return false
    } finally {
      setBusy(false)
    }
  }
  const post = (action, body) => run(() => api.buildAction(id, action, body))

  if (loadError) return <Alert type="error" showIcon message="Could not open this build" description={loadError} data-testid="build-error" />
  if (!build) return <Skeleton active data-testid="build-loading" />

  const ms = build.milestones || []
  const bn = banner(build)
  const failed = ms.find((m) => m.status === 'failed')
  const needs = build.needs_you || []
  const open = isOpen(build.status)
  const pendingCount = ms.filter((m) => m.status === 'pending').length
  const canEditPending = canAct && !draft && pendingCount > 0 && ['plan_ready', 'running', 'paused', 'waiting'].includes(build.status)
  const draftReady = draft && draft.items.length > 0 && draft.items.every((m) => String(m.title || '').trim())

  const startPending = () => setDraft({ mode: 'pending', version: build.version, items: ms.filter((m) => m.status === 'pending').map((m) => ({ key: m.key, title: m.title, goal: m.goal, done_when: m.done_when })), test: build.test_command || '' })

  const press = (a) => {
    switch (a) {
      case 'approve-plan':
        return post('approve-plan', { version: draft?.version ?? build.version, milestones: toPayload(draft?.items || ms), test_command: (draft?.test ?? build.test_command ?? '').trim() })
      case 'write-myself':
        return setDraft({ mode: 'write', version: build.version, items: [emptyMilestone()], test: '' })
      case 'retry':
        return run(() => api.buildMilestoneAction(id, failed.key, 'retry'))
      case 'edit-retry':
        return setRetry({ key: failed.key, title: failed.title, goal: failed.goal || '', done_when: failed.done_when || '' })
      case 'skip':
        return run(() => api.buildMilestoneAction(id, failed.key, 'skip'))
      case 'raise-limit':
        return run(() => api.patchBuild(id, { version: build.version, budget_usd: raiseTo ?? Math.ceil(Number(build.spent_usd || 0) + 5) }))
      case 'add-milestones':
        return setDraft({ mode: 'add', version: build.version, items: (build.final_review?.missing || []).length ? build.final_review.missing.map((m) => ({ ...m })) : [emptyMilestone()] })
      default:
        return post(a)
    }
  }

  const buttonFor = (a) => {
    const cancelling = a === 'cancel'
    if (cancelling && !build.can_cancel) return null
    if (a === 'raise-limit') {
      return (
        <Space key={a} size={4}>
          <InputNumber min={0} step={5} prefix="$" value={raiseTo ?? Math.ceil(Number(build.spent_usd || 0) + 5)} onChange={setRaiseTo} data-testid="raise-input" />
          <Button type="primary" loading={busy} data-testid="banner-raise-limit" onClick={() => press(a)}>Raise the limit</Button>
        </Space>
      )
    }
    const primary = ['approve-plan', 'continue', 'accept', 'take-over', 'resume', 'retry'].includes(a)
    const btn = (
      <Button
        key={a}
        type={primary ? 'primary' : 'default'}
        danger={cancelling}
        loading={busy && !['write-myself', 'edit-retry', 'add-milestones'].includes(a)}
        disabled={a === 'approve-plan' && draft && !draftReady}
        data-testid={`banner-${a}`}
        onClick={cancelling ? undefined : () => press(a)}
      >
        {BUTTON_TEXT[a]}
      </Button>
    )
    return cancelling ? (
      <Popconfirm key={a} title="Stop this build?" description="Nothing more will run. Work already done stays on the project." okText="Stop the build" onConfirm={() => press(a)}>
        {btn}
      </Popconfirm>
    ) : btn
  }

  const saveDraft = () => {
    const items = toPayload(draft.items)
    if (draft.mode === 'write') return post('approve-plan', { version: draft.version, milestones: items, test_command: (draft.test || '').trim() })
    if (draft.mode === 'add') return post('add-milestones', { milestones: items })
    return run(() => api.patchBuild(id, { version: draft.version, milestones: items })).then((ok) => ok && setDraft(null))
  }
  const editorTitle = { plan: 'Check the plan', write: 'Write the milestones', pending: 'Change the milestones still to do', add: 'Milestones to add' }

  const setting = (patch) => run(() => api.patchBuild(id, { version: build.version, ...patch }))
  const limitText = build.budget_usd != null ? `${money(build.spent_usd)} of ${money(build.budget_usd)}` : `${money(build.spent_usd)} so far, no limit`
  const planBox = planState(build)

  return (
    <div className="co-bld" data-testid="build-page">
      <div className="co-bld-top">
        <a href="#/projects" className="co-bld-back">Projects</a>
        <div className="co-bld-title-row">
          <h2 data-testid="build-title">{build.title}</h2>
          <Tag color={statusTone(build.status)} data-testid="build-status">{statusWord(build.status)}</Tag>
          {open && canAct && build.can_cancel && !bn?.actions.includes('cancel') && (
            <Popconfirm title="Stop this build?" description="Nothing more will run. Work already done stays on the project." okText="Stop the build" onConfirm={() => post('cancel')}>
              <Button size="small" danger data-testid="stop-build">Stop the build</Button>
            </Popconfirm>
          )}
          {canAct && ['running'].includes(build.status) && (
            <Button size="small" data-testid="pause-build" loading={busy} onClick={() => post('pause')}>Pause</Button>
          )}
        </div>
        <p className="co-bld-idea" data-testid="build-idea">{build.goal}</p>
        {build.template === 'custom' && (
          <p className="co-bld-muted" data-testid="build-kind">Each milestone runs through your workflow "{build.source_name}"</p>
        )}
        <div className="co-bld-facts">
          <span data-testid="build-spend">Spent {limitText}</span>
          <span>{build.test_command ? `Checked with: ${build.test_command}` : 'No tests are run'}</span>
          {canAct && open ? (
            <span>
              Stop for me{' '}
              <Select
                size="small"
                style={{ minWidth: 210 }}
                value={build.stop_mode}
                options={STOP_OPTIONS}
                disabled={busy}
                data-testid="build-stop-mode"
                onChange={(v) => setting({ stop_mode: v })}
              />
            </span>
          ) : (
            <span>Stop for me: {STOP_OPTIONS.find((o) => o.value === build.stop_mode)?.label || build.stop_mode}</span>
          )}
        </div>
      </div>

      {bn && (
        <Alert
          className="co-bld-banner"
          data-testid="build-banner"
          type={bn.tone}
          showIcon
          message={bn.title}
          description={
            <div>
              <div data-testid="banner-text">{bn.text}</div>
              {canAct && bn.actions.length > 0 && (
                <Space wrap style={{ marginTop: 10 }} data-testid="banner-actions">
                  {bn.actions.map(buttonFor)}
                </Space>
              )}
              {!canAct && bn.actions.length > 0 && (
                <div className="co-bld-muted" style={{ marginTop: 6 }} data-testid="viewer-note">You can look, but only a contributor on this project can answer this.</div>
              )}
            </div>
          }
        />
      )}

      {build.run_hold && (
        <Alert
          className="co-bld-banner"
          type="info"
          showIcon
          data-testid="run-hold-note"
          message={`Its current run is paused by ${build.run_hold.by_name}`}
          description={
            <div>
              <div>{build.status === 'paused' ? 'Resuming the build carries the run on too.' : 'Nothing in it is running or spending.'}</div>
              <Space wrap style={{ marginTop: 10 }}>
                {canAct && build.status !== 'paused' && (
                  <Button size="small" type="primary" data-testid="resume-run" loading={busy} onClick={() => run(async () => { await api.resumeWorkflowRun(build.run_hold.run_id); return api.getBuild(id) })}>
                    Resume the run
                  </Button>
                )}
                <a href={runLink(build.run_hold.run_id)}>Open the run</a>
              </Space>
            </div>
          }
        />
      )}

      {needs.length > 0 && (
        <Alert
          className="co-bld-banner"
          type="warning"
          showIcon
          data-testid="needs-you"
          message="A step needs you"
          description={
            <ul className="co-bld-needlist">
              {needs.map((n, i) => (
                <li key={`${n.kind}-${n.task_id || n.run_id || i}-${i}`} data-testid={`needs-${n.kind}`}>
                  {NEEDS_WORDS[n.kind] || 'Something is waiting for you'}
                  {n.text ? `: ${n.text}` : ''} <a href={needsLink(n)}>Open it</a>
                </li>
              ))}
              <li className="co-bld-muted">The build never answers these for you.</li>
            </ul>
          }
        />
      )}

      {draft && canAct && (
        <div className="co-bld-card" data-testid="build-editor-card">
          <h3>{editorTitle[draft.mode]}</h3>
          <MilestoneEditor
            items={draft.items}
            onItems={(items) => setDraft({ ...draft, items })}
            test={['plan', 'write'].includes(draft.mode) ? draft.test : undefined}
            onTest={['plan', 'write'].includes(draft.mode) ? (t) => setDraft({ ...draft, test: t }) : undefined}
            onSave={draft.mode === 'plan' ? undefined : saveDraft}
            saveLabel={{ write: 'Use these milestones and start', pending: 'Save changes', add: 'Add these and carry on' }[draft.mode]}
            onCancel={draft.mode === 'plan' ? undefined : () => setDraft(null)}
            busy={busy}
            hint={draft.mode === 'add' ? 'These come from the final review. Change them or add your own.' : undefined}
          />
        </div>
      )}

      <div className="co-bld-flow" data-testid="build-flow">
        <FlowBox
          testId="flow-plan"
          state={planBox}
          title="Plan"
          lines={[
            build.status === 'planning' ? 'Reading the idea and writing the milestones…' : `${ms.length} milestone${ms.length === 1 ? '' : 's'}`,
          ]}
        />
        {ms.map((m, i) => {
          const st = milestoneState(m, needs)
          const secs = secondsOf(m)
          const cost = m.status === 'pending' ? null : money(m.spent_usd)
          const time = secs != null ? plainDuration(secs) : null
          return (
            <div key={m.key} className="co-bld-seg">
              <Connector on={i === 0 ? planBox.key === 'done' : ms[i - 1].status === 'done' || ms[i - 1].status === 'skipped'} />
              <FlowBox
                testId={`milestone-${m.key}`}
                state={st}
                title={`${i + 1}. ${m.title}`}
                href={m.run_id ? runLink(m.run_id) : null}
                lines={[
                  m.done_when ? `Done when: ${m.done_when}` : null,
                  [cost, time].filter(Boolean).join(' · ') || null,
                  m.tries?.length ? `Tried ${m.tries.length + 1} times` : null,
                  m.status === 'done' && m.summary ? m.summary.slice(0, 220) + (m.summary.length > 220 ? '…' : '') : null,
                  m.run_id ? 'Open its run' : null,
                ]}
              />
            </div>
          )
        })}
        <Connector on={['final_review', 'final_ready', 'completed'].includes(build.status)} />
        <FlowBox
          testId="flow-final"
          state={finalState(build)}
          title="Final review"
          lines={[
            build.status === 'final_review' ? 'A reviewer is reading the finished project…' : null,
            build.status === 'completed' ? 'Accepted' : null,
          ]}
        >
          {build.final_review?.text && ['final_ready', 'completed'].includes(build.status) && (
            <div className="co-bld-review" data-testid="final-review-text">{build.final_review.text}</div>
          )}
        </FlowBox>
      </div>

      {canEditPending && (
        <div style={{ margin: '10px 0' }}>
          <Button data-testid="edit-milestones" onClick={startPending}>Change the milestones still to do</Button>
        </div>
      )}

      <p className="co-bld-muted" data-testid="build-safety">
        The build never answers the guard, critical-task approvals or "Allow and run" for you, and it never pushes or merges. A person publishes the work.
      </p>

      <Details build={build} />

      <Modal
        open={!!retry}
        title="Edit this milestone and try again"
        okText="Try again"
        confirmLoading={busy}
        onCancel={() => setRetry(null)}
        onOk={async () => {
          const body = { title: retry.title.trim(), goal: retry.goal, done_when: retry.done_when }
          if (await run(() => api.buildMilestoneAction(id, retry.key, 'retry', body))) setRetry(null)
        }}
        okButtonProps={{ disabled: !retry?.title?.trim(), 'data-testid': 'retry-save' }}
      >
        {retry && (
          <Form layout="vertical">
            <Form.Item label="Title"><Input value={retry.title} data-testid="retry-title" onChange={(e) => setRetry({ ...retry, title: e.target.value })} /></Form.Item>
            <Form.Item label="What it builds"><Input.TextArea autoSize={{ minRows: 2, maxRows: 8 }} value={retry.goal} data-testid="retry-goal" onChange={(e) => setRetry({ ...retry, goal: e.target.value })} /></Form.Item>
            <Form.Item label="Done when"><Input value={retry.done_when} data-testid="retry-done" onChange={(e) => setRetry({ ...retry, done_when: e.target.value })} /></Form.Item>
          </Form>
        )}
      </Modal>
    </div>
  )
}
