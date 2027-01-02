import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ArrowUpRight } from 'lucide-react'
import { Badge, Empty } from '../../ui'
import { stamp } from '../common'
import { capability, StatusBadge, type Snapshot } from './snapshot'
import { ProviderActions, QoderLimits } from './ProviderActions'
import css from './models.module.css'

const amount = (value: number | null) => value?.toLocaleString('zh-CN') ?? '—'

export function Providers({ data }: { data: Snapshot }) {
  const { providers } = data
  const [search, setSearch] = useState('')
  const query = search.trim().toLowerCase()
  const matches = (v: string) => v.toLowerCase().includes(query)
  const visible = providers.flatMap((p) => {
    if (!query || matches(p.id) || matches(p.name)) return [p]
    const models = p.models.filter((m) => matches(m.id) || matches(m.name))
    return models.length || matches(p.selected) ? [{ ...p, models }] : []
  })
  if (!providers.length) return <Empty title="暂无提供方" />
  return (
    <div className="stack">
      <div className="between">
        <span className="small muted" role="status">
          {visible.length} 个提供方 · {visible.reduce((n, p) => n + p.models.length, 0)} 个型号
        </span>
        <input
          type="search"
          aria-label="搜索提供方或型号"
          placeholder="搜索提供方或型号"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
      </div>
      {!visible.length && <Empty title="没有匹配的提供方或型号" />}
      <div className={css.providers}>
        {visible.map((p) => (
          <section className="panel stack" key={p.id} aria-label={p.name}>
            <header className="between">
              <h2>{p.name}</h2>
              <StatusBadge value={p.status} />
            </header>
            <ProviderActions data={data} provider={p} />
            {p.detail && <p className="small muted">{p.detail}</p>}
            {p.selected && !p.models.some((m) => m.id === p.selected) && (
              <p className="small">
                当前型号　<code>{p.selected}</code>
              </p>
            )}
            {p.models.length > 0 && (
              <ul className={css.catalog}>
                {p.models.map((m) => (
                  <li key={m.id}>
                    <div className="row">
                      <h3>{m.name || m.id}</h3>
                      {m.id === p.selected && <Badge tone="accent">当前型号</Badge>}
                    </div>
                    {m.name && m.name !== m.id && <code className="small muted">{m.id}</code>}
                    <div className="row small muted">
                      {m.context_length != null && <span>上下文 {amount(m.context_length)} Token</span>}
                      {m.vision != null && (
                        <span>{m.vision ? '目录声明支持视觉' : '目录未声明视觉能力'}</span>
                      )}
                      {m.credit_multiplier != null && <span>积分倍率 {m.credit_multiplier}×</span>}
                    </div>
                    {!!m.failed?.length && (
                      <div className="small warn-text">未通过 · {m.failed.map(capability).join('、')}</div>
                    )}
                    {m.verified.length > 0 && (
                      <div className="small success-text">
                        已验证 · {m.verified.map(capability).join('、')}
                      </div>
                    )}
                  </li>
                ))}
              </ul>
            )}
            {!!p.at && <p className="small subtle">记录于 {stamp(p.at)}</p>}
          </section>
        ))}
      </div>
    </div>
  )
}

export function Usage({ data }: { data: Snapshot }) {
  const [params, navigate] = useSearchParams()
  const recorded = data.tasks.some((t) => t.usage)
  return (
    <div className="stack">
      <section className="panel stack">
        <header className="between">
          <h2>任务用量</h2>
          <Link className="row small" to="/system/analytics/usage">
            查看模型用量 <ArrowUpRight size={14} />
          </Link>
        </header>
        {recorded ? (
          <>
            <div className="row" role="group" aria-label="统计时间">
              {[1, 7, 30].map((n) => (
                <button
                  key={n}
                  aria-pressed={data.days === n}
                  onClick={() => {
                    const next = new URLSearchParams(params)
                    next.set('days', String(n))
                    navigate(next)
                  }}
                >
                  {n === 1 ? '今天' : '近 ' + n + ' 天'}
                </button>
              ))}
            </div>
            <div className="table-wrap">
              <table aria-label="任务用量" className={css.usage}>
                <thead>
                  <tr>
                    {['任务', '调用', '失败', '回退', '输入 Token', '输出 Token', 'P95 耗时'].map((name) => (
                      <th key={name}>{name}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {data.tasks.map(
                    ({ id, name, usage: u }) =>
                      u && (
                        <tr key={id}>
                          <td>{name}</td>
                          <td>{amount(u.calls)}</td>
                          <td>{amount(u.failures)}</td>
                          <td>{amount(u.fallbacks)}</td>
                          <td>{amount(u.input)}</td>
                          <td>{amount(u.output)}</td>
                          <td>{u.p95_ms === null ? '—' : amount(u.p95_ms) + ' ms'}</td>
                        </tr>
                      ),
                  )}
                </tbody>
              </table>
            </div>
          </>
        ) : (
          <p className="muted">暂无按任务统计的用量，可在运行监控查看现有记录。</p>
        )}
      </section>
      <section className="panel">
        <div className="between">
          <h2>当前限额</h2>
          <QoderLimits data={data} />
        </div>
        {data.limits.length === 0 && <Empty title="暂无限额信息" />}
        {data.limits.map((l) => (
          <div className="field-row" key={l.id}>
            <div className={css.limit}>
              <h3>{l.name}</h3>
              <p className="small muted">{l.detail}</p>
            </div>
            <strong>
              {amount(l.value)}
              {l.value != null && ' ' + l.unit}
            </strong>
            {/^\/[a-z]/.test(l.href) && (
              <Link className="small" to={l.href} aria-label={'查看' + l.name}>
                查看 ↗
              </Link>
            )}
          </div>
        ))}
      </section>
    </div>
  )
}
