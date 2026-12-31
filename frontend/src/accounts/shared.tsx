import { type ReactNode, useEffect, useRef, useState } from 'react'
import { useWritable } from '../api'
import { useNotify } from '../ui'
import css from './accounts.module.css'

export type Row = Record<string, any>
export const hub = '/api/workspace/agent/sites'
export const status = '/api/status'
export const devices = '/api/workspace/devices'
export const connections = '/api/workspace/connections'
export const sports = '/api/sports/users'
export function stamp(value?: number | string) {
  if (!value) return '—'
  const date = new Date(typeof value === 'number' ? value * 1000 : value)
  return Number.isFinite(date.getTime())
    ? date.toLocaleString('zh-CN', {
        timeZone: 'Asia/Shanghai',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hour12: false,
      })
    : '—'
}
export const message = (error: unknown) =>
  error instanceof Error ? error.message : '请求未完成，请核对状态。'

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
        <strong>{title}</strong>
        {detail && <div className="small muted">{detail}</div>}
      </div>
      {children && <div className="row">{children}</div>}
    </div>
  )
}

// Keep tokens, QR codes and private data in the owning view only. Invalidate
// late responses on navigation or pagehide, including back/forward cache.
export function useOnLeave(clear: () => void) {
  const cleanup = useRef(clear)
  cleanup.current = clear
  useEffect(() => {
    function leave() {
      cleanup.current()
    }
    window.addEventListener('pagehide', leave)
    window.addEventListener('kurisu-signout', leave)
    return () => {
      window.removeEventListener('pagehide', leave)
      window.removeEventListener('kurisu-signout', leave)
    }
  }, [])
}

export function useOperation() {
  const canWrite = useWritable('accounts')
  const notify = useNotify()
  const lock = useRef(false)
  const epoch = useRef(0)
  const [busy, set] = useState(false)
  useOnLeave(() => {
    epoch.current++
  })
  useEffect(
    () => () => {
      epoch.current++
    },
    [],
  )
  async function perform<T>(work: () => Promise<T>, question?: string) {
    if (!canWrite || lock.current || (question && !confirm(question))) return
    const current = epoch.current
    lock.current = true
    set(true)
    try {
      const data = await work()
      if (epoch.current === current) return data
    } catch (e) {
      if (epoch.current === current) notify(message(e), 'error')
    } finally {
      lock.current = false
      set(false)
    }
  }
  return { disabled: busy || !canWrite, perform, busy }
}
export async function png(response: Response) {
  const blob = await response.blob()
  if (blob.type !== 'image/png' || !blob.size) throw Error('图片不可用，请刷新重试。')
  return new Promise<string>((resolve, reject) => {
    const reader = new FileReader()
    reader.onload = () => resolve(String(reader.result))
    reader.onerror = () => reject(Error('读取图片失败。'))
    reader.readAsDataURL(blob)
  })
}
