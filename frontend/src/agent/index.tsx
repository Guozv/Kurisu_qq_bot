import { useState } from 'react'
import { Navigate, useLocation } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { Plus, RefreshCw } from 'lucide-react'
import { PageHeader, Tabs } from '../ui'
import { root } from './common'
import Tasks, { NewTask } from './tasks'
import Goals from './goals'
import Patrol from './patrol'
import Library, { Pending } from './library'
import Inbox from './inbox'
import css from './agent.module.css'

const views = [
  ['tasks', '全部任务'],
  ['pending', '待处理'],
  ['goals', '长期目标'],
  ['patrol', '巡查与查询'],
  ['library', '项目与资料'],
  ['inbox', '收件箱'],
].map(([key, label]) => ({ key, label, to: '/agent/' + key }))

export default function Agent() {
  const { pathname, search } = useLocation()
  const [, section, part = '', item = ''] = pathname.split('/').filter(Boolean)
  const project = new URLSearchParams(search).get('project') || ''
  const active = views.find((v) => v.key === section)?.key || 'tasks'
  const [creating, setCreating] = useState(false)
  const client = useQueryClient()
  const refresh = () =>
    client.invalidateQueries({
      predicate: (q) => {
        const path = q.queryKey[0]
        return (
          typeof path === 'string' &&
          (path.startsWith(root) ||
            path.startsWith('/api/gemini-mail') ||
            ['/api/workspace/reminders', '/api/workspace/groups'].includes(path))
        )
      },
    })
  if (active === 'patrol' && part === 'notifications')
    return <Navigate replace to="/agent/inbox/notifications" />
  return (
    <div className={css.agent}>
      <PageHeader
        title="个人助手"
        subtitle="主人私聊 · 北京时间"
        actions={
          <>
            <button onClick={() => refresh()}>
              <RefreshCw size={15} />
              刷新
            </button>
            <button className="primary" onClick={() => setCreating(true)}>
              <Plus size={16} />
              新建任务
            </button>
          </>
        }
      />
      <Tabs items={views} active={active} label="个人助手栏目" />
      {active === 'pending' ? (
        <Pending />
      ) : active === 'goals' ? (
        <Goals gid={part} events={item === 'events'} />
      ) : active === 'patrol' ? (
        <Patrol part={part} item={item} />
      ) : active === 'library' ? (
        <Library part={part} item={item || (/^\d+$/.test(project) ? project : '')} />
      ) : active === 'inbox' ? (
        <Inbox part={part} />
      ) : (
        <Tasks part={part} item={item} />
      )}
      {creating && <NewTask onClose={() => setCreating(false)} />}
    </div>
  )
}
