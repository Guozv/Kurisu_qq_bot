import { createContext, useContext } from 'react'
import { QueryClient, useQuery } from '@tanstack/react-query'

export const modules = ['groups', 'agent', 'relay', 'stickers', 'accounts', 'system'] as const
export type Module = (typeof modules)[number]
export interface Capabilities {
  writable: Module[]
  default_console: boolean
  version: string
}
export const Access = createContext<Capabilities>({ writable: [], default_console: false, version: '' })
export function useWritable(module: Module) {
  return useContext(Access).writable.includes(module)
}

export const queryClient = new QueryClient({
  defaultOptions: {
    queries: { staleTime: 8_000, gcTime: 180_000, retry: false, refetchOnWindowFocus: false },
    mutations: { retry: false },
  },
})

interface Session {
  authenticated: boolean
  csrf_token?: string
  restore?: string
}
let csrf = ''
let epoch = 0
let restoring: Promise<Session> | undefined
export class ApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
    readonly data?: any,
  ) {
    super(message)
  }
}
export const operationId = () => crypto.randomUUID()

// All console traffic uses the capability-checked namespace, even on the default route.
export function apiUrl(path: string) {
  if (!path.startsWith('/api/') || /[\\#\r\n]/.test(path)) throw new Error('接口地址无效')
  const parsed = new URL('/console' + path, location.origin)
  if (!parsed.pathname.startsWith('/console/api/')) throw new Error('接口地址无效')
  return parsed.pathname + parsed.search
}

type Options = RequestInit & { timeout?: number }
async function send(path: string, options: Options) {
  const { timeout = 25_000, signal, ...init } = options
  const controller = new AbortController()
  const abort = () => controller.abort()
  if (signal?.aborted) abort()
  else signal?.addEventListener('abort', abort, { once: true })
  const timer = window.setTimeout(abort, timeout)
  const headers = new Headers(init.headers)
  if (csrf && !headers.has('X-CSRF-Token') && (init.method || 'GET') !== 'GET')
    headers.set('X-CSRF-Token', csrf)
  try {
    return await fetch(apiUrl(path), {
      ...init,
      credentials: 'same-origin',
      cache: 'no-store',
      redirect: 'error',
      headers,
      signal: controller.signal,
    })
  } catch (e) {
    if (signal?.aborted) throw e
    const read = !init.method || init.method === 'GET'
    throw new ApiError(
      read ? '读取超时或连接中断，请重新读取。' : '连接中断，操作结果未知。请先核对记录，系统不会自动重发。',
      0,
    )
  } finally {
    clearTimeout(timer)
    signal?.removeEventListener('abort', abort)
  }
}

async function check(res: Response) {
  if (res.ok) return res
  const body = await res.json().catch(() => ({}))
  const generic: Record<number, string> = {
    401: '登录已过期，请重新登录。',
    403: '当前操作未获授权。',
    404: '内容不存在或已过期。',
    409: '内容已更新，请核对最新版本。',
    422: '请检查表单内容。',
    429: '操作过于频繁，请稍后再试。',
  }
  throw new ApiError(
    typeof body?.detail === 'string' ? body.detail : generic[res.status] || '管理服务暂时不可用。',
    res.status,
    body,
  )
}

async function sessionRequest() {
  const read = async (): Promise<Session> => (await check(await send('/api/session', {}))).json()
  let data = await read()
  if (!data.authenticated && data.restore) {
    const restored = await send('/api/session/restore', {
      method: 'POST',
      headers: { 'X-CSRF-Token': data.restore },
    })
    data = restored.ok ? await restored.json() : await read()
    if (!data.authenticated) data = await read()
  }
  return data
}

export async function session() {
  if (!restoring) {
    const active = epoch
    restoring = sessionRequest()
      .then((info) => {
        if (active === epoch) csrf = info.csrf_token || ''
        return info
      })
      .finally(() => {
        restoring = undefined
      })
  }
  return restoring
}
export function clearSession() {
  csrf = ''
  epoch++
  queryClient.clear()
  window.dispatchEvent(new Event('kurisu-signout'))
}
export async function login(password: string, remember: boolean) {
  const r = await send('/api/login', json({ password, remember }))
  if (r.status === 401) throw new ApiError('密码不正确，请重新输入。', 401)
  const data: Session = await (await check(r)).json()
  if (!data.csrf_token) throw new Error('管理服务没有返回登录凭证。')
  epoch++
  csrf = data.csrf_token
}
export async function logout() {
  try {
    // A sibling tab might have signed in again. Check the active session once,
    // without exchanging a device cookie or replaying a failed logout.
    const actual: Session = await (await check(await send('/api/session', {}))).json()
    if (actual.authenticated && actual.csrf_token) {
      await check(
        await send('/api/logout', { method: 'POST', headers: { 'X-CSRF-Token': actual.csrf_token } }),
      )
    }
  } finally {
    clearSession()
  }
}
export async function request(path: string, options: Options = {}): Promise<Response> {
  const current = epoch
  const token = csrf
  const res = await send(path, options)
  if (epoch !== current) throw new ApiError('会话已切换。', 401)
  // A different tab may have rotated the session cookie since this tab
  // obtained its CSRF token. Refresh only authentication, never the write.
  if (res.status === 403 && token && options.method && options.method !== 'GET') {
    const info = await res
      .clone()
      .json()
      .catch(() => ({}))
    if (info?.detail === '页面验证已失效，请重新登录。') {
      if (token === csrf && !(await session()).authenticated) clearSession()
      throw new ApiError('登录状态已变更，操作未提交。核对后可再次操作。', 403)
    }
  }
  if (res.status !== 401 || !token) return check(res)
  if (token === csrf && !(await session()).authenticated) {
    clearSession()
    throw new ApiError('登录已过期，请重新登录。', 401)
  }
  if (epoch !== current) throw new ApiError('会话已切换。', 401)
  if (options.method && options.method !== 'GET')
    throw new ApiError('登录已恢复，请先核对上次操作。未重复提交。', 401)
  const retried = await send(path, options)
  if (retried.status === 401) clearSession()
  return check(retried)
}

function json(body: unknown) {
  return { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
}
export async function get<T = any>(path: string, signal?: AbortSignal): Promise<T> {
  return (await request(path, { signal })).json()
}
export async function post<T = any>(
  path: string,
  body: unknown,
  opts: Pick<Options, 'signal' | 'timeout'> = {},
): Promise<T> {
  const response = await request(path, { ...json(body), ...opts })
  return response.status === 204 ? (undefined as T) : response.json()
}
export function useQueryPath<T = any>(
  path: string,
  options?: { enabled?: boolean; refetchInterval?: number | false; staleTime?: number },
) {
  return useQuery<T>({ queryKey: [path], queryFn: ({ signal }) => get<T>(path, signal), ...options })
}

// Same opaque pending IDs as the original console. Never save command text or private replies.
const prefix = 'kurisu.pending.'
const pending = new Map<string, string>()
const inflight = new Map<string, Promise<any>>()
const jobsBase = '/api/management/jobs'
function sorted(value: any): any {
  if (Array.isArray(value)) return value.map(sorted)
  return value && typeof value === 'object'
    ? Object.fromEntries(
        Object.keys(value)
          .sort()
          .map((k) => [k, sorted(value[k])]),
      )
    : value
}
async function opKey(action: string, params: object) {
  const bytes = new TextEncoder().encode(JSON.stringify([action, sorted(params)]))
  const digest = await crypto.subtle.digest('SHA-256', bytes)
  return prefix + Array.from(new Uint8Array(digest), (b) => b.toString(16).padStart(2, '0')).join('')
}
export function pendingJobs() {
  try {
    for (const key of Object.keys(sessionStorage)) {
      if (!key.startsWith(prefix)) continue
      const id = sessionStorage.getItem(key)
      if (id && /^[0-9a-f-]{36}$/.test(id)) pending.set(key, id)
    }
  } catch {
    /* sessionStorage may be disabled */
  }
  return [...pending.values()]
}
function remember(key: string, id?: string) {
  if (id) pending.set(key, id)
  else pending.delete(key)
  try {
    if (id) sessionStorage.setItem(key, id)
    else sessionStorage.removeItem(key)
  } catch {
    /* keep in memory */
  }
  window.dispatchEvent(new Event('kurisu-pending'))
}
export function acknowledge(id: string) {
  for (const [key, v] of pending) if (id === v) remember(key)
}
// An endpoint recording its own admin_jobs receipt can reuse the same recovery path.
export async function recordedPost<T>(path: string, body: object): Promise<T> {
  const active = epoch
  const key = await opKey(path, body)
  pendingJobs()
  const prior = pending.get(key)
  const id = prior || operationId()
  if (inflight.has(key)) return inflight.get(key)!
  const run = async () => {
    if (active !== epoch) throw new Error('会话已切换')
    remember(key, id)
    try {
      const reply = await post<T>(path, { ...body, operation_id: id })
      remember(key)
      return reply
    } catch (e) {
      if (!prior && e instanceof ApiError && [400, 403, 404, 409, 413, 422, 429].includes(e.status))
        remember(key)
      throw e
    }
  }
  inflight.set(
    key,
    run().finally(() => inflight.delete(key)),
  )
  return inflight.get(key)!
}

// A dedicated review dialog can supply the user's explicit confirmation instead of a second prompt.
type JobConfirmation = string | { reviewed: true }
async function runJob(key: string, action: string, params: object, confirmation?: JobConfirmation) {
  const active = epoch
  pendingJobs()
  const prior = pending.get(key)
  const id = prior || operationId()
  const lookup = async () => get(jobsBase + '/' + id)
  let result
  if (prior) {
    try {
      result = await lookup()
    } catch (e) {
      if (!(e instanceof ApiError && e.status === 404)) throw e
      if (!window.confirm('上次操作尚未查到。确认用原编号重新提交？')) throw new Error('未重新提交')
    }
  }
  if (!result) {
    const confirmed =
      typeof confirmation === 'string'
        ? !!confirmation && window.confirm(confirmation)
        : confirmation?.reviewed === true
    if (confirmation && !confirmed) throw new Error('已取消')
    if (active !== epoch) throw new Error('会话已切换')
    remember(key, id)
    try {
      result = await post(jobsBase, { id, action, params, confirmed })
    } catch (e) {
      if (!prior && e instanceof ApiError && [400, 403, 404, 409, 413, 422, 429].includes(e.status)) {
        remember(key)
        throw e
      }
      try {
        result = await lookup()
      } catch {
        throw new Error('操作结果待核对，未重复提交。请查看操作记录。')
      }
    }
  }
  for (let attempt = 0; ; attempt++) {
    if (active !== epoch || result.id !== id) throw new Error('会话或回执编号已变化，请核对操作记录。')
    if (!['queued', 'running'].includes(result.state)) break
    if (attempt >= 300) throw new Error('操作仍在后台执行，请稍后查看操作记录。')
    await new Promise((resolve) => setTimeout(resolve, 800))
    if (active !== epoch) throw new Error('会话已切换')
    result = await lookup()
  }
  if (['done', 'failed', 'expired'].includes(result.state)) remember(key)
  if (result.state !== 'done')
    throw new ApiError(result.result || '操作未完成。', result.data?.status || 409, result)
  return result
}
export async function job<T = any>(
  action: string,
  params: Record<string, unknown>,
  options?: { confirm?: JobConfirmation },
): Promise<T> {
  const active = epoch
  const key = await opKey(action, params)
  if (active !== epoch) throw new Error('会话已切换')
  if (!inflight.has(key)) {
    inflight.set(
      key,
      runJob(key, action, params, options?.confirm).finally(() => inflight.delete(key)),
    )
  }
  return inflight.get(key)!
}
