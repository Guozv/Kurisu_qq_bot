import { Link, useSearchParams } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { ErrorState, Loading } from '../../ui'
import { workspace } from '../common'
import { TaskRoutes } from './TaskRoutes'
import { Providers, Usage } from './Inventory'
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
  if (part === 'providers') return <Providers providers={query.data.providers} />
  if (part === 'usage') return <Usage data={query.data} />
  return <TaskRoutes key={query.data.scope} data={query.data} />
}
