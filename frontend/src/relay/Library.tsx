import { useEffect, useRef, useState, type Dispatch, type RefObject, type SetStateAction } from 'react'
import { flexRender, getCoreRowModel, useReactTable, type ColumnDef } from '@tanstack/react-table'
import { Filter, Search } from 'lucide-react'
import { useQueryPath } from '../api'
import { Badge, Detail, Empty, ErrorState, Loading, Modal, Split } from '../ui'
import {
  Choice,
  categories,
  lanes,
  reviewLabels,
  kinds,
  models,
  outboundModels,
  Pager,
  queryPath,
  signed,
  stamp,
  Status,
  statuses,
  useRelay,
} from './shared'
import {
  category,
  corrected,
  ownerLabel,
  delta,
  intake,
  ItemDetails,
  outboundScore,
  reviewState,
  reviewReason,
  RateActions,
  SendButton,
  summary,
  Thumbnail,
} from './Materials'
import type { Catchup, Fields, Material, Page } from './types'
import css from './relay.module.css'

const sorts = {
  recent: '最新入库',
  intake_desc: '初评最高',
  outbound_desc: '复评最高',
  manual_desc: '人工分最高',
  divergence_desc: '分歧最大',
  score_desc: '分数从高到低',
  score_asc: '分数从低到高',
}
const special = {
  '': '全部状态',
  high: '评分分歧 ≥20',
  qwen_high: 'Qwen 高 / GPT 低',
  gpt_high: 'GPT 高 / Qwen 低',
  sent: '已发送',
  unsent: '未发送',
  context: '需要上下文',
  excluded: '已排除',
  failed: '失败或异常',
  archived: '已归档表情包',
}
const size = 40
export const initialLibrary = {
  filters: { sort: 'recent' } as Fields,
  search: '',
  page: 0,
  more: false,
  id: null as string | null,
  checked: [] as string[],
}
type State = typeof initialLibrary
function pathFor(state: State) {
  const { special, ...fields } = state.filters
  if (['high', 'qwen_high', 'gpt_high'].includes(special)) fields.divergence = special
  if (['sent', 'unsent'].includes(special)) fields.delivery_status = special
  if (['context', 'excluded', 'failed', 'archived'].includes(special)) fields[special + '_only'] = 'true'
  return queryPath('items', { ...fields, offset: String(state.page * size), limit: String(size) })
}

const columns: ColumnDef<Material>[] = [
  { id: 'select' },
  { id: 'thumb', header: '预览', cell: ({ row }) => <Thumbnail item={row.original} /> },
  {
    id: 'summary',
    header: '素材 / 来源',
    cell: function Summary({ row }) {
      const { group } = useRelay()
      const item = row.original
      const reason = reviewState(item) && reviewReason(item)
      return (
        <>
          <button className={css.title} title={summary(item)}>
            {summary(item)}
          </button>
          <div className="small muted truncate">
            {group(item.gid)} · {stamp(item.at)}
            {item.historical ? ' · 历史' : ''}
            {intake(item)?.origin === 'manual' && ' · 人工重评'}
          </div>
          {reason && (
            <div className={'small warn-text ' + css.reason} title={reason}>
              {reason}
            </div>
          )}
        </>
      )
    },
  },
  {
    id: 'category',
    header: '分类',
    cell: ({ row }) => {
      const art = intake(row.original)?.art_score
      return (
        <div className={css.category}>
          {ownerLabel(row.original) || category(row.original) || '—'}
          {art != null && <div>审美 {art}</div>}
        </div>
      )
    },
  },
  ...['初评', '复评', '人工'].map((header, i): ColumnDef<Material> => ({
    id: header,
    header,
    cell: ({ row }) => {
      const item = row.original
      const val = [intake(item)?.score, outboundScore(item), item.manual_score][i]
      const diff = delta(item)
      return (
        <span className={val == null ? 'subtle' : css.number}>
          {val ?? '—'}
          {i === 1 && diff != null && Math.abs(diff) >= 20 && (
            <small className="warn-text">{signed(diff)}</small>
          )}
        </span>
      )
    },
  })),
  {
    id: 'status',
    header: '状态',
    cell: ({ row }) => {
      const i = row.original
      if (corrected(i)) return <Status value="review_only" />
      const state = reviewState(i)
      if (state && !i.archived && !i.excluded) {
        return <Badge tone={state === 'pending' ? 'warn' : 'muted'}>{reviewLabels[state]}</Badge>
      }
      return (
        <Status
          value={
            i.archived
              ? 'archived'
              : i.excluded
                ? 'excluded'
                : i.queue?.paused
                  ? 'paused'
                  : i.queue?.status || i.deliveries?.[0]?.status || 'collected'
          }
        />
      )
    },
  },
]

