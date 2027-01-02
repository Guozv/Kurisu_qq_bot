import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { job, useQueryPath, useWritable } from '../../api'
import { Badge, ErrorState, Loading, Modal } from '../../ui'
import { useAction, workspace } from '../common'
import { QoderLimits } from './ProviderActions'
import { type Snapshot } from './snapshot'
import css from './usage.module.css'

const endpoint = workspace + 'models/limits'
type Limits = {
  revision: string
  agent: { warn: number; limit: number; per_run: number; used: number | null }
  relay: {
    gpt_daily_limit: number
    gpt_hourly_limit: number
    daily_used: number | null
    hourly_used: number | null
  }
  qwen: {
    context: number
    concurrency: number
    contexts: number[]
    max_context: number
    max_concurrency: number
  }
  qoder: {
    daily: number | null
    hourly: number | null
    daily_used: number
    hourly_used: number
    active: number
  }
}
const groups = {
  agent: { title: '后台 GPT', note: '每日硬上限设为 0 时不限制总量。', href: '/system/analytics/usage' },
  relay: { title: '搬运 GPT', note: '任一上限为 0 时禁止调用。', href: '/relay/models' },
  qwen: { title: '本地 Qwen', note: '运行参数受部署上限约束。', href: '/system/models/hybrid' },
  qoder: {
    title: 'Qoder CN',
    note: '按预留请求计数，实际扣分与余额未知。',
    href: '/system/models/providers',
  },
}
type Kind = Exclude<keyof typeof groups, 'qoder'>
type Bound = { name: string; label: string; value: number; min: number; max: number; choices?: number[] }
function fields(kind: Kind, d: Limits): Bound[] {
  if (kind === 'agent')
    return [
      { name: 'warn', label: '每日提醒阈值', value: d.agent.warn, min: 1, max: 100000 },
      { name: 'limit', label: '每日硬上限', value: d.agent.limit, min: 0, max: 100000 },
      { name: 'per_run', label: '每轮任务请求上限', value: d.agent.per_run, min: 1, max: 12 },
    ]
  if (kind === 'relay')
    return [
      { name: 'gpt_daily_limit', label: '每日上限', value: d.relay.gpt_daily_limit, min: 0, max: 1000 },
      { name: 'gpt_hourly_limit', label: '每小时上限', value: d.relay.gpt_hourly_limit, min: 0, max: 100 },
    ]
  const q = d.qwen
  return [
    {
      name: 'context',
      label: '上下文窗口（Token）',
      value: q.context,
      min: 1,
      max: q.max_context,
      choices: q.contexts.filter((n) => n > 0 && n <= q.max_context),
    },
    { name: 'concurrency', label: '最大并发', value: q.concurrency, min: 1, max: q.max_concurrency },
  ]
}
function Edit({ kind, limits, close }: { kind: Kind; limits: Limits; close: () => void }) {
  const [initial] = useState(limits)
  const action = useAction()
  const cache = useQueryClient()
  const bounds = fields(kind, initial)
  const info = groups[kind]
  const stale = initial.revision !== limits.revision
  const locked = stale || action.disabled
  return (
    <Modal
      title={'调整' + info.title}
      onClose={() => {
        if (!action.busy) close()
      }}
    >
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault()
          if (locked) return
          const form = new FormData(e.currentTarget)
          const changes = Object.fromEntries(bounds.map((b) => [b.name, Number(form.get(b.name))]))
          const summary = bounds
            .filter((b) => changes[b.name] !== b.value)
            .map((b) => b.label + ' ' + b.value + ' → ' + changes[b.name])
          if (!summary.length) {
            close()
            return
          }
          if (!window.confirm('确认更新' + info.title + '？\n' + summary.join('\n'))) return
          const receipt = await action.run(
            () =>
              job(
                'ui.model.limits',
                { revision: initial.revision, kind, ...changes },
                { confirm: { reviewed: true } },
              ),
            '已更新' + info.title + '限额',
          )
          if (receipt) close()
          else await cache.invalidateQueries({ queryKey: [endpoint] })
        }}
      >
        <p className="notice">{info.note}</p>
        {bounds.map((b) => (
          <label key={b.name} className="field">
            <span>
              {b.label}
              {!b.choices && (
                <small className="muted">
                  {' '}
                  · {b.min}–{b.max}
                </small>
              )}
            </span>
            {b.choices ? (
              <select
                name={b.name}
                aria-label={b.label}
                required
                disabled={locked}
                defaultValue={b.choices.includes(b.value) ? b.value : ''}
              >
                {!b.choices.includes(b.value) && (
                  <option value="" disabled>
                    请选择服务支持的窗口
                  </option>
                )}
                {b.choices.map((n) => (
                  <option key={n} value={n}>
                    {n.toLocaleString('zh-CN')}
                  </option>
                ))}
              </select>
            ) : (
              <input
                name={b.name}
                aria-label={b.label}
                type="number"
                defaultValue={b.value}
                disabled={locked}
                min={b.min}
                max={b.max}
                required
              />
            )}
          </label>
        ))}
        {stale && (
          <p role="alert" className="warn-text">
            限额已变化，请关闭后重新打开核对。
          </p>
        )}
        <button className="primary" disabled={locked}>
          保存限额
        </button>
      </form>
    </Modal>
  )
}

