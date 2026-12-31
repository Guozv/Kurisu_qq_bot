import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { ChevronLeft, ChevronRight, ExternalLink } from 'lucide-react'
import { operationId, post, useQueryPath, useWritable } from '../api'
import { Badge, ErrorState, Loading, useNotify } from '../ui'
import css from './agent.module.css'

// Server projections vary by task type. The fields used for authorization and
// version checks are always explicit, while read-only result rows vary by tool.
export type Row = Record<string, any>
export type Versioned = { id: string; version: number }
export type Project = { id: number; name: string; status?: string }
export const root = '/api/workspace/agent/'
export const id = (key: string | number) => encodeURIComponent(key)
export const local = (seconds?: number) =>
  seconds ? new Date((seconds + 28800) * 1000).toISOString().slice(0, 16) : ''
export const stamp = (seconds?: number) => local(seconds).replace('T', ' ') || '—'
export const epoch = (value: string) => (value ? Date.parse(value + '+08:00') / 1000 : 0)
export const words = (text: string) => text.trim().split(/\s+/).filter(Boolean)
export const selection = (value: Versioned) => ({ id: value.id, version: value.version })
export const names: Record<string, string> = {
  research: '深度研究',
  read: '网页与 PDF',
  watch: '变化监控',
  github: 'GitHub 监控',
  schedule: '定时研究',
  workflow: '多步委托',
  goal: '长期目标',
  patrol: '巡查',
  ddl: 'DDL 提醒',
  pixiv: 'Pixiv 下载',
  bili: 'B 站下载',
}
export const actions: Record<string, string> = {
  approve: '确认启动',
  pause: '暂停',
  resume: '恢复',
  cancel: '取消任务',
  edit: '修改',
  retry: '重新执行',
  check: '立即检查',
  run_now: '立即检查',
  complete: '结束',
  delete: '删除',
  resend: '重发',
  resend_file: '以文件重发',
}
const states: Record<string, string> = {
  awaiting: '待确认',
  queued: '排队中',
  running: '执行中',
  paused: '已暂停',
  failed: '失败',
  cancelled: '已取消',
  done: '已完成',
  expired: '已到期',
  completed: '已完成',
  active: '进行中',
  ready: '就绪',
  sent: '已送达',
  sending: '投递中',
  pending: '待处理',
  uncertain: '待核对',
  none: '未投递',
  unavailable: '不可用',
  stopped: '已停止',
}

export function State({ value, label }: { value: string; label?: string }) {
  const tone = ['failed', 'uncertain'].includes(value)
    ? 'danger'
    : ['awaiting', 'paused', 'pending'].includes(value)
      ? 'warn'
      : ['running', 'queued', 'sending'].includes(value)
        ? 'info'
        : ['active', 'ready', 'done', 'completed', 'sent'].includes(value)
          ? 'ok'
          : 'muted'
  return <Badge tone={tone}>{label || states[value] || value}</Badge>
}

export function External({ url, children }: { url?: string; children: ReactNode }) {
  return url && /^https?:\/\//i.test(url) ? (
    <a target="_blank" rel="noopener noreferrer" href={url}>
      {children} <ExternalLink size={12} />
    </a>
  ) : (
    <>{children}</>
  )
}

export function Nav({
  base,
  current,
  items,
}: {
  base: string
  current: string
  items: Record<string, string>
}) {
  return (
    <nav className={css.nav} aria-label="视图">
      {Object.entries(items).map(([path, title]) => (
        <Link
          key={path}
          to={'/agent/' + base + '/' + path}
          aria-current={path === current ? 'page' : undefined}
        >
          {title}
        </Link>
      ))}
    </nav>
  )
}

export function Pager({
  offset,
  size = 20,
  more,
  move,
  total,
}: {
  offset: number
  size?: number
  more: boolean
  move: (n: number) => void
  total?: number
}) {
  if (!offset && !more) return null
  return (
    <div className={css.page}>
      {total != null && <span>共 {total} 条</span>}
      <button disabled={!offset} onClick={() => move(Math.max(0, offset - size))} aria-label="上一页">
        <ChevronLeft size={15} />
      </button>
      第 {Math.floor(offset / size) + 1} 页
      <button disabled={!more} onClick={() => move(offset + size)} aria-label="下一页">
        <ChevronRight size={15} />
      </button>
    </div>
  )
}

