import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { Empty } from '../../ui'
import { agent, stamp, ms, pct, describe, Metrics, Choices, Toggle, Reload, Wait, useControl } from './common'
import { sources, stages, failures, outcomes, delivery } from './labels'
import css from './analytics.module.css'

const path = agent + 'metrics?days='
const categories: Record<string, string[]> = {
  模型调用: ['gpt_call', 'gpt', 'qwen', 'deepseek'],
  会话排队: ['queue'],
  数据库写锁等待: ['sqlite_wait'],
  数据库写事务: ['sqlite_tx'],
  工具执行: ['tool'],
  'QQ 投递': ['send'],
}
type Rank = 'p50' | 'p95' | 'p99'
type Sample = {
  source: string
  stage: string
  count: number
  failures: number
  input?: number
  output?: number
  first?: number
  slow?: number
} & Record<Rank, number | null>
type Info = {
  requests: number
  samples: Sample[]
  runtime: { engine?: string; cpu?: number; rss?: number }
  gpt_health: {
    success_rate?: number
    successes: number
    requests: number
    connect_retries: number
    first_ms_p95?: number
    latest_error?: string
    latest_error_at: number
    by_source: { source: string; requests: number; successes: number; failures: number }[]
  }
  limits: { warn: number; limit: number; per_run: number }
  team: { enabled: boolean; limit: number }
  autonomous: { enabled: boolean; revision: number }
  execution: {
    plans: number
    workflow_tools: number
    checks: number
    replans: number
    deliveries: Record<string, number>
    feedback: Record<string, number>
    active_pdf_requests: number
    active_pdf_corrections: number
  }
  batches: { completed: number; attempts: number; items: number; combined: number }
  foreground: {
    turns: number
    requests: number
    recent: {
      at: number
      requests: number
      steps: { seq: number; name: string; status: string; ms: number }[]
    }[]
  }
}
function Latency({ samples }: { samples: Sample[] }) {
  const [source, setSource] = useState('')
  const [rank, setRank] = useState<Rank>('p95')
  const available = samples.filter((x) => Object.values(categories).some((keys) => keys.includes(x.stage)))
  const series = Object.entries(categories).map(([name, keys]) => {
    const entries = available.filter(
      (x) => keys.includes(x.stage) && (!source || source === x.source) && x[rank] != null,
    )
    const rows = entries.filter(
      (x) => x.stage !== 'gpt' || !entries.some((y) => y.source === x.source && y.stage === 'gpt_call'),
    )
    return { name, row: rows.sort((a, b) => (b[rank] ?? 0) - (a[rank] ?? 0) || b.count - a.count)[0] }
  })
  const peak = Math.max(0.1, ...series.map(({ row }) => row?.[rank] ?? 0))
  return (
    <section className="panel stack">
      <div className="between">
        <h2>关键环节耗时对比</h2>
        <div className="row">
          <select value={source} aria-label="对比来源" onChange={(e) => setSource(e.target.value)}>
            <option value="">全部来源</option>
            {[...new Set(available.map((s) => s.source))].map((k) => (
              <option key={k} value={k}>
                {sources[k] || k}
              </option>
            ))}
          </select>
          <Choices<Rank>
            label="耗时分位"
            items={[
              ['p50', 'P50'],
              ['p95', 'P95'],
              ['p99', 'P99'],
            ]}
            value={rank}
            change={setRank}
          />
        </div>
      </div>
      <p className="small muted">
        每个环节展示所选分位耗时最高的一组，条长相对本次峰值。各环节可能重叠，耗时不能直接相加。
      </p>
      {series.map(({ name, row: r }) => (
        <div className={css.bar} key={name}>
          <span>{name}</span>
          {r ? (
            <progress aria-label={name + ' ' + rank.toUpperCase()} max={peak} value={r[rank] ?? 0} />
          ) : (
            <span />
          )}
          <b>{ms(r?.[rank])}</b>
          {r && (
            <small className="muted">
              {sources[r.source] || r.source} · {stages[r.stage] || r.stage} · {r.count} 次 · 失败{' '}
              {r.failures} 次{r.slow != null ? ' · ≥100 ms ' + r.slow + ' 次' : ''}
            </small>
          )}
        </div>
      ))}
      <p className="small muted">
        {rank.slice(1)}% 的样本耗时不超过所示值。成功且不足 100 ms 的数据库操作按分钟汇总，通常每 15 秒更新。
      </p>
    </section>
  )
}
function Health({ data: d }: { data: Info }) {
  const h = d.gpt_health
  return (
    <section className="panel stack">
      <div className="between">
        <h2>GPT 连接健康</h2>
        <Link to="/system/analytics/network">查看网络健康</Link>
      </div>
      <Metrics
        values={{
          请求成功率: pct(h.success_rate),
          '成功 / 总请求': h.successes + ' / ' + h.requests,
          握手重试: h.connect_retries,
          '首包 P95': ms(h.first_ms_p95),
          运行模式: d.runtime.engine || 'Python',
          CPU: pct(d.runtime.cpu),
          常驻内存: d.runtime.rss == null ? '—' : d.runtime.rss + ' MiB',
        }}
      />
      {h.latest_error && (
        <p className="warn-text">
          最近异常 · {failures[h.latest_error] || h.latest_error} · {stamp(h.latest_error_at)}
        </p>
      )}
      <div>
        {h.by_source.map((r) => (
          <div className="field-row" key={r.source}>
            <b>{sources[r.source] || r.source}</b>
            <span>
              请求 {r.requests} · 成功 {r.successes} · 失败 {r.failures}
            </span>
          </div>
        ))}
      </div>
      <Link to="/system/analytics">群聊记忆与分流数据</Link>
    </section>
  )
}
const states: Record<string, string> = {
  ok: '成功',
  pending: '待确认',
  blocked: '已拦截',
  denied: '未授权',
  failed: '失败',
  error: '异常',
  timeout: '超时',
  cancelled: '已取消',
  invalid: '无效',
  skipped: '已跳过',
}
function Usage({ data: d }: { data: Info }) {
  const { disabled, save } = useControl(path)
  const { foreground: f, autonomous: a, limits: l, team: t } = d
  function number(label: string, key: string, value: number, min: number, max: number) {
    return (
      <label className="field">
        {label}
        <input
          type="number"
          name={key}
          defaultValue={value}
          min={min}
          max={max}
          disabled={disabled}
          required
        />
      </label>
    )
  }
  return (
    <>
      <section className="panel stack">
        <h2>主人私聊 · GPT 自主模式</h2>
        <Toggle
          label="启用 v5.3 自主模式"
          checked={a.enabled}
          disabled={disabled}
          hint="仅主人私聊中，允许 GPT 自主选择已授权工具。每条消息最多请求 12 次，包含工具内请求、重试和最终回答。"
          onChange={(enabled) =>
            void save(
              agent + 'autonomous',
              { enabled, revision: a.revision },
              '自主模式已更新。',
              enabled ? '允许 GPT 在主人私聊中自行选择已授权工具？' : '关闭自主模式？',
            )
          }
        />
        <p>
          所选时段共 {f.turns} 条消息，GPT 请求 {f.requests} 次。仅展示工具名称、顺序、状态和耗时。
        </p>
        {f.recent.map((r, i) => (
          <details key={i}>
            <summary>
              {stamp(r.at)} · GPT {r.requests} / 12 次 · 工具 {r.steps.length} 步
            </summary>
            {r.steps.map((s) => (
              <div className="field-row" key={s.seq}>
                {s.seq}. {s.name}
                <span>
                  {states[s.status] || s.status} · {ms(s.ms)}
                </span>
              </div>
            ))}
            {!r.steps.length && <span className="muted">本条消息没有工具记录。</span>}
          </details>
        ))}
      </section>
      <div className={css.grid}>
        <form
          className="panel stack"
          key={JSON.stringify(t)}
          onSubmit={(e) => {
            e.preventDefault()
            const form = new FormData(e.currentTarget)
            void save(
              agent + 'team',
              { enabled: form.get('team') === 'on', limit: Number(form.get('team_limit')) },
              '研究设置已保存。',
              '更新复杂研究协作和每轮请求上限？',
            )
          }}
        >
          <h3>复杂研究</h3>
          <label className="field">
            复杂研究协作
            <select name="team" disabled={disabled} defaultValue={t.enabled ? 'on' : 'off'}>
              <option value="on">自动并行</option>
              <option value="off">单模型</option>
            </select>
          </label>
          {number('复杂研究每轮 GPT 请求上限', 'team_limit', t.limit, 1, 12)}
          <button disabled={disabled}>保存研究设置</button>
        </form>
        <form
          className="panel stack"
          key={JSON.stringify(l)}
          onSubmit={(e) => {
            e.preventDefault()
            const values = Object.fromEntries(
              [...new FormData(e.currentTarget)].map(([k, v]) => [k, Number(v)]),
            )
            void save(
              agent + 'config',
              values,
              '额度设置已保存。',
              '确认更新后台 GPT 每日额度和每轮请求上限？',
            )
          }}
        >
          <h3>今日后台请求 {d.requests} 次</h3>
          {number('每日提醒阈值', 'warn', l.warn, 1, 100000)}
          {number('后台请求硬上限（0 表示关闭上限）', 'limit', l.limit, 0, 100000)}
          {number('每轮任务 GPT 请求上限', 'per_run', l.per_run, 1, 12)}
          <button disabled={disabled}>保存额度设置</button>
        </form>
      </div>
    </>
  )
}
export default function Performance({ usage = false }: { usage?: boolean }) {
  const [days, setDays] = useState(7)
  const query = useQueryPath<Info>(path + days)
  const d = query.data
  const x = d?.execution
  const b = d?.batches
  const rows =
    d?.samples.filter((s) => !usage || ['gpt', 'gpt_attempt', 'qwen', 'deepseek'].includes(s.stage)) || []
  return (
    <>
      <div className="between">
        <h2>{usage ? '后台 GPT 用量' : '性能分析'}</h2>
        <Choices
          label="统计时段"
          items={[
            [1, '1 天'],
            [7, '7 天'],
            [30, '30 天'],
          ]}
          value={days}
          change={setDays}
        />
        <Reload query={query} />
      </div>
      {query.isError || !d ? (
        <Wait query={query} />
      ) : (
        <>
          {usage ? (
            <Usage data={d} />
          ) : (
            <>
              <Health data={d} />
              <Latency key={days} samples={d.samples} />
            </>
          )}
          {x && (
            <section className="panel stack">
              <h3>多步任务与 PDF 投递</h3>
              <Metrics
                values={{
                  规划步骤: x.plans,
                  工具步骤: x.workflow_tools,
                  独立复核: x.checks,
                  重新规划: x.replans,
                  '有效 PDF 请求': x.active_pdf_requests,
                  'PDF 调整': x.active_pdf_corrections,
                }}
              />
              <p>
                投递 · {describe(x.deliveries, delivery) || '暂无记录'}　反馈 ·{' '}
                {describe(x.feedback, outcomes) || '暂无评价'}
              </p>
              {b && (
                <p className="small muted">
                  Qwen 重复工作 · 成功 {b.completed} / {b.attempts} 批 · 共 {b.items} 条 · 合批减少{' '}
                  {b.combined} 次辅助请求
                </p>
              )}
            </section>
          )}
          <section className="panel stack">
            <h3>{usage ? '模型请求明细' : '各环节计时'}</h3>
            <p className="muted small">北京时间汇总。未上报的计时与 Token 显示为 —。</p>
            {!rows.length ? (
              <Empty title="暂时没有可用样本" />
            ) : (
              <div className="table-wrap">
                <table>
                  <thead>
                    <tr>
                      {[
                        '来源',
                        '环节',
                        '请求',
                        '失败',
                        ...(usage ? ['输入 Token', '输出 Token', '首包 P95'] : ['P50', 'P95', 'P99']),
                      ].map((k) => (
                        <th key={k}>{k}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {rows.map((r) => (
                      <tr key={r.source + r.stage}>
                        <td>{sources[r.source] || r.source}</td>
                        <td>{stages[r.stage] || r.stage}</td>
                        <td>{r.count}</td>
                        <td>{r.failures}</td>
                        {usage ? (
                          <>
                            <td>{r.input ?? '—'}</td>
                            <td>{r.output ?? '—'}</td>
                            <td>{ms(r.first)}</td>
                          </>
                        ) : (
                          <>
                            <td>{ms(r.p50)}</td>
                            <td>{ms(r.p95)}</td>
                            <td>{ms(r.p99)}</td>
                          </>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </section>
        </>
      )}
    </>
  )
}