const n = (value: number | null) => (value == null ? '—' : value.toLocaleString('zh-CN'))
function Current({ data, limits: l }: { data: Snapshot; limits: Limits }) {
  const [editing, edit] = useState<Kind>()
  const system = useWritable('system')
  const relay = useWritable('relay')
  const allowed = (kind: Kind) => system && (kind !== 'relay' || relay)
  const { agent: a, relay: r, qwen: q, qoder: c } = l
  const reached = (used: number | null, limit: number | null) =>
    limit != null && used != null && used >= limit
  const states = {
    agent: a.limit > 0 && reached(a.used, a.limit) ? '已达上限' : '',
    relay:
      !r.gpt_daily_limit || !r.gpt_hourly_limit
        ? '暂停调用'
        : reached(r.daily_used, r.gpt_daily_limit) || reached(r.hourly_used, r.gpt_hourly_limit)
          ? '已达上限'
          : '',
    qwen: '',
    qoder:
      c.daily == null || c.hourly == null
        ? '未设置'
        : !c.daily || !c.hourly
          ? '暂停调用'
          : reached(c.daily_used, c.daily) || reached(c.hourly_used, c.hourly)
            ? '已达上限'
            : '',
  }
  const stats = {
    agent: [
      ['今日已用 / 上限', n(a.used) + ' / ' + (a.limit === 0 ? '不限' : n(a.limit))],
      ['每日提醒', n(a.warn) + ' 次'],
      ['每轮上限', n(a.per_run) + ' 次'],
    ],
    relay: [
      ['今日已用 / 上限', n(r.daily_used) + ' / ' + n(r.gpt_daily_limit)],
      ['本小时已用 / 上限', n(r.hourly_used) + ' / ' + n(r.gpt_hourly_limit)],
    ],
    qwen: [
      ['上下文 / 服务上限', n(q.context) + ' / ' + n(q.max_context) + ' Token'],
      ['并发 / 服务上限', n(q.concurrency) + ' / ' + n(q.max_concurrency)],
    ],
    qoder: [
      ['今日已用 / 上限', n(c.daily_used) + ' / ' + n(c.daily)],
      ['本小时已用 / 上限', n(c.hourly_used) + ' / ' + n(c.hourly)],
      ['处理中', n(c.active) + ' 次'],
    ],
  }
  return (
    <>
      <div className={css.cards}>
        {(Object.keys(groups) as (keyof typeof groups)[]).map((kind) => (
          <section className="panel stack" key={kind} aria-label={groups[kind].title + '限额'}>
            <header className="between">
              <h3 className="row">
                <Link to={groups[kind].href}>{groups[kind].title} ↗</Link>
                {states[kind] && <Badge tone="warn">{states[kind]}</Badge>}
              </h3>
              {kind === 'qoder' ? (
                <QoderLimits
                  data={data}
                  current={{ daily: c.daily, hourly: c.hourly, revision: l.revision }}
                />
              ) : (
                allowed(kind) && (
                  <button aria-label={'调整' + groups[kind].title} onClick={() => edit(kind)}>
                    调整
                  </button>
                )
              )}
            </header>
            <dl className={css.stats}>
              {stats[kind].map(([label, value]) => (
                <div className="between" key={label}>
                  <dt>{label}</dt>
                  <dd>{value}</dd>
                </div>
              ))}
            </dl>
            <p className="small muted">{groups[kind].note}</p>
          </section>
        ))}
      </div>
      {editing && allowed(editing) && <Edit limits={l} kind={editing} close={() => edit(undefined)} />}
    </>
  )
}
export function CurrentLimits({ data }: { data: Snapshot }) {
  const query = useQueryPath<Limits>(endpoint)
  return (
    <section className="stack">
      <header className="between">
        <h2>当前限额</h2>
        <span className="small muted">全局 · 不随用量筛选变化</span>
      </header>
      {query.isError ? (
        <ErrorState error={query.error} retry={query.refetch} />
      ) : query.data ? (
        <Current data={data} limits={query.data} />
      ) : (
        <Loading />
      )}
    </section>
  )
}
