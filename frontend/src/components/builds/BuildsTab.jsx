import { useCallback, useEffect, useState } from 'react'
import { Button, Empty, Skeleton, Tag } from 'antd'
import { PlusOutlined } from '@ant-design/icons'
import { api } from '../../api'
import StartBuild from './StartBuild'
import { money, statusTone, statusWord } from './builds'
import './builds.css'

// The project page's Builds tab: its builds, newest first, and the button to start one.
export default function BuildsTab({ project, canAct }) {
  const [rows, setRows] = useState(null)
  const [failed, setFailed] = useState(false)
  const [starting, setStarting] = useState(false)

  const load = useCallback(async () => {
    try {
      setRows(await api.listBuilds(project.id))
      setFailed(false)
    } catch (_) {
      setFailed(true)
    }
  }, [project.id])
  useEffect(() => {
    load()
  }, [load])

  return (
    <div data-testid="builds-tab">
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8, gap: 8 }}>
        <span className="co-bld-muted">Build a whole project from an idea, one milestone at a time.</span>
        {canAct && (
          <Button type="primary" icon={<PlusOutlined />} data-testid="builds-new" onClick={() => setStarting(true)}>
            Build a project
          </Button>
        )}
      </div>
      {failed && <div className="co-bld-muted" data-testid="builds-error">Could not load the builds. <a onClick={load}>Try again</a></div>}
      {rows == null && !failed && <Skeleton active />}
      {rows && rows.length === 0 && <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="No builds on this project yet." data-testid="builds-empty" />}
      {(rows || []).map((b) => (
        <div key={b.id} className="co-bld-list-row" data-testid={`build-row-${b.id}`}>
          <div style={{ minWidth: 0 }}>
            <a href={`#/builds/${encodeURIComponent(b.id)}`} style={{ fontWeight: 600 }}>{b.title}</a>
            <div className="co-bld-muted">
              {(b.milestones || []).filter((m) => m.status === 'done').length} of {(b.milestones || []).length} milestones done · {money(b.spent_usd)}
            </div>
          </div>
          <Tag color={statusTone(b.status)}>{statusWord(b.status)}</Tag>
        </div>
      ))}
      <StartBuild
        open={starting}
        projectId={project.id}
        onClose={() => setStarting(false)}
        onStarted={(b) => {
          setStarting(false)
          window.location.hash = `#/builds/${encodeURIComponent(b.id)}`
        }}
      />
    </div>
  )
}
