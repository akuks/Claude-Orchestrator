import { useEffect, useState } from 'react'
import { Alert, Form, Input, InputNumber, Modal, Radio, Select, message } from 'antd'
import { api } from '../../api'
import { SAVED_HINT, STOP_OPTIONS, TEMPLATE_OPTIONS } from './builds'

const SAVED = 'saved' // the fourth choice: one of the person's saved workflows (sent as workflow_id)

// "Build a project": an idea in plain words, how it should be built, and when to stop for the person.
// Either `projectId` is fixed (the project's Builds tab) or `projects` lets the person pick one.
export default function StartBuild({ open, projectId, projects = [], onClose, onStarted }) {
  const [pid, setPid] = useState(projectId || null)
  const [title, setTitle] = useState('')
  const [goal, setGoal] = useState('')
  const [template, setTemplate] = useState('planned')
  const [stop, setStop] = useState('milestone')
  const [limit, setLimit] = useState(null)
  const [busy, setBusy] = useState(false)
  const [flows, setFlows] = useState([])
  const [flowId, setFlowId] = useState(null)
  const [gone, setGone] = useState(false)
  const [flowsFailed, setFlowsFailed] = useState(false)

  const loadFlows = async () => {
    try {
      const rows = await api.listWorkflows()
      setFlows(Array.isArray(rows) ? rows : [])
      setFlowsFailed(false)
    } catch (_) {
      setFlows([])
      setFlowsFailed(true)
    }
  }

  useEffect(() => {
    if (open) setPid(projectId || null)
  }, [open, projectId])

  useEffect(() => {
    if (open) loadFlows()
  }, [open])

  const saved = template === SAVED
  const ok = !!pid && title.trim().length > 0 && goal.trim().length > 0 && (!saved || !!flowId)
  const submit = async () => {
    setBusy(true)
    setGone(false)
    const how = saved ? { workflow_id: flowId } : { template }
    try {
      const b = await api.startBuild(pid, {
        title: title.trim(),
        goal: goal.trim(),
        ...how,
        stop_mode: stop,
        budget_usd: limit == null || limit === '' ? null : Number(limit),
      })
      message.success('The build has started. First it writes a plan for you to check.')
      onStarted?.(b)
    } catch (e) {
      if (saved && e.status === 404 && e.message === 'Workflow not found') {
        // The workflow was deleted after the list was read: ask for another one.
        setGone(true)
        setFlowId(null)
        loadFlows()
      } else {
        message.error(e.message || 'Could not start the build')
      }
    } finally {
      setBusy(false)
    }
  }

  return (
    <Modal
      open={open}
      title="Build a project"
      okText="Start building"
      onCancel={onClose}
      onOk={submit}
      confirmLoading={busy}
      okButtonProps={{ disabled: !ok, 'data-testid': 'build-start' }}
      destroyOnHidden
      width={600}
    >
      <Form layout="vertical" data-testid="start-build-form">
        {!projectId && (
          <Form.Item label="Which project?">
            <Select
              placeholder="Pick a project"
              value={pid}
              onChange={setPid}
              options={projects.map((p) => ({ value: p.id, label: p.name }))}
              data-testid="build-project"
            />
          </Form.Item>
        )}
        <Form.Item label="Give it a name">
          <Input maxLength={120} value={title} placeholder="For example: Booking site" data-testid="build-title-input" onChange={(e) => setTitle(e.target.value)} />
        </Form.Item>
        <Form.Item label="What do you want built?" extra="Say it the way you would tell a colleague. First a plan is written, and you check it before anything is built.">
          <Input.TextArea autoSize={{ minRows: 4, maxRows: 12 }} maxLength={20000} value={goal} data-testid="build-goal" onChange={(e) => setGoal(e.target.value)} />
        </Form.Item>
        <Form.Item label="What kind of change is it?">
          <Radio.Group value={template} onChange={(e) => setTemplate(e.target.value)} data-testid="build-template">
            {TEMPLATE_OPTIONS.map((o) => (
              <Radio.Button key={o.value} value={o.value}>{o.label}</Radio.Button>
            ))}
            <Radio.Button value={SAVED} disabled={flows.length === 0}>One of your saved workflows</Radio.Button>
          </Radio.Group>
          {flowsFailed ? (
            <div className="co-bld-muted" style={{ marginTop: 4 }} data-testid="saved-workflows-error">Couldn't load your saved workflows. Try again.</div>
          ) : (
            flows.length === 0 && (
              <div className="co-bld-muted" style={{ marginTop: 4 }} data-testid="no-saved-workflows">You have no saved workflows yet</div>
            )
          )}
          <div className="co-bld-muted" style={{ marginTop: 4 }} data-testid="template-hint">{saved ? SAVED_HINT : TEMPLATE_OPTIONS.find((o) => o.value === template)?.hint}</div>
        </Form.Item>
        {saved && (
          <Form.Item label="Which workflow?">
            <Select
              placeholder="Pick one of your saved workflows"
              value={flowId}
              onChange={(v) => {
                setFlowId(v)
                setGone(false)
              }}
              optionLabelProp="title"
              options={flows.map((f) => ({
                value: f.id,
                title: f.name,
                label: (
                  <div>
                    <div>{f.name}</div>
                    {f.description && <div className="co-bld-muted">{f.description}</div>}
                  </div>
                ),
              }))}
              data-testid="build-workflow"
            />
            {gone && (
              <Alert style={{ marginTop: 8 }} type="warning" showIcon message="That workflow no longer exists. Pick another." data-testid="workflow-gone" />
            )}
          </Form.Item>
        )}
        <Form.Item label="Stop for me">
          <Select value={stop} onChange={setStop} options={STOP_OPTIONS} data-testid="build-stop" />
        </Form.Item>
        <Form.Item label="Spending limit (optional)" extra="The build waits for you when it reaches this amount.">
          <InputNumber min={0} step={5} prefix="$" value={limit} onChange={setLimit} data-testid="build-limit" style={{ width: 160 }} />
        </Form.Item>
        <Alert
          type="info"
          showIcon
          message="Safety"
          description="The build never answers guard questions, critical-task approvals or “Allow and run” for you, and it never pushes or merges. A person publishes the work."
        />
      </Form>
    </Modal>
  )
}
