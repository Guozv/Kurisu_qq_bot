import { webcrypto } from 'node:crypto'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, within, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { Access, type Module } from '../../api'
import { Toasts } from '../../ui'
import System from '..'
import { EffectiveModels } from './EffectiveModels'

afterEach(cleanup)
const display = {
  revision: 'routes-2',
  phase: 5,
  scopes: [
    { id: 'global', name: '全局', kind: 'global' },
    { id: 'group:101', name: '样例', kind: 'group' },
  ],
  providers: [
    {
      id: 'test',
      name: '离线模型',
      status: 'unavailable',
      detail: '请检查当前授权',
      selected: 'unused',
      at: null,
      models: [],
    },
  ],
  tasks: [
    {
      id: 'demo.task',
      module: '群聊',
      name: '群回复',
      provider: 'test',
      model: 'effective-id',
      status: 'unavailable',
      origin: '本群覆盖',
    },
  ],
  limits: [],
}
const limits = {
  revision: 'limits-7',
  agent: { warn: 40, limit: 0, per_run: 7, used: null },
  relay: { gpt_daily_limit: 20, gpt_hourly_limit: 4, daily_used: 3, hourly_used: 1 },
  qwen: {
    context: 8192,
    concurrency: 1,
    contexts: [8192, 16384, 32768],
    max_context: 16384,
    max_concurrency: 3,
  },
  qoder: { daily: 10, hourly: 2, daily_used: 5, hourly_used: 0, active: 0 },
}
const counts = {
  calls: 91,
  failures: 7,
  fallbacks: 6,
  retries: 8,
  switches: 3,
  errors: { qoder_busy: 5, connect_timeout: 2 },
  input: 0,
  output: null,
  p50_ms: 490,
  p95_ms: 900,
  first_p50_ms: null,
  first_ms: null,
}
const row = { ...counts, provider: 'test', model: 'actual-id' }
const report = {
  total: counts,
  models: ['actual-id'],
  breakdown: [row],
  tasks: { 'demo.task': { ...counts, providers: [row] } },
}
const usagePath = '/api/workspace/models/usage'
const limitsPath = '/api/workspace/models/limits'
const button = (name: string) => screen.getByRole('button', { name })
function setup({
  writable = ['system', 'relay'],
  business = false,
  usageFails = false,
}: {
  writable?: Module[]
  business?: boolean
  usageFails?: boolean
} = {}) {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const jobs: unknown[] = []
  const requests: string[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (path: string, init: RequestInit) => {
      const url = new URL(path.slice('/console'.length), location.origin)
      requests.push(url.pathname + url.search)
      if (url.pathname === '/api/workspace/models')
        return Response.json({
          ...display,
          scope: url.searchParams.get('scope'),
          days: Number(url.searchParams.get('days')),
        })
      if (url.pathname === limitsPath) return Response.json(limits)
      if (url.pathname === usagePath)
        return usageFails
          ? Response.json({ detail: '统计服务暂不可用' }, { status: 503 })
          : Response.json(report)
      if (url.pathname === '/api/management/jobs') {
        const body = JSON.parse(String(init.body))
        jobs.push(body)
        return Response.json({ id: body.id, state: 'done' })
      }
      return Response.json({}, { status: 404 })
    }),
  )
  vi.stubGlobal('crypto', webcrypto)
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) {
      this.setAttribute('open', '')
    },
    close(this: HTMLDialogElement) {
      this.removeAttribute('open')
    },
  })
  const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
  render(
    <MemoryRouter initialEntries={['/system/models/usage']}>
      <QueryClientProvider client={cache}>
        <Access.Provider value={{ writable, version: 'test', default_console: false }}>
          <Toasts>
            {business ? <EffectiveModels scope="group:101" tasks={['demo.task']} /> : <System />}
          </Toasts>
        </Access.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return { user: userEvent.setup(), jobs, confirm, requests, cache }
}
it('requests server aggregates for all filters and links a task to its selected scope', async () => {
  const { user, jobs, requests } = setup()
  const table = within(await screen.findByRole('table', { name: '模型调用明细' }))
  expect(table.getByText('0 / —')).toBeTruthy()
  expect(table.getByText('— / —')).toBeTruthy()
  expect(table.getByText('490 / 900')).toBeTruthy()
  expect(table.getByText('8 / 3')).toBeTruthy()
  await user.click(screen.getByText('错误类型 · 7 次'))
  expect(screen.getByText('Qoder 并发已满').parentElement?.textContent).toContain('5 次')
  expect(screen.getByText('连接超时').parentElement?.textContent).toContain('2 次')
  expect(screen.getByText('请检查当前授权')).toBeTruthy()
  await user.click(button('今天'))
  await user.selectOptions(await screen.findByLabelText('用量范围'), 'group:101')
  await user.selectOptions(await screen.findByLabelText('用量任务'), 'demo.task')
  await user.selectOptions(screen.getByLabelText('用量提供方'), 'test')
  await user.selectOptions(await screen.findByLabelText('用量型号'), 'actual-id')
  const report = within(await screen.findByRole('table'))
  expect(report.getByRole('link').getAttribute('href')).toBe(
    '/system/models?scope=group%3A101&task=demo.task',
  )
  expect(requests).toContain(
    usagePath + '?days=1&scope=group%3A101&task=demo.task&model=actual-id&provider=test',
  )
  await user.click(button('按提供方与型号'))
  expect(report.getByText('离线模型 · actual-id')).toBeTruthy()
  expect(report.queryByRole('link')).toBeNull()
  expect(requests.filter((p) => p === limitsPath)).toHaveLength(1)
  expect(jobs).toHaveLength(0)
})
it('retains limits and health when call statistics fail, without exposing writes to a viewer', async () => {
  const { jobs } = setup({ usageFails: true, writable: [] })
  await screen.findByText('统计服务暂不可用')
  expect(screen.getByText('— / 不限')).toBeTruthy()
  expect(screen.getByText('请检查当前授权')).toBeTruthy()
  expect(screen.queryByRole('button', { name: /调整|保存|设置 Qoder/ })).toBeNull()
  expect(jobs).toHaveLength(0)
})
it('links a business page to the resolved model rather than the catalog selection and rejects wrong scope data', async () => {
  const { cache, requests } = setup({ business: true })
  const link = await screen.findByRole('link')
  expect(link.textContent).toContain('effective-id')
  expect(link.textContent).not.toContain('unused')
  expect(link.getAttribute('href')).toBe('/system/models?scope=group%3A101&task=demo.task')
  expect(requests).toEqual(['/api/workspace/models?scope=group%3A101&days=7'])
  act(() => {
    cache.setQueryData([requests[0]], { ...display, scope: 'global' })
  })
  await waitFor(() => expect(screen.queryByRole('link')).toBeNull())
})
it('requires confirmation and preserves unrelated agent limits', async () => {
  const { user, jobs, confirm } = setup({ writable: ['system'] })
  await user.click(await screen.findByRole('button', { name: '调整后台 GPT' }))
  expect(screen.queryByRole('button', { name: '调整搬运 GPT' })).toBeNull()
  const input = screen.getByRole('spinbutton', { name: '每日硬上限' })
  await user.clear(input)
  await user.type(input, '170')
  confirm.mockReturnValueOnce(false)
  await user.click(button('保存限额'))
  expect(jobs).toHaveLength(0)
  expect(confirm.mock.calls[0][0]).toContain('0 → 170')
  await user.click(button('保存限额'))
  await waitFor(() =>
    expect(jobs).toMatchObject([
      {
        action: 'ui.model.limits',
        confirmed: true,
        params: { kind: 'agent', revision: limits.revision, limit: 170, warn: 40, per_run: 7 },
      },
    ]),
  )
})
it('honors Qwen service bounds and rejects stale concurrency changes', async () => {
  const { user, jobs, cache } = setup()
  await user.click(await screen.findByRole('button', { name: '调整本地 Qwen' }))
  const dialog = within(screen.getByRole('dialog'))
  expect(dialog.getAllByRole('option')).toHaveLength(2)
  await user.selectOptions(dialog.getByRole('combobox'), '16384')
  const input = dialog.getByRole('spinbutton')
  await user.clear(input)
  await user.type(input, '4')
  await user.click(button('保存限额'))
  expect(jobs).toHaveLength(0)
  await user.clear(input)
  await user.type(input, '3')
  act(() => {
    cache.setQueryData([limitsPath], { ...limits, revision: 'limits-8' })
  })
  await screen.findByText(/限额已变化/)
  await user.click(button('保存限额'))
  expect(jobs).toHaveLength(0)
  await user.click(button('关闭'))
  await user.click(button('调整本地 Qwen'))
  const fresh = within(screen.getByRole('dialog'))
  await user.selectOptions(fresh.getByRole('combobox'), '16384')
  await user.clear(fresh.getByRole('spinbutton'))
  await user.type(fresh.getByRole('spinbutton'), '2')
  await user.click(button('保存限额'))
  await waitFor(() =>
    expect(jobs).toMatchObject([
      {
        action: 'ui.model.limits',
        confirmed: true,
        params: { kind: 'qwen', revision: 'limits-8', context: 16384, concurrency: 2 },
      },
    ]),
  )
})
it('changes the two relay caps without submitting the scoring configuration', async () => {
  const { user, jobs } = setup()
  await user.click(await screen.findByRole('button', { name: '调整搬运 GPT' }))
  const input = screen.getByRole('spinbutton', { name: '每小时上限' })
  await user.clear(input)
  await user.type(input, '0')
  await user.click(button('保存限额'))
  await waitFor(() =>
    expect(jobs).toMatchObject([
      {
        action: 'ui.model.limits',
        confirmed: true,
        params: { kind: 'relay', revision: limits.revision, gpt_daily_limit: 20, gpt_hourly_limit: 0 },
      },
    ]),
  )
})