export function View<T = Row>({
  path,
  children,
  interval,
}: {
  path: string
  children: (data: T) => ReactNode
  interval?: number
}) {
  const q = useQueryPath<T>(root + path, { refetchInterval: interval ?? false })
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  return q.data ? <>{children(q.data)}</> : <Loading />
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
    <div className="field-row">
      <div className={css.copy}>
        <div>{title}</div>
        {detail && <div className="muted small">{detail}</div>}
      </div>
      {children && <div className="row">{children}</div>}
    </div>
  )
}

export function Text({ children }: { children: ReactNode }) {
  return <div className={css.text}>{children}</div>
}

export function Field({ title, children }: { title: ReactNode; children: ReactNode }) {
  return (
    <label className="field">
      {title}
      {children}
    </label>
  )
}

export function Choices({ choices }: { choices: Record<string, string> }) {
  return (
    <>
      {Object.entries(choices).map(([key, label]) => (
        <option key={key} value={key}>
          {label}
        </option>
      ))}
    </>
  )
}

export function Projects({ projects }: { projects: Project[] }) {
  return (
    <>
      <option value="0">通用</option>
      {projects.map((p) => (
        <option key={p.id} value={p.id}>
          {p.name}
          {p.status === 'archived' ? '（已归档）' : ''}
        </option>
      ))}
    </>
  )
}

// Keep the same nonce when a user retries an unchanged submission after a
// connection failure. Never persist a request body to browser storage.
export function useNonce() {
  const pending = useRef({ json: '', key: '' })
  return (payload: unknown) => {
    const json = JSON.stringify(payload)
    if (pending.current.json !== json) pending.current = { json, key: operationId() }
    return pending.current.key
  }
}

type Options = { ask?: string; message?: string; refresh?: boolean }
export function useAction() {
  const enabled = useWritable('agent')
  const client = useQueryClient()
  const notify = useNotify()
  const lock = useRef(false)
  const mounted = useRef(false)
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    mounted.current = true
    return () => {
      mounted.current = false
    }
  }, [])
  async function run<T>(operation: () => Promise<T>, options: Options = {}): Promise<T | undefined> {
    if (!enabled || lock.current || (options.ask && !window.confirm(options.ask))) return
    lock.current = true
    setBusy(true)
    try {
      const result = await operation()
      if (options.refresh !== false) {
        await client.invalidateQueries({
          predicate: (q) => {
            const path = q.queryKey[0]
            return typeof path === 'string' && (path.startsWith(root) || path === '/api/workspace/reminders')
          },
        })
      }
      if (!mounted.current) return
      const receipt = (result as Row)?.receipt
      if (options.message !== '' && (receipt || options.message || options.refresh !== false))
        notify(receipt || options.message || '已保存。', 'ok')
      return result
    } catch (e) {
      if (mounted.current) notify(e instanceof Error ? e.message : '操作未完成，请刷新核对。', 'error')
    } finally {
      lock.current = false
      if (mounted.current) setBusy(false)
    }
  }
  function send<T = Row>(path: string, body: unknown, options: Options = {}) {
    return run(
      () => post<T>(root + path, body, path.startsWith('patrol/') ? { timeout: 305000 } : undefined),
      options,
    )
  }
  return { busy, disabled: !enabled || busy, run, send }
}

export function Delivery({ item }: { item: Row }) {
  const a = useAction()
  const act = (action: 'received' | 'retry') =>
    a.send(
      'digest/delivery/' + id(item.delivery_id ?? item.id),
      {
        action,
        confirmed: true,
        status: item.delivery_status ?? item.status,
        attempts: item.attempts,
      },
      {
        ask:
          action === 'received'
            ? '已在 QQ 收到这一部分？确认后会继续投递尚未发出的详情。'
            : '已核对 QQ 并确认没有收到？补发可能产生重复消息。',
        message: action === 'received' ? '已确认送达。' : '已加入投递队列。',
      },
    )
  return (
    <>
      <button disabled={a.disabled} onClick={() => act('received')}>
        已收到
      </button>
      <button disabled={a.disabled} onClick={() => act('retry')}>
        未收到，补发
      </button>
    </>
  )
}
