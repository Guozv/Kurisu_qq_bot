import { useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { Empty, ErrorState, Loading } from '../../ui'
import { runtimeReasons } from '../analytics/labels'
import { stamp, workspace } from '../common'
import { CurrentLimits } from './Limits'
import { scopeLabel, StatusBadge, type Snapshot } from './snapshot'
import css from './usage.module.css'

type Totals = {
  calls: number
  failures: number
  fallbacks: number
  retries: number | null
  switches: number | null
  errors: Record<string, number>
  input: number | null
  output: number | null
  p50_ms: number | null
  p95_ms: number | null
  first_p50_ms: number | null
  first_ms: number | null
}
type ByModel = Totals & { provider: string; model: string }
type Usage = {
  total: Totals
  tasks: Record<string, Totals & { providers: ByModel[] }>
  breakdown: ByModel[]
  models: string[]
}
const reasons: Record<string, string> = {
  ...runtimeReasons,
  error: '其他错误',
  blocked: '请求被阻止',
  connection_error: '连接异常',
  auth_error: '授权错误',
  provider: '提供方异常',
  upstream_error: '上游异常',
  not_found: '目标不存在',
  empty_response: '响应为空',
  invalid_response: '响应格式错误',
  invalid_json: 'JSON 解析失败',
  invalid_model: '型号无效',
  invalid_message: '消息无效',
  invalid_request: '请求无效',
  invalid_image: '图片无效',
  invalid_tool: '工具无效',
  invalid_tool_call: '工具调用无效',
  tool_call_missing: '缺少工具调用',
  response_too_large: '响应超限',
  input_limit: '输入超限',
  image_limit: '图片超限',
  revoked: '授权撤销',
  not_configured: '尚未配置',
  qoder_daily_limit: 'Qoder 每日限额',
  qoder_hourly_limit: 'Qoder 小时限额',
  qoder_busy: 'Qoder 并发已满',
  qoder_disabled: 'Qoder 请求已停用',
  qoder_unavailable: 'Qoder 暂不可用',
}
const amount = (n: number | null) => (n == null ? '—' : n.toLocaleString('zh-CN'))
const ms = (n: number | null) => (n == null ? '—' : amount(n) + ' ms')
const latency = (p50: number | null, p95: number | null) => amount(p50) + ' / ' + amount(p95)
const route = (scope: string, task: string) => '/system/models?' + new URLSearchParams({ scope, task })

function Health({ data }: { data: Snapshot }) {
  const abnormal = (status: string) => ['unavailable', 'limited', 'unconfigured'].includes(status)
  const problems = data.providers.filter(
    (p) => abnormal(p.status) || data.tasks.some((t) => t.provider === p.id && abnormal(t.status)),
  )
  return (
    <details className="panel" open={problems.length > 0}>
      <summary>健康诊断 · {problems.length} 个提供方需检查</summary>
      <div className="stack">
        {data.providers.map((p) => {
          const tasks = data.tasks.filter(
            (t) =>
              t.provider === p.id && t.status !== 'disabled' && (abnormal(p.status) || abnormal(t.status)),
          )
          return (
            <div key={p.id} className={css.health}>
              <div className="row">
                <strong>{p.name}</strong>
                <StatusBadge value={p.status} />
              </div>
              <div>
                <p>{p.detail}</p>
                {!!p.at && <p className="small subtle">目录记录于 {stamp(p.at)}</p>}
              </div>
              {!!tasks.length && problems.includes(p) && (
                <details>
                  <summary>相关任务 {tasks.length} 项</summary>
                  <div className="row">
                    {tasks.map((t) => (
                      <Link key={t.id} to={route(data.scope, t.id)} title={t.reason}>
                        {t.name}
                      </Link>
                    ))}
                  </div>
                </details>
              )}
            </div>
          )
        })}
        <div className="row small">
          <Link to="/system/models/providers">查看目录与能力检测 ↗</Link>
          <Link to="/system/analytics/network">GPT 网络诊断 ↗</Link>
          <Link to="/system/analytics">运行监控 ↗</Link>
        </div>
      </div>
    </details>
  )
}
function Numbers({ stats: s }: { stats: Totals }) {
  return (
    <>
      <td data-label="请求">{amount(s.calls)}</td>
      <td data-label="失败" className={s.failures ? 'danger-text' : ''}>
        {amount(s.failures)}
      </td>
      <td data-label="回退">{amount(s.fallbacks)}</td>
      <td data-label="重试 / 换型">
        {amount(s.retries)} / {amount(s.switches)}
      </td>
      <td data-label="输入 / 输出 Token">
        {amount(s.input)} / {amount(s.output)}
      </td>
      <td data-label="总耗时 P50 / P95（ms）">{latency(s.p50_ms, s.p95_ms)}</td>
      <td data-label="首段 P50 / P95（ms）">{latency(s.first_p50_ms, s.first_ms)}</td>
    </>
  )
}
function Results({ data, result }: { data: Snapshot; result: Usage }) {
  const [models, showModels] = useState(false)
  const { total: t } = result
  const title = (p: string) => data.providers.find((row) => row.id === p)?.name || p || '未知提供方'
  const modelLabel = (row: ByModel) => title(row.provider) + ' · ' + (row.model || '未记录型号')
  if (!t.calls) return <Empty title="所选范围暂无调用记录" />
  const rows: { key: string; label: ReactNode; stats: Totals }[] = models
    ? result.breakdown.map((r) => ({ key: r.provider + '|' + r.model, label: modelLabel(r), stats: r }))
    : Object.entries(result.tasks).map(([id, stats]) => ({
        key: id,
        label: (
          <>
            <Link to={route(data.scope, id)}>{data.tasks.find((t) => t.id === id)?.name || id} ↗</Link>
            {stats.providers.length === 1 ? (
              <p className="small muted">{modelLabel(stats.providers[0])}</p>
            ) : (
              stats.providers.length > 1 && (
                <details className="small muted">
                  <summary>{stats.providers.length} 个型号</summary>
                  {stats.providers.map((r) => (
                    <p key={r.provider + '|' + r.model}>
                      {modelLabel(r)} · {r.calls} 次 · 失败 {r.failures}
                    </p>
                  ))}
                </details>
              )
            )}
          </>
        ),
        stats,
      }))
  return (
    <>
      <dl className={css.totals}>
        {[
          ['实际请求', amount(t.calls)],
          ['失败 / 回退', amount(t.failures) + ' / ' + amount(t.fallbacks)],
          ['输入 / 输出 Token', amount(t.input) + ' / ' + amount(t.output)],
          ['总耗时 P95', ms(t.p95_ms)],
          ['首段 P95', ms(t.first_ms)],
        ].map(([label, value]) => (
          <div key={label}>
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      <div className="between small muted">
        <span>
          重试 {amount(t.retries)} 次 · 换型 {amount(t.switches)} 次
        </span>
        {Object.keys(t.errors || {}).length > 0 && (
          <details>
            <summary>错误类型 · {amount(t.failures)} 次</summary>
            <dl className={css.stats}>
              {Object.entries(t.errors)
                .sort(([, a], [, b]) => b - a)
                .map(([key, n]) => (
                  <div className="between" key={key}>
                    <dt>{reasons[key] || key}</dt>
                    <dd>{amount(n)} 次</dd>
                  </div>
                ))}
            </dl>
          </details>
        )}
      </div>
      <div className="row" role="group" aria-label="用量分组">
        <button aria-pressed={!models} onClick={() => showModels(false)}>
          按任务
        </button>
        <button aria-pressed={models} onClick={() => showModels(true)}>
          按提供方与型号
        </button>
      </div>
      <table className={css.report} aria-label="模型调用明细">
        <thead>
          <tr>
            {[
              models ? '提供方与型号' : '任务 / 实际型号',
              '请求',
              '失败',
              '回退',
              '重试 / 换型',
              '输入 / 输出 Token',
              '总耗时 P50 / P95（ms）',
              '首段 P50 / P95（ms）',
            ].map((name) => (
              <th key={name}>{name}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows
            .sort((a, b) => b.stats.calls - a.stats.calls)
            .map((r) => (
              <tr key={r.key}>
                <td>{r.label}</td>
                <Numbers stats={r.stats} />
              </tr>
            ))}
        </tbody>
      </table>
      <p className="small subtle">
        重试计入请求总数。换型、重试、Token 和首段耗时仅汇总已记录的数据，缺失项显示为“—”。
      </p>
    </>
  )
}
export function UsageDashboard({ data }: { data: Snapshot }) {
  const [params, navigate] = useSearchParams()
  const task = params.get('task') || ''
  const provider = params.get('provider') || ''
  const model = params.get('model') || ''
  const days = String(data.days)
  const args = new URLSearchParams({ days, scope: data.scope, task, model, provider })
  const query = useQueryPath<Usage>(workspace + 'models/usage?' + args)
  const update = (name: string, value: string) => {
    const next = new URLSearchParams(params)
    if (value) next.set(name, value)
    else next.delete(name)
    if (name === 'scope') next.delete('task')
    if (name === 'provider') next.delete('model')
    navigate(next, { replace: true })
  }
  const models = Array.from(new Set([model, ...(query.data?.models || [])].filter(Boolean)))
  return (
    <div className="stack">
      <section className="panel stack">
        <header className="between">
          <div className="row">
            <h2>模型调用</h2>
            <span className="small muted">北京时间自然日</span>
          </div>
          <div className="row" role="group" aria-label="统计时间">
            {[1, 7, 30].map((n) => (
              <button key={n} aria-pressed={data.days === n} onClick={() => update('days', String(n))}>
                {n === 1 ? '今天' : '近 ' + n + ' 天'}
              </button>
            ))}
          </div>
        </header>
        <div className={css.filters}>
          <select aria-label="用量范围" value={data.scope} onChange={(e) => update('scope', e.target.value)}>
            {data.scopes.map((s) => (
              <option key={s.id} value={s.id}>
                {s.kind === 'global' ? '全部范围' : scopeLabel(s)}
              </option>
            ))}
          </select>
          <select aria-label="用量任务" value={task} onChange={(e) => update('task', e.target.value)}>
            <option value="">全部任务</option>
            {task && !data.tasks.some((t) => t.id === task) && <option value={task}>{task}</option>}
            {data.tasks.map((t) => (
              <option key={t.id} value={t.id}>
                {t.module} · {t.name}
              </option>
            ))}
          </select>
          <select
            aria-label="用量提供方"
            value={provider}
            onChange={(e) => update('provider', e.target.value)}
          >
            <option value="">全部提供方</option>
            {provider && !data.providers.some((p) => p.id === provider) && (
              <option value={provider}>{provider}</option>
            )}
            {data.providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.name}
              </option>
            ))}
          </select>
          <select aria-label="用量型号" value={model} onChange={(e) => update('model', e.target.value)}>
            <option value="">全部型号</option>
            {models.map((id) => (
              <option key={id} value={id}>
                {id}
              </option>
            ))}
          </select>
        </div>
        <div className="between small">
          <Link to="/system/analytics/usage">后台 GPT 与研究用量 ↗</Link>
          {(task || provider || model || data.scope !== 'global') && (
            <button className="quiet" onClick={() => navigate({ days }, { replace: true })}>
              清空筛选
            </button>
          )}
        </div>
        {query.isError ? (
          <ErrorState error={query.error} retry={query.refetch} />
        ) : query.data ? (
          <Results data={data} result={query.data} />
        ) : (
          <Loading />
        )}
      </section>
      <CurrentLimits data={data} />
      <Health data={data} />
    </div>
  )
}
