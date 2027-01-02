import { Link } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import { useQueryPath } from '../../api'
import { StatusBadge, type Snapshot } from './snapshot'
import css from './effective.module.css'

export function EffectiveModels({ scope = 'global', tasks }: { scope?: string; tasks: string[] }) {
  const query = useQueryPath<Snapshot>('/api/workspace/models?' + new URLSearchParams({ scope, days: '7' }))
  const d = query.data
  // A failed or obsolete projection cannot establish an effective model for a different audience.
  if (query.isError || !d || d.scope !== scope) return null
  const rows = d.tasks.filter((t) => tasks.includes(t.id))
  if (!rows.length) return null
  return (
    <div className={css.routes} role="group" aria-label="生效模型">
      <span>模型中心</span>
      {rows.map((t) => {
        const name = d.providers.find((p) => p.id === t.provider)?.name || t.provider
        return (
          <Link
            key={t.id}
            to={'/system/models?' + new URLSearchParams({ scope, task: t.id })}
            title={t.origin}
          >
            <span>
              {t.name} · {name || '未指定'}
              {t.model && t.model !== name ? ' / ' + t.model : ''}
            </span>
            {t.status !== 'ready' && <StatusBadge value={t.status} />}
            <ArrowUpRight size={13} />
          </Link>
        )
      })}
    </div>
  )
}
