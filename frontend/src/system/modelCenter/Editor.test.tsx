import { webcrypto } from 'node:crypto'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render, screen, within, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, expect, it, vi } from 'vitest'
import { Access, type Module } from '../../api'
import { Toasts } from '../../ui'
import System from '..'
import type { Snapshot, Task } from './snapshot'

afterEach(cleanup)
const task: Task = {
  id: 'sample',
  name: '对话任务',
  module: '群聊',
  description: '生成回复',
  scope: 'group',
  role: 'qqbot',
  capabilities: ['text'],
  providers: ['gpt', 'deepseek', 'qoder_cn'],
  provider: 'gpt',
  model: 'alpha',
  effort: 'smart',
  fallback: '当前策略',
  origin: '全局默认',
  override: true,
  overrides: 2,
  status: 'ready',
  reason: '',
  usage: null,
  editable: true,
  writable_module: 'groups',
  explicit: true,
  policy: {
    provider: 'gpt',
    model: '',
    effort: '',
    fallback: 'original',
    backup_model: '',
    backup_provider: '',
    seconds: null,
    input_limit: null,
    output_limit: null,
  },
  fallback_modes: ['original', 'backup', 'stop'],
  options: [
    { provider: 'gpt', enabled: true, reason: '', models: [] },
    { provider: 'deepseek', enabled: false, reason: '当前任务不支持', models: [] },
    {
      provider: 'qoder_cn',
      enabled: true,
      reason: '',
      models: [
        { id: 'unverified', name: '未经测试', usable: false, reason: '需要检测' },
        { id: 'verified', name: '已检测', usable: true, reason: '' },
      ],
    },
  ],
}
const data: Snapshot = {
  phase: 2,
  revision: 'v2',
  scope: 'global',
  scopes: [
    { id: 'global', name: '全局默认', kind: 'global' },
    { id: 'group:11', name: '甲群', kind: 'group' },
    { id: 'group:22', name: '乙群', kind: 'group' },
    { id: 'source:33', name: '来源', kind: 'source' },
  ],
  providers: ['gpt', 'deepseek', 'qoder_cn', 'qwen', 'bge'].map((id) => ({
    id,
    name: id,
    status: 'ready',
    detail: '',
    selected: '',
    at: null,
    models: [
      {
        id: 'alpha',
        name: 'Alpha',
        context_length: null,
        credit_multiplier: null,
        vision: null,
        verified: [],
      },
    ],
  })),
  tasks: [task],
  days: 7,
  limits: [
    { id: 'qoder_daily', name: '每日上限', value: 0, unit: '次', detail: '', href: '' },
    { id: 'qoder_hourly', name: '每小时上限', value: 0, unit: '次', detail: '', href: '' },
  ],
  history: [
    { revision: 2, at: 1800000000, summary: '更新任务', revertible: true },
    { revision: 1, at: 1700000000, summary: '旧任务', revertible: false },
  ],
}
const path = '/api/workspace/models?scope=global&days=7'
const button = (name: string) => screen.getByRole('button', { name })
function setup(route = '', writable: Module[] = ['system', 'groups'], snapshot = data) {
  const cache = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
  const previews: unknown[] = []
  const jobs: { action: string; params: unknown; confirmed: boolean }[] = []
  const fetch = vi.fn(async (url: string, init: RequestInit) => {
    if (url === '/console' + path) return Response.json(snapshot)
    const body = JSON.parse(String(init.body))
    if (url === '/console/api/workspace/models/preview') {
      previews.push(body)
      return Response.json({
        summary: '调整模型',
        affected: 2,
        changes: [{ name: '甲群', before: '原型号', after: '新型号' }],
        warnings: ['请检查账户上限'],
      })
    }
    if (url === '/console/api/management/jobs') {
      jobs.push(body)
      return Response.json({
        id: body.id,
        state: 'done',
        message: '操作已完成',
        data: { ...body.params, verified: true },
      })
    }
    return Response.json({}, { status: 404 })
  })
  vi.stubGlobal('fetch', fetch)
  vi.stubGlobal('crypto', webcrypto)
  vi.stubGlobal('matchMedia', () => ({
    matches: false,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  }))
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
    <MemoryRouter initialEntries={['/system/models' + route]}>
      <QueryClientProvider client={cache}>
        <Access.Provider value={{ writable, version: 'test', default_console: false }}>
          <Toasts>
            <System />
          </Toasts>
        </Access.Provider>
      </QueryClientProvider>
    </MemoryRouter>,
  )
  return { user: userEvent.setup(), previews, jobs, confirm, fetch, cache }
}
it('requires system and the affected module, including at global scope', async () => {
  const { jobs } = setup('', ['system'])
  await screen.findByRole('table')
  expect(screen.queryByRole('button', { name: '配置路由' })).toBeNull()
  expect(jobs).toHaveLength(0)
})
it('requires an explicit preview and submits only its exact targets, policy and revision', async () => {
  const { user, previews, jobs, confirm, fetch } = setup()
  await user.click(await screen.findByRole('button', { name: '配置路由' }))
  await user.click(button('指定群聊'))
  expect(screen.queryByRole('checkbox', { name: /来源/ })).toBeNull()
  await user.click(button('选择匹配项'))
  expect((screen.getByRole('option', { name: /当前任务不支持/ }) as HTMLOptionElement).disabled).toBe(true)
  await user.selectOptions(screen.getByRole('combobox', { name: '提供方' }), 'qoder_cn')
  expect((screen.getByRole('option', { name: /需要检测/ }) as HTMLOptionElement).disabled).toBe(true)
  expect((button('预览变更') as HTMLButtonElement).disabled).toBe(true)
  await user.selectOptions(screen.getByRole('combobox', { name: '型号' }), 'verified')
  expect(screen.queryByRole('option', { name: '等待重试' })).toBeNull()
  await user.selectOptions(screen.getByRole('combobox', { name: '失败时' }), 'backup')
  await user.selectOptions(screen.getByRole('combobox', { name: '备用提供方' }), 'gpt')
  const seconds = screen.getByRole('spinbutton', { name: '超时（秒）' })
  await user.type(seconds, '181')
  await user.click(button('预览变更'))
  expect(previews).toHaveLength(0)
  await user.clear(seconds)
  await user.type(seconds, '180')
  await user.click(button('预览变更'))
  expect(await screen.findByText('请检查账户上限')).toBeTruthy()
  expect(screen.getByText('影响 2 项')).toBeTruthy()
  expect(screen.getByText('原型号')).toBeTruthy()
  expect(screen.getByText('新型号')).toBeTruthy()
  expect(previews).toEqual([
    {
      revision: 'v2',
      scopes: ['group:11', 'group:22'],
      task: 'sample',
      policy: {
        ...task.policy,
        provider: 'qoder_cn',
        model: 'verified',
        fallback: 'backup',
        backup_provider: 'gpt',
        seconds: 180,
      },
    },
  ])
  expect(jobs).toHaveLength(0)
  await user.click(button('确认应用'))
  await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
  expect(jobs).toMatchObject([{ action: 'ui.model.apply', params: previews[0], confirmed: true }])
  expect(confirm).not.toHaveBeenCalled()
  expect(fetch.mock.calls.filter(([url]) => url.endsWith(path))).toHaveLength(2)
})
it('requires another preview after leaving the review and stops on a changed revision', async () => {
  const { user, previews, jobs, cache } = setup()
  await user.click(await screen.findByRole('button', { name: '配置路由' }))
  await user.click(screen.getByRole('checkbox', { name: /恢复继承/ }))
  await user.click(button('预览变更'))
  await user.click(await screen.findByRole('button', { name: '返回' }))
  expect(previews[0]).toEqual({ task: 'sample', revision: 'v2', policy: null, scopes: ['global'] })
  expect(screen.queryByRole('button', { name: '确认应用' })).toBeNull()
  await user.click(screen.getByRole('checkbox', { name: /恢复继承/ }))
  await user.selectOptions(screen.getByRole('combobox', { name: '推理强度' }), 'high')
  await user.click(button('预览变更'))
  await screen.findByRole('button', { name: '确认应用' })
  expect(previews[1]).toMatchObject({ policy: { effort: 'high' } })
  act(() => {
    cache.setQueryData([path], { ...data, revision: 'v3' })
  })
  await screen.findByText(/配置已变化/)
  await user.click(button('确认应用'))
  expect(jobs).toHaveLength(0)
})
it('previews a specific revertible revision and can cancel it', async () => {
  const { user, previews, jobs } = setup()
  await user.click(await screen.findByRole('button', { name: '变更记录' }))
  await user.click(button('预览回退'))
  await screen.findByText('影响 2 项')
  expect(previews).toEqual([{ revision: 'v2', restore: 2 }])
  await user.click(button('关闭'))
  expect(jobs).toHaveLength(0)
})
it('blocks Qoder tests until both caps are set, validates the limits and asks before changing them', async () => {
  const { user, jobs, confirm } = setup('/providers')
  const qoder = within(await screen.findByRole('region', { name: 'qoder_cn' }))
  expect(qoder.queryByRole('button', { name: '检测能力' })).toBeNull()
  await user.click(qoder.getByText('检测前请先设置限额'))
  await user.click(button('设置 Qoder CN 限额'))
  const daily = screen.getByRole('spinbutton', { name: '每日上限（次）' })
  const hourly = screen.getByRole('spinbutton', { name: '每小时上限（次）' })
  await user.clear(hourly)
  await user.type(hourly, '20')
  expect(screen.getByText(/不能超过/)).toBeTruthy()
  expect((button('保存限额') as HTMLButtonElement).disabled).toBe(true)
  await user.clear(daily)
  await user.type(daily, '90')
  confirm.mockReturnValueOnce(false)
  await user.click(button('保存限额'))
  expect(jobs).toHaveLength(0)
  await user.click(button('保存限额'))
  await waitFor(() =>
    expect(jobs).toMatchObject([
      { action: 'ui.model.qoder_limits', params: { revision: 'v2', daily: 90, hourly: 20 }, confirmed: true },
    ]),
  )
})
it('sends only a confirmed probe for a validated manual ID and never tests on navigation', async () => {
  const { user, jobs, confirm, fetch } = setup('/providers')
  const card = within(await screen.findByRole('region', { name: 'qwen' }))
  expect(jobs).toHaveLength(0)
  expect(within(screen.getByRole('region', { name: 'bge' })).queryByRole('button')).toBeNull()
  await user.click(card.getByRole('button', { name: '检测能力' }))
  await user.click(screen.getByRole('checkbox', { name: '手动输入型号 ID' }))
  const input = screen.getByRole('textbox', { name: '型号 ID' })
  await user.type(input, '../bad')
  expect((button('开始检测') as HTMLButtonElement).disabled).toBe(true)
  await user.clear(input)
  await user.type(input, 'custom/model-id')
  await user.selectOptions(screen.getByRole('combobox', { name: '检测能力' }), 'vision')
  confirm.mockReturnValueOnce(false)
  await user.click(button('开始检测'))
  expect(jobs).toHaveLength(0)
  expect(confirm.mock.calls[0][0]).toContain('产生费用')
  expect(fetch).toHaveBeenCalledTimes(1)
  await user.click(button('开始检测'))
  await screen.findByText(/能力已验证/)
  expect(jobs).toMatchObject([
    {
      action: 'ui.model.probe',
      params: { provider: 'qwen', model: 'custom/model-id', capability: 'vision' },
      confirmed: true,
    },
  ])
})
it('refreshes the requested directory only and does not allow manual Qoder IDs', async () => {
  const { user, jobs } = setup('/providers', ['system'], {
    ...data,
    limits: data.limits.map((l) => ({ ...l, value: 1 })),
  })
  const card = within(await screen.findByRole('region', { name: 'qoder_cn' }))
  await user.click(card.getByRole('button', { name: '刷新目录' }))
  await screen.findByText('目录已更新')
  expect(jobs).toMatchObject([{ action: 'ui.model.refresh', params: { provider: 'qoder_cn' } }])
  await user.click(card.getByRole('button', { name: '检测能力' }))
  expect(screen.queryByRole('checkbox', { name: '手动输入型号 ID' })).toBeNull()
  expect(screen.getByRole('option', { name: /Alpha/ })).toBeTruthy()
})

