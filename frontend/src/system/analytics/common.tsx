import { useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { post, useWritable } from '../../api'
import { useNotify, ErrorState, Loading, Switch } from '../../ui'
import css from './analytics.module.css'

export const root = '/api/workspace/'
export const agent = root + 'agent/'
export const pct = (value?: number | null) => (value == null ? '—' : value + '%')
export const ratio = (n: number, total: number) => (total ? ((100 * n) / total).toFixed(1) + '%' : '—')
export const ms = (v?: number | null) => (v == null ? '—' : v + ' ms')
export const stamp = (at: number) =>
  at
    ? new Date(at * 1000).toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        hour12: false,
      })
    : '—'
export const describe = (counts: Record<string, number>, labels: Record<string, string>) =>
  Object.entries(counts || {})
    .filter(([, n]) => n)
    .map(([k, n]) => (labels[k] || k) + ' ' + n)
    .join(' · ')

export function Metrics({ values }: { values: Record<string, ReactNode> }) {
  return (
    <dl className={css.metrics}>
      {Object.entries(values).map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{value ?? '—'}</dd>
        </div>
      ))}
    </dl>
  )
}

export function Choices<T extends string | number>({
  label,
  items,
  value,
  change,
}: {
  label: string
  items: [T, string][]
  value: T
  change: (v: T) => void
}) {
  return (
    <div role="group" aria-label={label} className="row">
      {items.map(([val, name]) => (
        <button key={val} aria-pressed={val === value} onClick={() => change(val)}>
          {name}
        </button>
      ))}
    </div>
  )
}

type Read = { isFetching: boolean; refetch: () => unknown; error: unknown }
export function Reload({ query, label = '刷新统计' }: { query: Read; label?: string }) {
  return (
    <button disabled={query.isFetching} onClick={() => void query.refetch()}>
      <RefreshCw size={14} />
      {label}
    </button>
  )
}
export function Wait({ query }: { query: Read }) {
  return query.error ? <ErrorState error={query.error} retry={() => void query.refetch()} /> : <Loading />
}
export function Toggle({
  label,
  hint,
  disabled,
  checked,
  onChange,
}: {
  label: string
  hint?: ReactNode
  disabled: boolean
  checked: boolean
  onChange: (v: boolean) => void
}) {
  return (
    <div className="field-row">
      <div className={css.hint}>
        <strong>{label}</strong>
        {hint && <div className="small muted">{hint}</div>}
      </div>
      <Switch label={label} checked={checked} disabled={disabled} onChange={onChange} />
    </div>
  )
}
export function useControl(prefix: string) {
  const writable = useWritable('system')
  const client = useQueryClient()
  const notify = useNotify()
  const [busy, setBusy] = useState(false)
  const locked = useRef(false)
  async function save(path: string, body: object, label: string, confirm?: string) {
    if (!writable || locked.current || (confirm && !window.confirm(confirm))) return false
    locked.current = true
    setBusy(true)
    try {
      await post(path, body)
      notify(label, 'ok')
      return true
    } catch (error) {
      notify((error as Error).message, 'error')
      return false
    } finally {
      // Refresh state after a lost acknowledgement. Never replay these operations.
      await client.invalidateQueries({
        predicate: (q) => {
          const key = String(q.queryKey[0])
          return key.startsWith(prefix) || key.startsWith(root + 'models')
        },
      })
      locked.current = false
      setBusy(false)
    }
  }
  return { save, disabled: !writable || busy }
}