export function Library({
  state,
  update,
  scroll,
}: {
  state: State
  update: Dispatch<SetStateAction<State>>
  scroll: RefObject<number>
}) {
  const { data, group, writable, act } = useRelay()
  const query = useQueryPath<Page<Material>>(pathFor(state))
  const items = query.data?.items || []
  const total = query.data?.total || 0
  const [catchup, setCatchup] = useState(false)
  const anchor = useRef(-1)
  const box = useRef<HTMLDivElement>(null)
  const patch = (values: Partial<State>) => update((old) => ({ ...old, ...values }))
  const filter = (values: Fields) => {
    anchor.current = -1
    scroll.current = 0
    patch({
      filters: { ...state.filters, query: state.search.trim(), ...values },
      id: null,
      page: 0,
      checked: [],
    })
  }
  const changePage = (page: number) => {
    anchor.current = -1
    scroll.current = 0
    patch({ page, checked: [], id: null })
  }
  useEffect(() => {
    if (query.data && !items.length && state.page) changePage(0)
    if (box.current) box.current.scrollTop = scroll.current
  }, [query.data, state.page])
  const selected =
    state.id === null && matchMedia('(min-width:1120px)').matches
      ? items[0]
      : items.find((i) => i.id === state.id)
  const picked = items.filter((i) => state.checked.includes(i.id))
  const ids = picked.map((i) => i.id)
  const restore = !!ids.length && picked.every((i) => i.excluded)
  function choice(key: string, label: string, options: Fields) {
    return (
      <Choice
        label={label}
        value={state.filters[key] || ''}
        options={options}
        change={(v) => filter({ [key]: v })}
      />
    )
  }
  function selectRange(start: number, end: number) {
    const range = items.slice(Math.min(start, end), Math.max(start, end) + 1)
    patch({ checked: [...new Set([...ids, ...range.map((item) => item.id)])] })
  }
  async function batch(remove = false) {
    const result = remove
      ? await act(
          'delete',
          { ids, confirmed: true },
          '永久删除所选 ' + ids.length + ' 件素材，并取消待发消息？',
        )
      : await act(
          'exclude',
          { ids, excluded: !restore },
          restore ? '恢复所选素材？' : '排除所选素材并取消待发消息？',
        )
    if (result) patch({ checked: [], id: remove ? null : state.id })
  }
  const table = useReactTable({
    data: items,
    columns,
    getRowId: (r) => r.id,
    getCoreRowModel: getCoreRowModel(),
  })
  return (
    <>
      <form
        className={css.filters}
        onSubmit={(e) => {
          e.preventDefault()
          filter({ query: state.search.trim() })
        }}
      >
        <label className={css.search}>
          <Search size={15} />
          <input
            aria-label="关键词"
            type="search"
            maxLength={80}
            placeholder="搜索内容或昵称"
            value={state.search}
            onChange={(e) => {
              patch({ search: e.target.value })
              if (!e.target.value) filter({ query: '' })
            }}
          />
        </label>
        {choice('gid', '来源群', {
          '': '全部来源',
          ...Object.fromEntries(data.sources.map((s) => [s.gid, group(s.gid)])),
        })}
        {choice('kind', '消息类型', { '': '全部类型', ...kinds })}
        {choice('category', '评分分类', {
          '': '全部分类',
          ...Object.fromEntries(categories.map((c) => [c, c])),
        })}
        {choice('review_status', '复评状态', { '': '复评状态', ...reviewLabels })}
        {choice('special', '状态与分歧', special)}
        {choice('sort', '排序', sorts)}
        <button type="button" aria-expanded={state.more} onClick={() => patch({ more: !state.more })}>
          <Filter size={14} />
          更多
        </button>
        <button type="submit">筛选</button>
        <button
          type="button"
          className="quiet"
          onClick={() => {
            scroll.current = 0
            anchor.current = -1
            update(initialLibrary)
          }}
        >
          重置
        </button>
        {state.more && (
          <div className="toolbar">
            {choice('intake_origin', '初评来源', { '': '全部初评来源', manual: '人工重评' })}
            {choice('intake_model', '入库模型', { '': '全部初评模型', ...models })}
            {choice('outbound_model', '出库模型', { '': '全部复评模型', ...outboundModels })}
            {choice('manual_status', '人工评分', {
              '': '全部人工评分',
              scored: '已人工评分',
              unscored: '未人工评分',
            })}
            {choice('queue_status', '队列状态', {
              '': '全部队列状态',
              ...Object.fromEntries(Object.entries(statuses).filter(([k]) => k !== 'paused')),
            })}
            {Object.entries({
              intake_min: '初评最低',
              intake_max: '初评最高',
              outbound_min: '复评最低',
              outbound_max: '复评最高',
            }).map(([key, label]) => (
              <input
                key={key}
                type="number"
                aria-label={label}
                placeholder={label}
                min="0"
                max="100"
                value={state.filters[key] || ''}
                onChange={(e) => {
                  if (e.target.validity.valid) filter({ [key]: e.target.value })
                }}
              />
            ))}
          </div>
        )}
      </form>
      {Object.values(data.catchup || {})
        .filter((j) => j.active || j.cancellable)
        .map((j) => (
          <div key={j.batch_id} className="row notice">
            <Badge>{j.active ? '补发中' : '补发待发送'}</Badge>
            {j.rule_name} → {group(j.target)} · 已入队 {j.sent_count}/{j.queued_total} · 已跳过{' '}
            {j.skipped_count} {j.last_message}
            <button
              className="danger"
              disabled={!writable}
              onClick={() =>
                void act(
                  'catchup_cancel',
                  { target: j.target, batch_id: j.batch_id, confirmed: true },
                  '停止向 ' +
                    group(j.target, true) +
                    ' 补发并取消本批待发送消息？已交给 QQ 的消息可能无法撤回。',
                )
              }
            >
              停止补发
            </button>
          </div>
        ))}
      <div className="between">
        <div className="row small" role="status">
          <strong>共 {total} 件</strong>
          <span className="muted">
            已评分 {query.data?.reviewed ?? 0} · 已选 {picked.length}
          </span>
          {state.filters.intake_origin === 'manual' && <span>人工重评仅供审阅，不会自动投递。</span>}
          {query.isFetching && <span>更新中…</span>}
        </div>
        <div className="row">
          {picked.length > 0 && (
            <>
              <button
                disabled={picked.length < 2}
                onClick={() =>
                  selectRange(items.indexOf(picked[0]), items.indexOf(picked[picked.length - 1]))
                }
              >
                连续选择
              </button>
              <button
                onClick={() => {
                  anchor.current = -1
                  patch({ checked: [] })
                }}
              >
                取消选择
              </button>
              <button disabled={!writable} onClick={() => void batch()}>
                {restore ? '恢复' : '排除'}
              </button>
              <button className="danger" disabled={!writable} onClick={() => void batch(true)}>
                删除
              </button>
              {picked.length === 1 && <SendButton key={picked[0].id} item={picked[0]} />}
            </>
          )}
          <button disabled={!writable || !data.blind.model} onClick={() => setCatchup(true)}>
            补发未发素材
          </button>
        </div>
      </div>
      {query.isError ? (
        <ErrorState error={query.error} retry={() => void query.refetch()} />
      ) : query.isPending ? (
        <Loading />
      ) : !items.length ? (
        <Empty title="没有匹配的素材" detail="请调整筛选条件，或在来源群开启采集后补拉历史。" />
      ) : (
        <Split
          detail={
            selected && (
              <Detail
                key={selected.id}
                title="素材详情"
                onClose={() => patch({ id: '' })}
                actions={
                  <div className={'row ' + css.ratings}>
                    <RateActions item={selected} />
                    <SendButton item={selected} />
                  </div>
                }
              >
                <ItemDetails item={selected} />
              </Detail>
            )
          }
        >
          <div className={'panel flush ' + css.list}>
            <div
              className={css.viewport}
              ref={box}
              onScroll={(e) => {
                scroll.current = e.currentTarget.scrollTop
              }}
            >
              <table className={css.libraryTable} aria-label="素材列表">
                <thead>
                  {table.getHeaderGroups().map((h) => (
                    <tr key={h.id}>
                      {h.headers.map((c) => (
                        <th key={c.id}>
                          {c.column.id === 'select' ? (
                            <input
                              type="checkbox"
                              aria-label="全选本页"
                              checked={!!items.length && picked.length === items.length}
                              onChange={(e) =>
                                patch({ checked: e.target.checked ? items.map((i) => i.id) : [] })
                              }
                            />
                          ) : (
                            flexRender(c.column.columnDef.header, c.getContext())
                          )}
                        </th>
                      ))}
                    </tr>
                  ))}
                </thead>
                <tbody>
                  {table.getRowModel().rows.map((row) => (
                    <tr
                      key={row.id}
                      onClick={() => patch({ id: row.id })}
                      aria-selected={row.id === selected?.id}
                      className={row.id === selected?.id ? 'selected' : ''}
                    >
                      {row.getVisibleCells().map((c) => (
                        <td key={c.id}>
                          {c.column.id === 'select' ? (
                            <input
                              type="checkbox"
                              aria-label={'选择第 ' + (row.index + 1) + ' 条'}
                              checked={ids.includes(row.id)}
                              onClick={(e) => e.stopPropagation()}
                              onChange={(e) => {
                                if ((e.nativeEvent as MouseEvent).shiftKey && anchor.current >= 0)
                                  selectRange(anchor.current, row.index)
                                else
                                  patch({
                                    checked: e.target.checked
                                      ? [...ids, row.id]
                                      : ids.filter((v) => v !== row.id),
                                  })
                                anchor.current = row.index
                              }}
                            />
                          ) : (
                            flexRender(c.column.columnDef.cell, c.getContext())
                          )}
                        </td>
                      ))}
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <Pager page={state.page} size={size} total={total} change={changePage} />
          </div>
        </Split>
      )}
      {catchup && <CatchupModal close={() => setCatchup(false)} />}
    </>
  )
}

function CatchupModal({ close }: { close: () => void }) {
  const { data, writable, pending, act, group } = useRelay()
  const rules = data.rules.filter((r) => r.enabled && r.targets.length)
  const [id, setId] = useState(rules[0]?.id)
  const [target, setTarget] = useState(rules[0]?.targets[0])
  const rule = rules.find((r) => r.id === id)
  const query = useQueryPath<Catchup>(queryPath('catchup-preview', { rule_id: id, target }), {
    enabled: writable && !!rule && !!target,
  })
  const result = query.data
  const skipped: Fields = {
    already_sent: '已发送',
    duplicate: '重复',
    below_threshold: '未达标',
    category_mismatch: '超出规则范围',
    missing_context: '缺上下文',
    local_filter: '本地过滤',
    excluded_or_stopped: '排除或停发',
    unscored: '未评分',
  }
  return (
    <Modal title="补发未发素材" onClose={() => !pending && close()}>
      {!rule ? (
        <p>请先启用至少一条含目标群的转发规则。</p>
      ) : (
        <div className="stack">
          <Choice
            label="转发规则"
            value={id}
            options={Object.fromEntries(rules.map((r) => [r.id, r.name + ' · ' + lanes[r.lane || 'fun']]))}
            change={(v) => {
              setId(v)
              setTarget(rules.find((r) => r.id === v)!.targets[0])
            }}
          />
          <Choice
            label="目标群"
            value={target}
            options={Object.fromEntries(rule.targets.map((t) => [t, group(t, true)]))}
            change={setTarget}
          />
          {query.isError ? (
            <ErrorState error={query.error} />
          ) : query.isFetching || !result ? (
            <Loading />
          ) : (
            <>
              <strong>
                可补发 {result.count} 条 · 门槛 {result.threshold} 分
              </strong>
              <p>
                每条间隔 {result.interval_seconds} 秒，每小时最多 {result.hourly} 批，预计{' '}
                {result.estimated_minutes} 分钟。
              </p>
              <p>
                已跳过{' '}
                {Object.entries(result.skipped)
                  .filter(([, n]) => n)
                  .map(([k, n]) => (skipped[k] || k) + ' ' + n)
                  .join(' · ') || '0 条'}
              </p>
              <button
                className="primary"
                disabled={
                  !writable ||
                  !result.count ||
                  result.rule_id !== id ||
                  result.target !== target ||
                  result.rule_rev !== rule.rev
                }
                onClick={async () => {
                  if (
                    await act('catchup_start', {
                      rule_id: id,
                      rule_rev: result.rule_rev,
                      target,
                      confirmed: true,
                    })
                  )
                    close()
                }}
              >
                确认开始补发
              </button>
            </>
          )}
        </div>
      )}
    </Modal>
  )
}
