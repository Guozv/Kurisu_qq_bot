import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { Access } from '../../api'
import System from '..'
import type { Snapshot, Task } from './snapshot'

afterEach(cleanup)
const first: Task = {
  id: 'reply',
  name: '群聊回复',
  module: '群聊',
  description: '生成群回复',
  scope: 'group',
  role: 'qqbot',
  capabilities: ['text', 'vision'],
  providers: ['default', 'candidate'],
  provider: 'default',
  model: 'local-v1',
  effort: 'low',
  fallback: '保持默认',
  origin: '全局默认',
  override: false,
  overrides: 2,
  status: 'ready',
  reason: '',
  usage: null,
}
const second: Task = {
  ...first,
  id: 'summarize',
  name: '邮件摘要',
  module: '邮箱',
  description: '整理长信',
  scope: 'private',
  role: 'gmail',
  provider: 'candidate',
  model: 'cx-demo',
  effort: 'smart',
  overrides: 0,
  status: 'limited',
  reason: '已达上限',
}
const snapshot: Snapshot = {
  phase: 1,
  revision: 'first',
  scope: 'global',
  scopes: [
    { id: 'global', name: '全部任务', kind: 'global' },
    { id: 'group:101', name: '样例群', kind: 'group' },
  ],
  providers: [
    {
      id: 'default',
      name: '默认服务',
      status: 'ready',
      detail: '',
      selected: 'local-v1',
      at: null,
      models: [],
    },
    {
      id: 'candidate',
      name: 'Qoder CN',
      status: 'unknown',
      detail: '尚未检测',
      selected: '',
      at: null,
      models: [
        {
          id: 'cx-demo',
          name: '样例型号',
          vision: null,
          context_length: 10000,
          credit_multiplier: 0,
          verified: ['text'],
        },
      ],
    },
  ],
  tasks: [first, second],
  days: 7,
  limits: [
    {
      id: 'quota',
      name: '每日调用',
      value: 0,
      unit: '次',
      detail: '当日有效',
      href: '/system/analytics/usage',
    },
  ],
}
function setup(path = '', mobile = false, data = snapshot) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const requests = vi.fn(async (path: string, init: RequestInit) => {
    const scope = new URL(path, location.origin).searchParams.get('scope')
    if (scope === 'group:404') return Response.json({}, { status: 403 })
    if ((init.method || 'GET') !== 'GET') return Response.json({}, { status: 405 })
    return Response.json(
      scope === 'group:101'
        ? { ...snapshot, scope, tasks: [{ ...first, override: true, overrides: 0, origin: '本群覆盖' }] }
        : { ...data, days: Number(new URL(path, location.origin).searchParams.get('days')) },
    )
  })
  vi.stubGlobal('fetch', requests)
  vi.stubGlobal('matchMedia', () => ({
    matches: mobile,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
  render(
    <MemoryRouter initialEntries={['/system/models' + path]}>
      <QueryClientProvider client={client}>
        <Access.Provider value={{ writable: ['system'], version: 'test', default_console: false }}>
          <System />
        </Access.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return { user: userEvent.setup(), requests }
}

it('loads just the requested model snapshot, filters actual routes locally and selects details', async () => {
  const { user, requests } = setup('?scope=global&task=summarize')
  const detail = within(await screen.findByRole('complementary', { name: '任务详情' }))
  expect(detail.getByText('已达上限')).toBeTruthy()
  expect(detail.getByText('智能分级')).toBeTruthy()
  await user.click(screen.getByRole('button', { name: '群聊回复' }))
  expect(detail.getByText('默认服务、Qoder CN')).toBeTruthy()
  expect(detail.getByText('2 处')).toBeTruthy()
  await user.selectOptions(screen.getByLabelText('筛选提供方'), 'candidate')
  expect(screen.queryByRole('button', { name: '群聊回复' })).toBeNull()
  await user.selectOptions(screen.getByLabelText('筛选模块'), '群聊')
  expect(screen.getByText('没有匹配的任务')).toBeTruthy()
  expect(screen.queryByRole('complementary')).toBeNull()
  await user.click(screen.getByText('清空筛选'))
  await user.type(screen.getByRole('searchbox'), 'LOCAL-V1')
  expect(screen.queryByRole('button', { name: '邮件摘要' })).toBeNull()
  await user.clear(screen.getByRole('searchbox'))
  await user.click(screen.getByText('仅看覆盖'))
  expect(screen.queryByRole('button', { name: '邮件摘要' })).toBeNull()
  await user.click(screen.getByText('清空筛选'))
  await user.click(screen.getByText('仅看异常'))
  expect(screen.queryByText('2 处')).toBeNull()
  expect(screen.getByText('已达上限')).toBeTruthy()
  expect(requests.mock.calls.map(([path, init]) => [path, init.method || 'GET'])).toEqual([
    ['/console/api/workspace/models?scope=global&days=7', 'GET'],
  ])
})
it('switches to an authorized scope and includes individual overrides', async () => {
  const { user, requests } = setup()
  await user.selectOptions(await screen.findByLabelText('查看范围'), 'group:101')
  await screen.findAllByText('本群覆盖')
  await user.click(screen.getByText('仅看覆盖'))
  expect(screen.getByRole('button', { name: '群聊回复' })).toBeTruthy()
  expect(screen.queryByText('邮件摘要')).toBeNull()
  expect(requests.mock.calls[1][0]).toBe('/console/api/workspace/models?scope=group%3A101&days=7')
})
it('allows returning to global without silently substituting it for a forbidden scope', async () => {
  const { user } = setup('?scope=group:404')
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(screen.queryByRole('table')).toBeNull()
  await user.click(screen.getByRole('link', { name: '返回全局任务路由' }))
  expect(await screen.findByRole('table')).toBeTruthy()
})
it('opens a drawer only after the user selects a task on mobile', async () => {
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) {
      this.setAttribute('open', '')
    },
    close(this: HTMLDialogElement) {
      this.removeAttribute('open')
    },
  })
  const { user } = setup('', true)
  const trigger = await screen.findByRole('button', { name: '邮件摘要' })
  expect(screen.queryByRole('dialog')).toBeNull()
  await user.click(trigger)
  expect(screen.getByRole('dialog', { name: '邮件摘要' }).classList.contains('drawer')).toBe(true)
  await user.click(screen.getByRole('button', { name: '关闭' }))
  expect(screen.queryByRole('dialog')).toBeNull()
})
it('displays only known capabilities and real limits and links the existing settings', async () => {
  const { user, requests } = setup('/providers')
  const catalog = within(await screen.findByRole('region', { name: 'Qoder CN' }))
  expect(catalog.getByText('已验证 · 文本')).toBeTruthy()
  expect(catalog.getByText('积分倍率 0×')).toBeTruthy()
  expect(catalog.queryByText(/视觉/)).toBeNull()
  await user.type(screen.getByRole('searchbox'), 'CX-demo')
  expect(screen.queryByRole('region', { name: '默认服务' })).toBeNull()
  expect(screen.getByText('样例型号')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /检测|刷新模型|保存/ })).toBeNull()
  await user.click(screen.getByRole('link', { name: '用量与限额' }))
  expect(screen.getByText(/暂无按任务统计/)).toBeTruthy()
  expect(screen.getByText('0 次')).toBeTruthy()
  expect(screen.getByRole('link', { name: '查看模型用量' }).getAttribute('href')).toBe(
    '/system/analytics/usage',
  )
  expect(screen.queryByRole('group', { name: '统计时间' })).toBeNull()
  for (const [name, path] of [
    ['对话模型', 'chat'],
    ['Qwen 分流', 'hybrid'],
    ['推理分级', 'reasoning'],
    ['分类评测与纠错', 'reasoning/review'],
  ]) {
    expect(screen.getByRole('link', { name }).getAttribute('href')).toBe('/system/models/' + path)
  }
  expect(requests).toHaveBeenCalledTimes(1)
})

it('does not show a different task for stale direct links', async () => {
  const { user } = setup('?task=deleted')
  expect(await screen.findByText('当前范围没有此任务')).toBeTruthy()
  expect(screen.queryByRole('complementary')).toBeNull()
  await user.click(screen.getByRole('button', { name: '查看全部任务' }))
  expect(screen.getByRole('complementary')).toBeTruthy()
})

it('keeps missing token counts distinct from zero in a recorded usage window', async () => {
  const usage = { calls: 12, failures: 0, fallbacks: 1, input: null, output: 35, p95_ms: 64 }
  const { user, requests } = setup('/usage', false, { ...snapshot, tasks: [{ ...first, usage }] })
  const table = within(await screen.findByRole('table', { name: '任务用量' }))
  expect(table.getByText('—')).toBeTruthy()
  expect(table.getByText('0')).toBeTruthy()
  expect(table.getByText('64 ms')).toBeTruthy()
  await user.click(screen.getByRole('button', { name: '今天' }))
  expect(await screen.findByRole('button', { name: '今天', pressed: true })).toBeTruthy()
  expect(requests.mock.calls[1][0]).toBe('/console/api/workspace/models?scope=global&days=1')
})
