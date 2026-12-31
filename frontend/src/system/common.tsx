import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Link, useLocation } from 'react-router-dom'
import { job, post, useQueryPath, useWritable } from '../api'
import { ErrorState, Loading, useNotify } from '../ui'
import css from './system.module.css'

export const workspace = '/api/workspace/'
export const defaults = workspace + 'global'
export const jobs = '/api/management/jobs'
type Scope = 'system' | 'groups'
export interface Group {
  id: string
  name: string
  allowed: boolean
}
export type Data = Record<string, any>
export const stamp = (at?: number) =>
  at
    ? new Date(at * 1000).toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hourCycle: 'h23' })
    : '暂无记录'
export function useSearch(delay = 200) {
  const [text, set] = useState('')
  const [query, commit] = useState('')
  useEffect(() => {
    const timer = setTimeout(() => commit(text.trim()), delay)
    return () => clearTimeout(timer)
  }, [text, delay])
  return { text, set, query }
}

export function useAction(scope: Scope = 'system') {
  const client = useQueryClient()
  const notify = useNotify()
  const [busy, mark] = useState(false)
  const lock = useRef(false)
  const allowed = useWritable(scope)
  const [error, setError] = useState('')
  async function run<T>(
    work: () => Promise<T>,
    success = '已保存',
    confirm?: string,
  ): Promise<T | undefined> {
    if (lock.current || !allowed || (confirm && !window.confirm(confirm))) return
    lock.current = true
    mark(true)
    setError('')
    try {
      const result = await work()
      await client.invalidateQueries({
        predicate: ({ queryKey: [path] }) =>
          typeof path === 'string' &&
          (path.startsWith('/api/workspace/') || path.startsWith('/api/console/') || path.startsWith(jobs)),
      })
      if (success) notify(success)
      return result
    } catch (e) {
      // A failed probe may still update the service health snapshot.
      if (scope === 'system') await client.invalidateQueries({ queryKey: [defaults] })
      const message = e instanceof Error ? e.message : '操作未完成'
      if (message !== '已取消') {
        setError(message)
        notify(message, 'error')
      }
    } finally {
      lock.current = false
      mark(false)
    }
  }
  const send = (path: string, body: unknown, confirm?: string, success?: string) =>
    run(() => post(path, body), success, confirm)
  const execute = (name: string, params: Data, confirm?: string, success?: string) =>
    run(() => job(name, params, { confirm }), success)
  return { busy, disabled: !allowed || busy, run, send, execute, error }
}

export function Load({ path, children }: { path: string; children: (data: Data) => ReactNode }) {
  const query = useQueryPath<Data>(path)
  if (query.isError) return <ErrorState error={query.error} retry={query.refetch} />
  return query.data ? <>{children(query.data)}</> : <Loading />
}
export function Links({ links, label }: { links: Record<string, string>; label: string }) {
  const { pathname } = useLocation()
  const active =
    Object.keys(links)
      .reverse()
      .find((p) => pathname === p || pathname.startsWith(p + '/')) || Object.keys(links)[0]
  return (
    <nav aria-label={label} className={css.links}>
      {Object.entries(links).map(([p, v]) => (
        <Link key={p} to={p} aria-current={p === active ? 'page' : undefined}>
          {v}
        </Link>
      ))}
    </nav>
  )
}
export function Line({
  title,
  detail,
  children,
}: {
  title: ReactNode
  detail?: ReactNode
  children?: ReactNode
}) {
  return (
    <div className={'field-row ' + css.line}>
      <div>
        <div className={css.label}>{title}</div>
        {detail && <div className={css.caption}>{detail}</div>}
      </div>
      {children && <div className="row">{children}</div>}
    </div>
  )
}
export function ListField({
  title,
  value,
  onChange,
  options,
  disabled,
}: {
  title: string
  value: string
  onChange: (v: string) => void
  options: Record<string, string>
  disabled?: boolean
}) {
  return (
    <label className="field">
      {title}
      <select disabled={disabled} value={value} onChange={(e) => onChange(e.target.value)}>
        {Object.entries(options).map(([k, v]) => (
          <option key={k} value={k}>
            {v}
          </option>
        ))}
      </select>
    </label>
  )
}
export function GroupSelect({
  value,
  onChange,
  groups,
  owner = false,
  disabled = false,
  title = '选择群聊',
}: {
  value: string
  onChange: (v: string) => void
  groups: Group[]
  owner?: boolean
  disabled?: boolean
  title?: string
}) {
  return (
    <select value={value} onChange={(e) => onChange(e.target.value)} aria-label={title} disabled={disabled}>
      <option value="">{title}</option>
      {owner && <option value="0">主人私聊</option>}
      {groups
        .filter((g) => g.allowed)
        .map((g) => (
          <option key={g.id} value={g.id}>
            {g.name} · {g.id}
          </option>
        ))}
    </select>
  )
}
