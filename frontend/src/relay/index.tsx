import { EffectiveModels } from '../system/modelCenter/EffectiveModels'
import { useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Link, useLocation } from 'react-router-dom'
import { RefreshCw } from 'lucide-react'
import { operationId, post, useQueryPath, useWritable } from '../api'
import { ErrorState, Loading, PageHeader, Tabs, useNotify } from '../ui'
import { root, RelayContext, type WriteResult } from './shared'
import type { Fields, RelayData } from './types'
import { Library, initialLibrary } from './Library'
import { Reassessment } from './Reassessment'
import { RecentReview } from './RecentReview'
import { Picks, Review } from './Review'
import { Deliveries, Overview, QueuePanel } from './Queue'
import { Rules, Sources, Decisions } from './Rules'
import { Blind, Compare, Models, Preferences } from './Models'
import css from './relay.module.css'

const sections: Record<string, Fields> = {
  library: { library: '素材库', reassessment: '新旧评分对比', overview: '概览' },
  review: { review: '审核', picks: 'AI 精选' },
  queue: { queue: '队列', deliveries: '投递记录' },
  rules: { rules: '规则', sources: '来源群', decisions: '筛选记录' },
  models: { models: '模型', preferences: '审美偏好', compare: '模型对照', blind: '模型盲测' },
}
const tabs = Object.entries(sections).map(([key, pages]) => ({ key, label: pages[key], to: '/relay/' + key }))
const primary: Fields = {
  library: '全部素材',
  review: '待审核',
  queue: '处理队列',
  rules: '转发规则',
  models: '模型与额度',
}

export default function Relay() {
  const current = useLocation().pathname.split('/').filter(Boolean)[1] || 'library'
  const active = Object.keys(sections).find((key) => Object.hasOwn(sections[key], current)) || 'library'
  const page = Object.hasOwn(sections[active], current) ? current : active
  const scroll = useRef(0)
  const [library, setLibrary] = useState(initialLibrary)
  const [review, setReview] = useState({ page: 0, id: '' })
  const [queue, setQueue] = useState<Fields>({})
  const [lane, setLane] = useState('fun')
  const [source, setSource] = useState('')
  const [pending, setPending] = useState(false)
  const locking = useRef(false)
  const uncertain = useRef(new Map<string, string>())
  const notify = useNotify()
  const writable = useWritable('relay')
  const client = useQueryClient()
  const snapshot = client.getQueryData<RelayData>([root])
  const poll =
    (page === 'blind' && snapshot?.blind.running) ||
    (page === 'deliveries' && snapshot?.deliveries.some((d) => ['pending', 'sending'].includes(d.status))) ||
    (['overview', 'rules', 'sources', 'blind', 'picks'].includes(page) &&
      snapshot?.jobs.some((j) => ['running', 'queued'].includes(j.status)))
  const refresh = () =>
    client.invalidateQueries({
      predicate: (q) =>
        String(q.queryKey[0]).startsWith(root) || String(q.queryKey[0]).startsWith('/api/workspace/models'),
    })
  const overview = useQueryPath<RelayData>(root, { refetchInterval: poll && !pending ? 5000 : false })
  const data = overview.data
  async function act<T extends WriteResult = WriteResult>(
    action: string,
    body: object,
    confirmation?: string,
  ) {
    if (!writable || locking.current || (confirmation && !window.confirm(confirmation))) return
    locking.current = true
    setPending(true)
    // A repeated submission after a lost response must carry its original operation ID.
    const key = JSON.stringify([action, body])
    const id = uncertain.current.get(key) || operationId()
    try {
      const result = await post<T>(root + '/' + action, { ...body, operation_id: id })
      uncertain.current.delete(key)
      if (action !== 'preview') {
        notify(result.message, 'ok')
        await refresh()
      }
      return result
    } catch (error) {
      const status = (error as { status?: number }).status
      const unknown = !status || status >= 500
      if (unknown) uncertain.current.set(key, id)
      notify((error as Error).message + (unknown ? ' 操作结果未确认，请先刷新核实。' : ''), 'error')
    } finally {
      locking.current = false
      setPending(false)
    }
  }
  function group(id: string, full = false) {
    const name = data?.groups.find((g) => g.id === id)?.name
    return name ? name + (full && name !== id ? ' · ' + id : '') : id
  }
  return (
    <div className={'stack ' + css.relay}>
      <PageHeader
        title="搬屎中心"
        subtitle={
          data && (
            <>
              今日采集 {data.stats.today_collected}　已发送 {data.stats.today_sent}　跳过{' '}
              {data.stats.today_skipped}
            </>
          )
        }
        actions={
          <>
            <button disabled={pending || overview.isFetching} onClick={() => void refresh()}>
              <RefreshCw size={14} />
              刷新状态
            </button>
          </>
        }
      />
      <Tabs items={tabs} active={active} label="搬屎栏目" />
      <nav aria-label="栏目视图" className={css.subnav}>
        {Object.entries(sections[active]).map(([key, label]) => (
          <Link key={key} to={'/relay/' + key} aria-current={key === page ? 'page' : undefined}>
            {primary[key] || label}
          </Link>
        ))}
        {active === 'library' && <Link to="/relay/sources">管理来源群</Link>}
      </nav>
      {overview.isError && <ErrorState error={overview.error} retry={() => void overview.refetch()} />}
      {overview.isPending && <Loading />}
      {data && (
        <RelayContext.Provider
          value={{ data, group, writable: writable && !pending && !overview.isError, pending, act }}
        >
          {page === 'library' && <Library state={library} update={setLibrary} scroll={scroll} />}
          {page === 'reassessment' && <Reassessment />}
          {page === 'overview' && <Overview />}
          {page === 'review' && (
            <RecentReview>
              <Review state={review} update={setReview} />
            </RecentReview>
          )}
          {page === 'picks' && <Picks lane={lane} setLane={setLane} />}
          {page === 'queue' && <QueuePanel filters={queue} change={setQueue} />}
          {page === 'deliveries' && <Deliveries />}
          {page === 'rules' && <Rules />}
          {page === 'sources' && <Sources search={source} change={setSource} />}
          {page === 'decisions' && <Decisions />}
          {page === 'models' && (
            <>
              <EffectiveModels tasks={['relay.intake', 'relay.outbound']} />
              <Models />
            </>
          )}
          {page === 'blind' && <EffectiveModels tasks={['relay.blind']} />}
          {page === 'preferences' && <Preferences />}
          {page === 'compare' && <Compare />}
          {page === 'blind' && <Blind />}
        </RelayContext.Provider>
      )}
    </div>
  )
}
