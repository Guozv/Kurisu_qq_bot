import { useEffect, useRef, useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { get } from '../api'
import { Badge, Empty, ErrorState, Loading, Modal } from '../ui'
import { ComparisonRow, type Comparison, type Results } from './Reassessment'
import { Pager, queryPath, signals, stamp, Status, useRelay } from './shared'
import type { Page } from './types'
import css from './relay.module.css'

type RecentItem = Comparison & {
  sent: boolean
  reviewed: boolean
  signal: 'like' | 'dislike' | 'top_tier' | 'not_funny' | ''
  manual_score: number | null
}
type RecentBatch = NonNullable<Results['batch']> & { reviewed: number; include_archived: boolean }
type RecentResults = Page<RecentItem> & { batch: RecentBatch | null }
const size = 20

function Feedback({ row, batch }: { row: RecentItem; batch: string }) {
  const { act, writable, pending } = useRelay()
  const [editing, setEditing] = useState(false)
  const params = { item_id: row.id, recent_batch: batch }
  return (
    <div className={css.comparisonOutcome}>
      <div className="row">
        <Badge tone={row.reviewed ? 'ok' : 'muted'}>{row.reviewed ? '本轮已审' : '本轮未审'}</Badge>
        {row.signal && <span>偏好 · {signals[row.signal]}</span>}
        {row.manual_score != null && <span>人工分 · {row.manual_score}</span>}
      </div>
      {row.status === 'completed' ? (
        <div className={'row ' + css.ratings}>
          {['like', 'dislike'].map((signal) => (
            <button
              key={signal}
              disabled={!writable}
              onClick={() => void act('feedback', { ...params, signal })}
            >
              {signals[signal]}
            </button>
          ))}
          <button disabled={!writable} onClick={() => setEditing(true)}>
            人工评分
          </button>
        </div>
      ) : (
        <span>重审未完成，暂不可评分</span>
      )}
      {editing && (
        <Modal title="人工评分" onClose={() => !pending && setEditing(false)}>
          <form
            className="stack"
            onSubmit={async (e) => {
              e.preventDefault()
              const manual_score = Number(new FormData(e.currentTarget).get('score'))
              if (await act('feedback', { ...params, signal: 'manual_score', manual_score }))
                setEditing(false)
            }}
          >
            <label className="field">
              人工评分（0–100 整数）
              <input
                type="number"
                name="score"
                min={0}
                max={100}
                step={1}
                required
                defaultValue={row.manual_score ?? ''}
              />
            </label>
            <button className="primary" disabled={!writable || row.status !== 'completed'}>
              保存评分
            </button>
          </form>
        </Modal>
      )}
    </div>
  )
}

export function RecentReview({ children }: { children: ReactNode }) {
  const { pending } = useRelay()
  const [queue, setQueue] = useState(false)
  const [page, setPage] = useState(0)
  const [recommended, setRecommended] = useState(false)
  const [unrated, setUnrated] = useState(false)
  const tabs = useRef<HTMLDivElement>(null)
  const path = queryPath('recent-review', {
    offset: String(page * size),
    limit: String(size),
    recommended: String(recommended),
    unrated: String(unrated),
  })
  const query = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => get<RecentResults>(path, signal),
    enabled: !queue,
    refetchInterval: ({ state }) => (!pending && state.data?.batch?.status === 'running' ? 5000 : false),
    staleTime: 0,
    gcTime: 0,
  })
  // Reviewing the last result of a filtered page can shrink the page count.
  const total = query.data?.total
  useEffect(() => {
    if (total != null && page && page * size >= total) setPage(Math.max(0, Math.ceil(total / size) - 1))
  }, [page, total])
  if (query.isPending) return <Loading />
  const error = query.isError && <ErrorState error={query.error} retry={() => void query.refetch()} />
  const batch = query.data?.batch
  if (!batch || !query.data)
    return (
      <>
        {error}
        {children}
      </>
    )
  return (
    <>
      <div className="row" ref={tabs} role="group" aria-label="审核视图">
        <button
          aria-pressed={!queue}
          className={!queue ? 'primary' : ''}
          disabled={pending}
          onClick={() => setQueue(false)}
        >
          最近重审
        </button>
        <button
          aria-pressed={queue}
          className={queue ? 'primary' : ''}
          disabled={pending}
          onClick={() => setQueue(true)}
        >
          原待审核队列
        </button>
      </div>
      {queue ? (
        children
      ) : (
        <>
          {error}
          <section className={'panel ' + css.comparisonProgress}>
            <div className="between">
              <div className="row" role="status">
                <strong>
                  重审 {batch.completed} / {batch.total}
                </strong>
                <Status value={batch.status === 'completed' ? 'done' : batch.status} />
              </div>
              <span>
                推荐 {batch.recommended} · 跳过 {batch.skipped} · 失败 {batch.failed}
              </span>
            </div>
            <progress aria-label="重审进度" max={batch.total || 1} value={batch.completed} />
            <div className="between">
              <strong>
                我已审 {batch.reviewed} / {batch.total}
              </strong>
              <span className="muted">
                {stamp(batch.started_at)} 开始
                {batch.include_archived ? ' · 含已归档素材' : ' · 未归档素材（含已发）'}
              </span>
            </div>
            <progress aria-label="我的审阅进度" max={batch.total || 1} value={batch.reviewed} />
            <p>反馈只记录偏好或人工分，不改原评分，不发送。</p>
          </section>
          <div className="between">
            <div className="row">
              <label>
                <input
                  type="checkbox"
                  checked={unrated}
                  onChange={(e) => {
                    setUnrated(e.target.checked)
                    setPage(0)
                  }}
                />
                只看未审
              </label>
              <label>
                <input
                  type="checkbox"
                  checked={recommended}
                  onChange={(e) => {
                    setRecommended(e.target.checked)
                    setPage(0)
                  }}
                />
                只看推荐
              </label>
            </div>
            <div className="row">
              <strong>共 {total} 件</strong>
              <Pager page={page} size={size} total={query.data.total} change={setPage} />
            </div>
          </div>
          {query.data.items.length ? (
            <div className="panel flush">
              {query.data.items.map((row) => (
                <ComparisonRow key={batch.id + ':' + row.id} row={row} sent={row.sent}>
                  <Feedback row={row} batch={batch.id} />
                </ComparisonRow>
              ))}
            </div>
          ) : (
            <Empty title="当前筛选下暂无素材" />
          )}
          {(page + 1) * size < query.data.total && (
            <button
              onClick={() => {
                tabs.current?.scrollIntoView({ block: 'start' })
                setPage(page + 1)
              }}
            >
              继续下一页
            </button>
          )}
        </>
      )}
    </>
  )
}
