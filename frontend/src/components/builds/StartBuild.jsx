import { useEffect, useState } from 'react'
import { Alert, Form, Input, InputNumber, Modal, Radio, Select, message } from 'antd'
import { api } from '../../api'
import { STOP_OPTIONS, TEMPLATE_OPTIONS } from './builds'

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

  useEffect(() => {
    if (open) setPid(projectId || null)
  }, [open, projectId])

  const ok = !!pid && title.trim().length > 0 && goal.trim().length > 0
  const submit = async () => {
    setBusy(true)
    try {
      const b = await api.startBuild(pid, {
        title: title.trim(),
        goal: goal.trim(),
        template,
        stop_mode: stop,
        budget_usd: limit == null || limit === '' ? null : Number(limit),
      })
      message.success('The build has started. First it writes a plan for you to check.')
      onStarted?.(b)
    } catch (e) {
      message.error(e.message || 'Could not start the build')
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
          </Radio.Group>
          <div className="co-bld-muted" style={{ marginTop: 4 }} data-testid="template-hint">{TEMPLATE_OPTIONS.find((o) => o.value === template)?.hint}</div>
        </Form.Item>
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
