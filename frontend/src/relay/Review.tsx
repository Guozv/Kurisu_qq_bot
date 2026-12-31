import { Link } from 'react-router-dom'
import { useQueryPath } from '../api'
import { Badge, Detail, Empty, ErrorState, Loading, Split } from '../ui'
import {
  category,
  corrected,
  reviewReason,
  reviewState,
  Content,
  RateActions,
  SendButton,
  summary,
  Thumbnail,
} from './Materials'
import {
  Jobs,
  kinds,
  reviewLabels,
  lanes,
  modelLabel,
  Pager,
  queryPath,
  stamp,
  Status,
  useRelay,
} from './shared'
import type { Candidate, Page } from './types'
import css from './relay.module.css'

const candidateState = (row: Candidate) => reviewState(row.item) || row.review_status
function CandidateStatus({ row }: { row: Candidate }) {
  const state = candidateState(row)
  return state ? (
    <Badge tone={state === 'pending' ? 'warn' : 'muted'}>{reviewLabels[state]}</Badge>
  ) : (
    <Status value={row.status} />
  )
}

type ReviewState = { page: number; id: string }
export function Review({ state, update }: { state: ReviewState; update: (s: ReviewState) => void }) {
  const { group, writable, act } = useRelay()
  const query = useQueryPath<Page<Candidate>>(
    queryPath('review-queue', { offset: String(state.page * 20), limit: '20' }),
  )
  const rows = query.data?.items || []
  const selected =
    rows.find((r) => r.id === state.id) ||
    (!state.id && matchMedia('(min-width:1120px)').matches ? rows[0] : undefined)
  const stateLabel = selected && candidateState(selected)
  const pending = stateLabel === 'pending'
  if (query.isPending) return <Loading />
  if (query.isError) return <ErrorState error={query.error} retry={() => void query.refetch()} />
  return (
    <>
      <div className="between">
        <span>待审核 {query.data.total} 项 · 每项独立绑定一条规则及其目标群</span>
        <Pager
          page={state.page}
          size={20}
          total={query.data.total}
          change={(page) => update({ page, id: '' })}
        />
      </div>
      {!rows.length ? (
        <Empty title="当前没有待人工审核的候选" />
      ) : (
        <Split
          detail={
            selected && (
              <Detail
                title="审核候选"
                key={selected.id}
                onClose={() => update({ ...state, id: 'closed' })}
                actions={
                  <div className={'row ' + css.ratings}>
                    {!corrected(selected.item) && (
                      <button
                        className="primary"
                        disabled={
                          !writable ||
                          !!stateLabel ||
                          !selected.rule_enabled ||
                          !selected.targets.length ||
                          selected.status !== 'waiting_manual'
                        }
                        onClick={() =>
                          void act(
                            'manual_decision',
                            {
                              item_id: selected.item_id,
                              rule_id: selected.rule_id,
                              rule_rev: selected.rule_rev,
                              candidate_version: selected.candidate_version,
                              targets: selected.targets,
                              decision: 'approve_send',
                            },
                            '批准规则「' +
                              selected.rule_name +
                              '」发送至 ' +
                              selected.targets.map((t) => group(t, true)).join('、') +
                              '？',
                          )
                        }
                      >
                        批准发送
                      </button>
                    )}
                    <button
                      disabled={!writable}
                      onClick={() =>
                        void act(
                          'manual_decision',
                          { item_id: selected.item_id, rule_id: selected.rule_id, decision: 'reject' },
                          '拒绝此规则的候选并取消相关待发消息？',
                        )
                      }
                    >
                      拒绝本规则
                    </button>
                    <button
                      className="danger"
                      disabled={!writable}
                      onClick={() =>
                        void act(
                          'manual_decision',
                          { item_id: selected.item_id, decision: 'exclude_global' },
                          '全局排除此素材，并取消所有规则下的待发消息？',
                        )
                      }
                    >
                      全局排除
                    </button>
                    {!stateLabel && <SendButton item={selected.item} />}
                  </div>
                }
              >
                <div className="stack">
                  <div>
                    <strong>
                      {selected.rule_name} · v{selected.rule_rev}
                    </strong>
                    <p>
                      {group(selected.item.gid, true)} →{' '}
                      {selected.targets.map((t) => group(t, true)).join('、') || '未配置'}
                    </p>
                  </div>
                  <div>
                    {stateLabel && (
                      <Badge tone={pending ? 'warn' : 'muted'}>{reviewLabels[stateLabel]}</Badge>
                    )}
                    {(!stateLabel ||
                      !['review_pending', 'skipped', 'category_mismatch'].includes(selected.status)) && (
                      <Status value={selected.status} />
                    )}
                    {stateLabel
                      ? selected.review_reason || reviewReason(selected.item)
                      : selected.skip_reason}{' '}
                    {selected.context_reason}
                  </div>
                  {Object.entries(selected.target_statuses || {}).map(([tid, status]) => (
                    <div className="row" key={tid}>
                      {selected.target_names?.[tid] || group(tid)} <Status value={status} />
                      {!corrected(selected.item) && status === 'delivery_failed' && (
                        <button
                          disabled={!writable || !!stateLabel || !selected.delivery_job_id}
                          onClick={() =>
                            void act(
                              'queue_action',
                              { id: selected.delivery_job_id, op: 'retry', target: tid },
                              '仅重试发往 ' + group(tid, true) + ' 的失败记录？',
                            )
                          }
                        >
                          仅重试此群
                        </button>
                      )}
                    </div>
                  ))}
                  <Content item={selected.item} />
                  <p>
                    {(selected.display_category ?? category(selected.item, selected.intake_category)) || '—'}{' '}
                    · {selected.intake_art_score != null && '审美 ' + selected.intake_art_score + ' · '}
                    {modelLabel(selected.intake_model)} 初评 {selected.intake_score ?? '—'} ·{' '}
                    {selected.intake_reason}
                  </p>
                  <div className="row">
                    <RateActions item={selected.item} />
                  </div>
                </div>
              </Detail>
            )
          }
        >
          <div className="panel flush">
            {rows.map((r) => (
              <button
                key={r.id}
                className={css.candidate}
                aria-pressed={r.id === selected?.id}
                onClick={() => update({ ...state, id: r.id })}
              >
                <Thumbnail item={r.item} />
                <span className="truncate">
                  <b>
                    {r.rule_name} · {summary(r.item)}
                  </b>
                  <span className="muted small truncate">
                    {group(r.item.gid)} → {r.targets.map((t) => group(t)).join('、')}
                  </span>
                </span>
                <b>{r.intake_score ?? '—'}</b>
                <span>
                  {r.display_category ?? category(r.item, r.intake_category)} <CandidateStatus row={r} />
                </span>
              </button>
            ))}
          </div>
        </Split>
      )}
    </>
  )
}

