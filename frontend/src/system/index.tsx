import { lazy, Suspense } from 'react'
import { useLocation } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { Loading, PageHeader, Tabs } from '../ui'
import { Features, Permissions } from './Features'
import { Models } from './Models'
import { Tools, Activity } from './Tools'

const Analytics = lazy(() => import('./analytics'))
const sections = [
  ['features', '全局开关'],
  ['models', '模型与分流'],
  ['analytics', '运行监控'],
  ['permissions', '权限与限制'],
  ['tools', '工具与订阅'],
  ['activity', '操作记录'],
].map(([key, label]) => ({ key, label, to: '/system/' + key }))

export default function System() {
  const [, area, part = '', tab = ''] = useLocation().pathname.split('/').filter(Boolean)
  const current = sections.find((i) => i.key === area)?.key || 'features'
  const cache = useQueryClient()
  return (
    <>
      <PageHeader
        title="系统"
        actions={
          <button onClick={() => cache.invalidateQueries({ type: 'active' })}>
            <RefreshCw size={14} /> 刷新
          </button>
        }
      />
      <Tabs active={current} label="系统栏目" items={sections} />
      <Suspense fallback={<Loading />}>
        {current === 'analytics' ? (
          <Analytics />
        ) : current === 'permissions' ? (
          <Permissions />
        ) : current === 'models' ? (
          <Models part={part} tab={tab} />
        ) : current === 'tools' ? (
          <Tools part={part} />
        ) : current === 'activity' ? (
          <Activity />
        ) : (
          <Features />
        )}
      </Suspense>
    </>
  )
}