it('does not auto-select a partial batch when the visible set exceeds the target limit', async () => {
  const groups = Array.from({ length: 101 }, (_, i) => ({
    id: 'group:' + i,
    name: '样例 ' + i,
    kind: 'group' as const,
  }))
  const { user, previews } = setup('', ['system', 'groups'], { ...data, scopes: [data.scopes[0], ...groups] })
  await user.click(await screen.findByRole('button', { name: '配置路由' }))
  await user.click(button('指定群聊'))
  expect((button('选择匹配项') as HTMLButtonElement).disabled).toBe(true)
  expect((button('预览变更') as HTMLButtonElement).disabled).toBe(true)
  await user.type(screen.getByLabelText('筛选目标范围'), '样例 100')
  await user.click(button('选择匹配项'))
  await user.click(button('预览变更'))
  await screen.findByText('影响 2 项')
  expect(previews).toMatchObject([{ scopes: ['group:100'] }])
})
it('hides all write controls when the system is read-only', async () => {
  const { user, jobs } = setup('', [])
  await screen.findByRole('table')
  expect(screen.queryByRole('button', { name: '配置路由' })).toBeNull()
  await user.click(screen.getByRole('link', { name: '提供方与型号' }))
  expect(screen.queryByRole('button', { name: /刷新目录|检测能力/ })).toBeNull()
  await user.click(screen.getByRole('link', { name: '用量与限额' }))
  expect(screen.queryByRole('button', { name: /设置 Qoder CN 限额/ })).toBeNull()
  expect(jobs).toHaveLength(0)
})
