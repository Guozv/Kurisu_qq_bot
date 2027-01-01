import { cleanup, render, screen, within } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { TiboMonitor } from './Tibo'
import { stamp } from './common'

afterEach(cleanup)

const latest = 1_800_000_000
const archive = latest - 13 * 86400
const poll = {
  enabled: true,
  subscriptions: 1,
  last_attempt_at: latest + 61,
  last_success_at: latest + 35,
  latest_post_at: latest,
  source_latest_at: archive,
  next_fetch_at: latest + 300,
  state: 'source_stale',
  source: 'codexreset.live',
}

it('distinguishes a stale fallback from stored history and the time of polling', () => {
  render(<TiboMonitor poll={poll} />)
  expect(screen.getByText('来源滞后')).toBeTruthy()
  expect(screen.getByText(/无法确认是否有新公告/)).toBeTruthy()
  expect(screen.getByText('本轮来源最新帖').parentElement?.textContent).toContain(stamp(archive))
  expect(screen.getByText('库内最新帖').parentElement?.textContent).toContain(stamp(latest))
  expect(screen.getByText(/最近轮询/).textContent).toContain(stamp(poll.last_attempt_at))
  expect(screen.queryByText('检查完成')).toBeNull()
})

it('shows the selected source and individual outcomes without treating every source as stale', () => {
  const sources = [
    { name: 'live.example', status: 'ok', count: 3, latest },
    { name: 'nitter.cf', status: 'blocked', count: 0 },
    { name: 'codexreset.live', status: 'stale', count: 7, latest: archive },
  ]
  render(
    <TiboMonitor
      poll={{ ...poll, state: 'ready', source: 'live.example', source_latest_at: latest, sources }}
    />,
  )
  expect(screen.getByText('部分来源可用')).toBeTruthy()
  const feeds = within(screen.getByRole('group', { name: '来源诊断' }))
  expect(feeds.getByText('本轮采用').parentElement?.textContent).toContain('live.example')
  expect(feeds.getByText('访问受限').parentElement?.textContent).toContain('nitter.cf')
  expect(feeds.getByText('内容滞后').parentElement?.textContent).toContain('codexreset.live')
  expect(screen.queryByText(/无法确认是否有新公告/)).toBeNull()
})

it('does not present old source data as current on failure or promise a fetch when inactive', () => {
  const { rerender } = render(<TiboMonitor poll={{ ...poll, state: 'source_error', subscriptions: 0 }} />)
  expect(screen.getByText('暂无有效订阅群')).toBeTruthy()
  expect(screen.queryByText(stamp(archive))).toBeNull()
  expect(screen.queryByText(/下次抓取/)).toBeNull()
  rerender(<TiboMonitor poll={{ ...poll, enabled: false }} />)
  expect(screen.getByText('监控已关闭')).toBeTruthy()
  expect(screen.queryByText(/下次抓取/)).toBeNull()
})

it('accepts older responses without assuming the monitor is disabled or printing raw source strings', () => {
  render(<TiboMonitor poll={{ state: 'ready', source: 'private-value', last_success_at: latest }} />)
  expect(screen.getByText('监控状态未记录')).toBeTruthy()
  expect(screen.queryByText(/private-value/)).toBeNull()
  expect(screen.getByText(/上次成功读取/).textContent).toContain(stamp(latest))
})
