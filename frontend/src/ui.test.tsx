import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { Access, apiUrl, useWritable } from './api'
import { Modal, Switch, Tabs, Toasts, useNotify } from './ui'
import { entries, navigation, resolveLegacy, titleFor } from './navigation'

afterEach(cleanup)
describe('legacy links', () => {
  it.each([
    ['#home', '/'],
    ['#functions', '/groups'],
    ['#global/agent', '/agent'],
    ['#group/101/settings', '/groups/101/chat'],
    ['#group/101/member/202', '/groups/101/members/202'],
    ['#group/101/reasoning', '/groups/101/advanced/reasoning'],
    ['#group/101/stickers', '/stickers?group=101'],
    ['#group/101/memories/202', '/groups/101/memories/202'],
    ['#stickers', '/stickers'],
    ['#groups/relay/review', '/relay/review'],
    ['#global/agent/jobs/test_17', '/agent/tasks/job/test_17'],
    ['#global/agent/patrol/probe', '/agent/patrol/job/probe'],
    ['#global/agent/events/g12', '/agent/goals/g12/events'],
    ['#global/agent/sites', '/accounts/sites'],
    ['#global/runtime', '/system/analytics'],
    ['#global/projects/attention', '/agent/pending'],
    ['#global/documents/4', '/agent/library/documents?project=4'],
    ['#global/agent/monitor', '/agent/tasks?category=monitor'],
    ['#overview', '/accounts/qq'],
    ['#global/__proto__', '/'],
    ['#group/invalid/quiz', '/'],
    ['#/system/features', '/system/features'],
  ])('preserves %s', (hash, dest) => expect(resolveLegacy(hash)).toBe(dest))
  it('provides stable destinations for all pinned items', () => {
    expect(navigation).toHaveLength(7)
    expect(new Set(entries.map((x) => x.path)).size).toBe(entries.length)
    for (const entry of entries) expect(titleFor(entry.path).id).not.toBe('home')
  })
  it('keeps all resources in the same namespace', () => {
    expect(apiUrl('/api/status?fresh=true')).toBe('/console/api/status?fresh=true')
    for (const url of [
      'https://other.example',
      '/admin',
      '/api/../../path',
      '/api/%2e%2e/secret',
      '/api/file#x',
    ])
      expect(() => apiUrl(url)).toThrow()
  })
})

function Control() {
  const enabled = useWritable('groups')
  return <Switch label="自动接话" checked disabled={!enabled} onChange={() => {}} />
}
it('does not turn unknown capabilities into write access', () => {
  const view = render(<Control />)
  expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(true)
  view.rerender(
    <Access.Provider value={{ version: '2.0', writable: ['groups'], default_console: false }}>
      <Control />
    </Access.Provider>,
  )
  expect((screen.getByRole('switch') as HTMLButtonElement).disabled).toBe(false)
})
it('provides explicit state and accepts keyboard input', async () => {
  const user = userEvent.setup()
  const update = vi.fn()
  render(<Switch label="允许配图" checked={false} onChange={update} />)
  const toggle = screen.getByRole('switch', { name: '允许配图' })
  expect(toggle.getAttribute('aria-checked')).toBe('false')
  await user.tab()
  await user.keyboard(' ')
  expect(update).toHaveBeenCalledWith(true)
})
it('highlights exactly one subpage', () => {
  render(
    <MemoryRouter>
      <Tabs
        items={[
          { key: 'a', label: '素材库', to: '/relay' },
          { key: 'b', label: '队列', to: '/relay/queue' },
        ]}
        label="搬屎"
        active="b"
      />
    </MemoryRouter>,
  )
  expect(screen.getByRole('link', { current: 'page' }).textContent).toBe('队列')
})
it('surfaces errors inside the open dialog', async () => {
  const user = userEvent.setup()
  // jsdom has the type but not native modal behavior. Chromium covers focus and Escape.
  Object.assign(HTMLDialogElement.prototype, {
    showModal(this: HTMLDialogElement) {
      this.setAttribute('open', '')
    },
    close(this: HTMLDialogElement) {
      this.removeAttribute('open')
    },
  })
  function Body() {
    const notify = useNotify()
    return (
      <Modal onClose={() => {}} title="编辑表情">
        <button onClick={() => notify('已有新版本', 'error')}>保存</button>
      </Modal>
    )
  }
  render(
    <Toasts>
      <Body />
    </Toasts>,
  )
  await user.click(screen.getByText('保存'))
  expect(screen.getByRole('dialog').contains(screen.getByRole('alert'))).toBe(true)
})
it('routes correction review without dropping its subpage', () => {
  expect(resolveLegacy('#global/reasoning/review')).toBe('/system/models/reasoning/review')
})
