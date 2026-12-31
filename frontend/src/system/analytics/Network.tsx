import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { Badge, Empty } from '../../ui'
import { agent, stamp, ms, ratio, describe, Metrics, Choices, Reload, Wait, useControl } from './common'
import { stability } from './labels'

const path = agent + 'network'
const actions: Record<string, string> = {
  test: '测试连接',
  restart: '重启专线',
  pause: '暂停请求',
  resume: '恢复请求',
}
const warnings: Record<string, string> = {
  test: '向专线提交连接测试？',
  restart: '重启可能中断正在处理的 GPT 请求。确认重启专线？',
  pause: '将暂停私聊、群聊与后台任务的新 GPT 请求。确认暂停？',
  resume: '恢复通过专线提交 GPT 请求？',
}
type Detail = {
  mode: string
  verified: boolean
  healthy: boolean
  paused: boolean
  pending: string
  updated_at: number
  last_error: string
  requests: number
  successes: number
  reused: number
  tcp_ms?: number
  tls_ms?: number
  first_ms?: number
}
type Business = {
  source: string
  total: number
  success: number
  reused: number
  errors: Record<string, number>
  timing: Record<string, { p50: number; p95: number }>
}
function Stability() {
  const [hours, setHours] = useState(24)
  const query = useQueryPath<{ network: Business[] }>(agent + 'stability?hours=' + hours)
  return (
    <section className="panel stack">
      <div className="between">
        <h2>GPT 分业务表现</h2>
        <Choices
          label="业务统计时段"
          items={[
            [24, '近 24 小时'],
            [168, '近 7 天'],
          ]}
          value={hours}
          change={setHours}
        />
        <Reload query={query} />
      </div>
      <span className="small muted">各阶段以 P50 / P95 毫秒展示。复用已有连接时无需重新握手。</span>
      {query.isError || !query.data ? (
        <Wait query={query} />
      ) : !query.data.network.length ? (
        <Empty title="暂无分业务样本" />
      ) : (
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {['来源', '成功 / 请求', '复用', 'TCP', 'TLS', '首包', '完整请求', '异常'].map((k) => (
                  <th key={k}>{k}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {query.data.network.map((r) => (
                <tr key={r.source}>
                  <td>{stability[r.source] || r.source}</td>
                  <td>
                    {r.success} / {r.total}
                  </td>
                  <td>{ratio(r.reused, r.total)}</td>
                  {['tcp_ms', 'tls_ms', 'first_ms', 'total_ms'].map((k) => (
                    <td key={k}>{r.timing[k] ? r.timing[k].p50 + ' / ' + r.timing[k].p95 : '—'}</td>
                  ))}
                  <td>{describe(r.errors, stability) || '—'}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
export default function Network() {
  const { save, disabled } = useControl(path)
  const pending = useQueryClient().getQueryData<Detail>([path])?.pending
  const query = useQueryPath<Detail>(path, { refetchInterval: pending ? 3000 : false })
  const d = query.data
  if (query.isError || !d) return <Wait query={query} />
  const dedicated = d.mode === 'dedicated'
  const stale = !d.updated_at || Date.now() / 1000 - d.updated_at > 600
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <div className="row">
            <h2>GPT 网络健康</h2>
            <Badge tone={d.verified ? 'ok' : 'muted'}>{d.verified ? '来源已核对' : '来源待核对'}</Badge>
            {dedicated && (
              <Badge tone={d.paused || stale ? 'warn' : d.healthy ? 'ok' : 'danger'}>
                {d.paused ? '已暂停' : stale ? '待复检' : d.healthy ? '连接正常' : '连接异常'}
              </Badge>
            )}
          </div>
          <Reload query={query} label="刷新状态" />
        </div>
        <div>
          <strong>{dedicated ? 'GPT 专用线路' : '沿用原有网络'}</strong>
          <p className="muted small">
            {d.updated_at ? '最近检查 ' + stamp(d.updated_at) : '尚无线路检查记录'} ·{' '}
            {dedicated ? '暂停或断线时不会切换至其他出口。' : '服务器启用并核对来源后可管理专线。'}
          </p>
        </div>
        {d.last_error && <p className="warn-text">最近异常 · {d.last_error}</p>}
        {dedicated && d.verified && (
          <div className="row">
            {['test', 'restart', d.paused ? 'resume' : 'pause'].map((action) => (
              <button
                key={action}
                disabled={
                  disabled || (action !== 'pause' && (!!d.pending || (d.paused && action !== 'resume')))
                }
                className={action === 'pause' ? 'danger' : ''}
                onClick={() =>
                  void save(
                    path,
                    { action },
                    '已提交「' + actions[action] + '」，请核对线路状态。',
                    warnings[action],
                  )
                }
              >
                {actions[action]}
              </button>
            ))}
          </div>
        )}
        {d.pending && <p role="status">正在处理 {actions[d.pending]}，每 3 秒自动更新</p>}
      </section>
      <section className="panel stack">
        <div className="between">
          <h2>近 24 小时 GPT 请求</h2>
          <Link to="/system/analytics/performance">查看性能分析</Link>
        </div>
        <Metrics
          values={{
            请求成功率: ratio(d.successes, d.requests),
            '成功 / 总请求': d.successes + ' / ' + d.requests,
            连接复用: d.reused,
            'TCP 建连': ms(d.tcp_ms),
            'TLS 握手': ms(d.tls_ms),
            首包耗时: ms(d.first_ms),
          }}
        />
        <p className="muted small">按独立请求的最终结果计数，握手重试不会重复计入。</p>
      </section>
      <Stability />
    </>
  )
}
