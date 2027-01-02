import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { flexRender, getCoreRowModel, useReactTable, type ColumnDef } from '@tanstack/react-table'
import { job, operationId, post, useWritable } from '../api'
import { Empty, ErrorState, Loading, Switch, useNotify } from '../ui'
import s from './groups.module.css'

export const GROUPS = '/api/workspace/groups'
export const FREQUENCY = { default: '跟随全局', restrained: '克制', normal: '适中', active: '活跃' }
export const EAGERNESS = { low: '低', normal: '标准', high: '高' }
export const BACKENDS = { default: '跟随全局', deepseek: 'DeepSeek', gpt: 'GPT' }
export const TIBO_SECTIONS = {
  off: '不接收',
  reset: '重置相关',
  product: 'GPT / Codex 动态',
  all: '全部公告',
}
export type Group = {
  id: string
  name: string
  allowed: boolean
  joined?: boolean | null
  member_count?: number | null
  backend: string
  autoreply: boolean
}
export type Directory = { items: Group[]; stale: boolean; at: number; error?: string }
export type Data = Record<string, any>
export const stamp = (ts: number) =>
  ts ? new Date(ts * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false }) : '暂无记录'
export const params = (values: Record<string, string | number>) =>
  new URLSearchParams(Object.entries(values).map(([k, v]) => [k, String(v)])).toString()
export const validId = (id: string) => /^[1-9][0-9]{0,18}$/.test(id)

export function useAction(
  domain: 'groups' | 'stickers' | 'system' = 'groups',
  feedback: 'toast' | 'inline' = 'toast',
) {
  const writable = useWritable(domain)
  const cache = useQueryClient()
  const notify = useNotify()
  const [busy, setBusy] = useState(false)
  const lock = useRef(false)
  const [failure, setFailure] = useState<Error & { status?: number }>()
  const id = useRef({ key: '', value: '' })
  // Retain the same operation ID for a retry of an unchanged draft after a lost response.
  function versioned(path: string, body: Data) {
    const key = JSON.stringify([path, body])
    if (id.current.key !== key) id.current = { key, value: operationId() }
    return post(path, { ...body, operation_id: id.current.value })
  }
  async function run(work: () => Promise<any>, message?: string) {
    if (!writable || lock.current) return false
    lock.current = true
    setFailure(undefined)
    setBusy(true)
    try {
      const value = await work()
      id.current.key = ''
      await cache.invalidateQueries({
        predicate: (q) => {
          const path = String(q.queryKey[0])
          return [
            GROUPS,
            '/api/workspace/tasks',
            '/api/workspace/reasoning/',
            '/api/workspace/events',
            '/api/workspace/cs-directory',
            '/api/profiles/',
            '/api/management/stickers',
            '/api/workspace/global',
            '/api/workspace/models',
          ].some((prefix) => path.startsWith(prefix))
        },
      })
      if (feedback === 'toast') notify(message || value?.result || '已更新', 'ok')
      return true
    } catch (e) {
      const error = e instanceof Error ? e : new Error('未能完成操作')
      setFailure(error)
      if (feedback === 'toast') notify(error.message, 'error')
      return false
    } finally {
      setBusy(false)
      lock.current = false
    }
  }
  const submit = (action: string, body: Data, confirm?: string) => run(() => job(action, body, { confirm }))
  return { run, submit, versioned, writable, disabled: !writable || busy, busy, failure }
}

export function useSearch() {
  const [input, setInput] = useState('')
  const [query, setQuery] = useState('')
  const [offset, page] = useState(0)
  useEffect(() => {
    const timer = setTimeout(() => {
      setQuery(input.trim())
      page(0)
    }, 250)
    return () => clearTimeout(timer)
  }, [input])
  const search = (label: string, maxLength = 100) => (
    <input
      type="search"
      value={input}
      maxLength={maxLength}
      aria-label={label}
      placeholder={label}
      onChange={(e) => setInput(e.target.value)}
    />
  )
  return { query, offset, page, search }
}

export function Status({ query }: { query: { error: unknown; refetch: () => unknown } }) {
  return query.error ? <ErrorState error={query.error} retry={() => void query.refetch()} /> : <Loading />
}

export function Pager({
  offset,
  total,
  size,
  page,
}: {
  offset: number
  total: number
  size: number
  page: (v: number) => void
}) {
  return (
    <div className="row small muted">
      <span>共 {total} 项</span>
      {(offset > 0 || total > size) && (
        <>
          <button disabled={!offset} onClick={() => page(Math.max(0, offset - size))}>
            上一页
          </button>
          {1 + Math.floor(offset / size)} / {Math.ceil(total / size)}
          <button disabled={offset + size >= total} onClick={() => page(offset + size)}>
            下一页
          </button>
        </>
      )}
    </div>
  )
}

export function Grid<T extends Data>({
  rows,
  columns,
  empty,
}: {
  rows: T[]
  columns: ColumnDef<T>[]
  empty: string
}) {
  const table = useReactTable({ data: rows, columns, getCoreRowModel: getCoreRowModel() })
  if (!rows.length) return <Empty title={empty} />
  return (
    <div className="table-wrap">
      <table>
        <thead>
          {table.getHeaderGroups().map((h) => (
            <tr key={h.id}>
              {h.headers.map((x) => (
                <th key={x.id}>{flexRender(x.column.columnDef.header, x.getContext())}</th>
              ))}
            </tr>
          ))}
        </thead>
        <tbody>
          {table.getRowModel().rows.map((r) => (
            <tr key={r.id}>
              {r.getVisibleCells().map((c) => (
                <td key={c.id}>{flexRender(c.column.columnDef.cell, c.getContext())}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

export function Toggle({
  label,
  checked,
  disabled,
  onChange,
  hint,
}: {
  label: string
  checked: boolean
  disabled: boolean
  onChange: (v: boolean) => void
  hint?: ReactNode
}) {
  return (
    <div className="field-row">
      <div>
        <strong>{label}</strong>
        {hint && <div className="muted small">{hint}</div>}
      </div>
      <Switch label={label} checked={checked} disabled={disabled} onChange={onChange} />
    </div>
  )
}

export function Choices({
  label,
  items,
  value,
  onChange,
  disabled = false,
}: {
  label: string
  items: Record<string, string>
  value: string
  onChange: (v: string) => void
  disabled?: boolean
}) {
  return (
    <div className={s.choices} role="group" aria-label={label}>
      {Object.entries(items).map(([v, text]) => (
        <button
          type="button"
          key={v}
          aria-pressed={v === value}
          disabled={disabled}
          onClick={() => v !== value && onChange(v)}
        >
          {text}
        </button>
      ))}
    </div>
  )
}

export function Metrics({ values }: { values: Record<string, ReactNode> }) {
  return (
    <dl className={s.metrics}>
      {Object.entries(values).map(([k, v]) => (
        <div key={k}>
          <dt>{k}</dt>
          <dd>{v ?? '—'}</dd>
        </div>
      ))}
    </dl>
  )
}
