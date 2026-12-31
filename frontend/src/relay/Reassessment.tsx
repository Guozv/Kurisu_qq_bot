import { useState, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { get } from '../api'
import { Badge, Empty, ErrorState, Loading, Modal } from '../ui'
import { Content, Thumbnail, ReactionInfo } from './Materials'
import { kinds, Pager, queryPath, reviewLabels, signed, stamp, Status, useRelay } from './shared'
import type { Material, Page, Reaction } from './types'
import css from './relay.module.css'

type Rating =
  | (Reaction & {
      category: string
      score: number | null
      reason: string
      review_status: '' | keyof typeof reviewLabels
      recommend?: boolean | null
    })
  | null
export type Comparison = Pick<Material, 'id' | 'gid' | 'at' | 'kind' | 'nodes' | 'archived'> & {
  old_intake: Rating
  old_outbound: Rating
  new_intake: Rating
  new_outbound: Rating
  old_reason: string
  status: string
  reason: string
  recommended: boolean
  attempts: number
  next_attempt_at: number
}
export type Results = Page<Comparison> & {
  batch: {
    id: string
    started_at: number
    window_start: number
    window_end: number
    status: 'running' | 'completed' | 'paused'
    total: number
    completed: number
    recommended: number
    failed: number
    skipped: number
  } | null
}
const size = 30

function Stage({ row, outbound = false }: { row: Comparison; outbound?: boolean }) {
  const old = outbound ? row.old_outbound : row.old_intake
  const current = outbound ? row.new_outbound : row.new_intake
  const score = (r: Rating) => (outbound && r?.review_status === 'pending' ? null : r?.score)
  const before = score(old),
    after = score(current)
  const delta = before != null && after != null ? after - before : null
  function line(label: string, rating: Rating) {
    return (
      <div>
        <span className="muted">{label} </span>
        <b>
          {rating?.category || '—'} · {score(rating) ?? '—'}
        </b>
        {rating?.review_status && ' · ' + reviewLabels[rating.review_status]}
        {rating?.recommend != null && !rating.review_status && (rating.recommend ? ' · 推荐' : ' · 不推荐')}
        {rating && <ReactionInfo rating={rating} />}
        {rating?.reason && <p className="muted">{rating.reason}</p>}
      </div>
    )
  }
  return (
    <section className={css.comparisonStage}>
      <div className="row">
        <strong>{outbound ? '复评' : '初评'}</strong>
        {delta != null && (
          <b className={delta > 0 ? 'success-text' : delta < 0 ? 'warn-text' : 'muted'}>{signed(delta)}</b>
        )}
      </div>
      {line('旧', old)}
      {line('新', current)}
    </section>
  )
}

export function ComparisonRow({
  row,
  sent,
  children,
}: {
  row: Comparison
  sent?: boolean
  children?: ReactNode
}) {
  const { group } = useRelay()
  const [open, setOpen] = useState(false)
  const verdict =
    sent == null
      ? row.recommended
        ? '新版会入选'
        : '新版未入选'
      : row.recommended
        ? '重审推荐'
        : '重审未推荐'
  return (
    <article className={css.comparisonRow}>
      <div className={css.comparisonSource}>
        <button aria-label="预览素材" onClick={() => setOpen(true)}>
          <Thumbnail item={row} />
          预览
        </button>
        <div>
          <div className="row">
            {sent != null && <Badge>{sent ? '曾发送' : '无发送记录'}</Badge>}
            {row.archived && <Badge>原记录已归档</Badge>}
            {row.status === 'completed' ? (
              <Badge tone={row.recommended ? 'ok' : 'muted'}>{verdict}</Badge>
            ) : (
              <Status value={row.status} />
            )}
          </div>
          <strong>{group(row.gid)}</strong>
          <p className="small muted">
            {kinds[row.kind]} · {stamp(row.at)}
          </p>
          {row.status.startsWith('pending_') && row.attempts > 0 && (
            <p className="small warn-text">
              尝试 {row.attempts} 次 · 下次 {stamp(row.next_attempt_at)}
            </p>
          )}
        </div>
      </div>
      <Stage row={row} />
      <Stage row={row} outbound />
      <div className={css.comparisonOutcome}>
        <span>
          <b>{sent == null ? '原落选原因' : '原判断'}</b>　{row.old_reason || '未记录'}
        </span>
        {row.reason && (
          <span>
            <b>新版判断</b>　{row.reason}
          </span>
        )}
      </div>
      {children}
      {open && (
        <Modal title="素材预览" onClose={() => setOpen(false)}>
          <Content item={row} anonymous />
        </Modal>
      )}
    </article>
  )
}

export function Reassessment() {
  const [page, setPage] = useState(0)
  const [recommended, setRecommended] = useState(false)
  const path = queryPath('reassessment', {
    offset: String(page * size),
    limit: String(size),
    recommended: String(recommended),
  })
  const query = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => get<Results>(path, signal),
    refetchInterval: ({ state }) =>
      state.status === 'success' && state.data?.batch?.status === 'running' ? 5000 : false,
    staleTime: 0,
    gcTime: 0,
  })
  if (query.isError) return <ErrorState error={query.error} retry={() => void query.refetch()} />
  if (query.isPending) return <Loading />
  const { batch, items, total } = query.data
  if (!batch) return <Empty title="暂无重评批次" detail="批次开始后可在此查看新旧评分。" />
  return (
    <>
      <section className={'panel ' + css.comparisonProgress}>
        <div className="between">
          <div className="row" role="status">
            <strong>Qwen 隔离重评</strong>
            <Status value={batch.status === 'completed' ? 'done' : batch.status} />
            <b>
              {batch.completed} / {batch.total}
            </b>
          </div>
          <span>
            新版会入选 {batch.recommended} · 跳过 {batch.skipped} · 失败 {batch.failed}
          </span>
        </div>
        <progress aria-label="重评进度" max={batch.total || 1} value={batch.completed} />
        <p className="muted small">
          最近 24 小时 · {stamp(batch.window_start)} 至 {stamp(batch.window_end)}（北京时间） ·{' '}
          {stamp(batch.started_at)} 开始
        </p>
        <p>一次性对比，仅供审阅。新版推荐不会改写原评分、解除归档或发送素材。分差为新分减旧分。</p>
      </section>
      <div className="between">
        <label>
          <input
            type="checkbox"
            checked={recommended}
            onChange={(event) => {
              setRecommended(event.target.checked)
              setPage(0)
            }}
          />
          只看原来被拦、新版推荐
        </label>
        <div className="row">
          <strong>共 {total} 件</strong>
          <Pager page={page} size={size} total={total} change={setPage} />
        </div>
      </div>
      {items.length ? (
        <div className="panel flush">
          {items.map((row) => (
            <ComparisonRow key={row.id} row={row} />
          ))}
        </div>
      ) : (
        <Empty title={recommended ? '暂无新版推荐的素材' : '本批次暂无素材'} />
      )}
    </>
  )
}
