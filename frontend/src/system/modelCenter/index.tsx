import { Link, useSearchParams } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { ErrorState, Loading } from '../../ui'
import { workspace } from '../common'
import { TaskRoutes } from './TaskRoutes'
import { Providers, Usage } from './Inventory'
import { UsageDashboard } from './Usage'
import { type Snapshot } from './snapshot'

export function ModelCenter({ part }: { part: string }) {
  const [params] = useSearchParams()
  const scope = params.get('scope') || 'global'
  const days = params.get('days') || '7'
  const query = useQueryPath<Snapshot>(workspace + 'models?' + new URLSearchParams({ scope, days }))
  if (query.isError)
    return (
      <>
        <ErrorState error={query.error} retry={query.refetch} />
        {(scope !== 'global' || days !== '7') && <Link to="/system/models">返回全局任务路由</Link>}
      </>
    )
  if (!query.data) return <Loading />
  if (part === 'providers') return <Providers data={query.data} />
  if (part === 'usage')
    return query.data.phase >= 5 ? <UsageDashboard data={query.data} /> : <Usage data={query.data} />
  return <TaskRoutes key={query.data.scope} data={query.data} />
}
