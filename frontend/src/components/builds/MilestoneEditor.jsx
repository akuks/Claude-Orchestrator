import { Button, Input, Space } from 'antd'
import { ArrowDownOutlined, ArrowUpOutlined, DeleteOutlined, PlusOutlined } from '@ant-design/icons'
import { emptyMilestone, moveItem } from './builds'

const MAX = 20

// Edit, reorder, add and remove milestones, plus the one-line test command (when `test` is given).
// Controlled: `items` is the list being edited, `onItems` gets the next list.
export default function MilestoneEditor({ items, onItems, test, onTest, onSave, saveLabel, onCancel, busy, hint, testId = 'plan-editor' }) {
  const set = (i, field, value) => onItems(items.map((m, k) => (k === i ? { ...m, [field]: value } : m)))
  const filled = items.length > 0 && items.every((m) => String(m.title || '').trim())
  return (
    <div className="co-bld-editor" data-testid={testId}>
      {hint && <div className="co-bld-muted" style={{ marginBottom: 8 }}>{hint}</div>}
      {items.map((m, i) => (
        <div key={m.key || `new-${i}`} className="co-bld-ms-edit" data-testid={`ms-row-${i}`}>
          <div className="co-bld-ms-edit-head">
            <b>Milestone {i + 1}</b>
            <Space size={2}>
              <Button size="small" type="text" icon={<ArrowUpOutlined />} aria-label={`Move milestone ${i + 1} up`} data-testid={`ms-up-${i}`} disabled={i === 0} onClick={() => onItems(moveItem(items, i, -1))} />
              <Button size="small" type="text" icon={<ArrowDownOutlined />} aria-label={`Move milestone ${i + 1} down`} data-testid={`ms-down-${i}`} disabled={i === items.length - 1} onClick={() => onItems(moveItem(items, i, 1))} />
              <Button size="small" type="text" danger icon={<DeleteOutlined />} aria-label={`Remove milestone ${i + 1}`} data-testid={`ms-remove-${i}`} onClick={() => onItems(items.filter((_, k) => k !== i))} />
            </Space>
          </div>
          <Input placeholder="Short title" maxLength={120} value={m.title} data-testid={`ms-title-${i}`} onChange={(e) => set(i, 'title', e.target.value)} />
          <Input.TextArea placeholder="What this milestone builds" autoSize={{ minRows: 2, maxRows: 6 }} maxLength={4000} value={m.goal} data-testid={`ms-goal-${i}`} onChange={(e) => set(i, 'goal', e.target.value)} />
          <Input placeholder="Done when… (how you can tell it works)" maxLength={1000} value={m.done_when} data-testid={`ms-done-${i}`} onChange={(e) => set(i, 'done_when', e.target.value)} />
        </div>
      ))}
      <Button icon={<PlusOutlined />} disabled={items.length >= MAX} data-testid="ms-add" onClick={() => onItems([...items, emptyMilestone()])}>
        Add a milestone
      </Button>
      {onTest && (
        <div style={{ marginTop: 12 }}>
          <div className="co-bld-label">How to check the work</div>
          <Input
            placeholder="One command that runs the tests, for example: npm test"
            value={test}
            data-testid="plan-test-command"
            onChange={(e) => onTest(e.target.value)}
          />
          <div className="co-bld-muted">{String(test || '').trim() ? 'Run after each milestone.' : 'No tests are run.'}</div>
        </div>
      )}
      {(onSave || onCancel) && (
        <Space style={{ marginTop: 12 }}>
          {onSave && (
            <Button type="primary" loading={busy} disabled={!filled} data-testid="editor-save" onClick={onSave}>
              {saveLabel}
            </Button>
          )}
          {onCancel && <Button onClick={onCancel} data-testid="editor-cancel">Cancel</Button>}
        </Space>
      )}
    </div>
  )
}