export function Picks({ lane, setLane }: { lane: string; setLane: (v: string) => void }) {
  const { data, act, writable } = useRelay()
  const picks = data.picks.filter((p) => {
    if ((p.lane || 'fun') !== lane || p.items.length !== 1) return false
    const item = p.items[0]
    if (
      !Object.hasOwn(kinds, item.kind) ||
      reviewState(item) === 'pending' ||
      (p.review_status ?? (p.category === '写真待核' ? 'pending' : '')) === 'pending'
    )
      return false
    const portrait = p.is_portrait ?? ['成人Cosplay', '公开成人写真', '写真'].includes(p.category || '')
    if (lane !== 'art') return !portrait
    if (item.kind === 'image' && !portrait) return true
    const rule = data.rules.find((r) => r.id === p.rule_id)
    return (
      rule?.lane === 'art' &&
      rule.art_portraits &&
      rule.sources.includes(item.gid) &&
      (item.kind === 'image' || (item.art_album && rule.art_albums && rule.kinds.includes('forward')))
    )
  })
  return (
    <>
      <div className="between">
        <div className="row">
          {Object.entries(lanes).map(([key, label]) => (
            <button key={key} aria-pressed={lane === key} onClick={() => setLane(key)}>
              {label}
            </button>
          ))}
        </div>
        <Link to="/relay/decisions">筛选记录与跳过原因</Link>
        <Link to="/relay/deliveries">投递记录</Link>
      </div>
      {!picks.length && <Empty title="此分类暂无精选" />}
      <div className={css.grid}>
        {picks.map((p) => (
          <section key={p.id} className="panel stack">
            <div className="between">
              <strong>{p.rule || lanes[lane]}</strong>
              <Status value={p.status} />
            </div>
            <div className="row">
              <Badge>{lanes[lane]}</Badge>
              {p.items[0].art_album && <Badge>打包图集</Badge>}
              {p.score ?? '未评分'} · {stamp(p.at)}
            </div>
            <p>{p.reason}</p>
            <Content item={p.items[0]} />
            <div className="row">
              {p.review_status !== 'skipped' && ['trial', 'queued', 'picked'].includes(p.status) && (
                <SendButton item={p.items[0]} pick={p} />
              )}
              <button
                disabled={!writable}
                onClick={() =>
                  void act('exclude', { ids: p.ids, excluded: true }, '排除这件精选并取消待发消息？')
                }
              >
                排除素材
              </button>
            </div>
          </section>
        ))}
      </div>
      <Jobs />
    </>
  )
}
