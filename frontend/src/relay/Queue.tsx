import { Link } from 'react-router-dom'
import { Compression } from './Compression'
import { Badge, Empty, ErrorState, Loading } from '../ui'
import { useQueryPath } from '../api'
import {
  canRetry,
  Choice,
  Jobs,
  Metrics,
  modelLabel,
  origins,
  queryPath,
  reviewLabels,
  stages,
  stamp,
  Status,
  statuses,
  useRelay,
} from './shared'
import type { Fields, Queue, QueueJob } from './types'
import css from './relay.module.css'

const rate = (v: number) => Number((v || 0).toFixed(1))
const duration = (v: number) => (v >= 60 ? rate(v / 60) + ' 分钟' : rate(v) + ' 秒')
const eta = (v?: number) => (v == null ? '待估算' : duration(v))
const tiers: Fields = { '0': 'P0 人工优先', '1': 'P1 实时素材', '2': 'P2 自动重试', '3': 'P3 历史素材' }
const errorLabels: Fields = {
  bad_request: '请求参数错误（HTTP 400）',
  request_too_large: '请求超限（HTTP 413）',
  invalid_fields: '返回字段、ID 或结构错误',
  invalid_json: 'JSON 解析失败',
  connect_failed: '连接失败',
  truncated: '模型输出截断',
  generation_timeout: '生成超时',
}
const waiting = [
  'pending_intake',
  'pending_context',
  'pending_outbound',
  'pending_delivery',
  'waiting_quota',
  'waiting_intake_quota',
  'waiting_outbound_quota',
  'waiting_delivery_quota',
  'waiting_vision',
]
function Task({ task: j }: { task: QueueJob }) {
  const { data, group, act, writable } = useRelay()
  const now = Date.now() / 1000
  const running = (j.lease_until || 0) > now
  const queued = waiting.includes(j.status) || j.retry_scheduled
  const scoring =
    ['intake', 'outbound', 'context'].includes(j.stage) && (queued || j.status === 'model_unavailable')
  const rule = data.rules.find((r) => r.id === j.rule_id)
  const op = (action: string, confirm?: string) => act('queue_action', { id: j.id, op: action }, confirm)
  return (
    <div className="field-row">
      <div className={css.job}>
        <div className="row">
          <Badge tone={j.priority_tier === 0 ? 'accent' : 'muted'}>P{j.priority_tier}</Badge>
          <strong>
            {group(j.gid)} · {modelLabel(j.model)} {stages[j.stage]}
          </strong>
          {j.display_category && <Badge>{j.display_category}</Badge>}
          {j.review_status && (
            <Badge tone={j.review_status === 'pending' ? 'warn' : 'muted'}>
              {reviewLabels[j.review_status]}
            </Badge>
          )}
          {(!j.review_status || !['category_mismatch', 'review_pending', 'skipped'].includes(j.status)) && (
            <Status value={j.paused ? 'paused' : j.status} />
          )}
          {running && <Badge>处理中</Badge>}
          {!!j.manual_boost && <Badge tone="accent">置顶</Badge>}
          {!!j.excluded && <Badge tone="warn">已排除</Badge>}
          {j.retry_scheduled && <Badge>Qwen 自动重试</Badge>}
          {queued && j.review_only && <Badge>仅供审阅</Badge>}
          {queued && !j.review_only && j.near_deadline && <Badge tone="warn">1 小时内截止</Badge>}
        </div>
        <div className="small muted">
          {[
            rule?.name,
            origins[j.source_kind] || j.source_kind,
            stamp(j.updated_at),
            '失败 ' + j.attempts + ' 次',
            scoring && j.batch_limit ? '拆批后每批 ' + j.batch_limit + ' 件' : '',
            queued && !running && j.next_attempt_at && (j.retry_scheduled || j.next_attempt_at > now)
              ? (j.paused ? '原计划 ' : '下次尝试 ') + stamp(j.next_attempt_at)
              : '',
            queued && j.auto_deadline ? '自动投递截止 ' + stamp(j.auto_deadline) : '',
            j.expires_at ? '素材到期 ' + stamp(j.expires_at) : '',
          ]
            .filter(Boolean)
            .join(' · ')}
        </div>
        {(j.review_reason || j.skip_reason) && <span>{j.review_reason || j.skip_reason}</span>}
        {(j.error || j.last_error_code) && (
          <span className="warn-text">
            {[
              j.last_error_code && (errorLabels[j.last_error_code] || j.last_error_code),
              j.error !== j.skip_reason && j.error,
            ]
              .filter(Boolean)
              .join(' ')}
          </span>
        )}
        {j.status === 'delivery_uncertain' && <span className="warn-text">请先核实目标群，禁止重发。</span>}
      </div>
      <div className="row">
        {queued && !j.paused && !running && !j.manual_boost && (
          <button
            disabled={!writable}
            onClick={() => void act('queue_control', { op: 'prioritize_job', id: j.id })}
          >
            优先处理
          </button>
        )}
        {scoring && (
          <button disabled={!writable} onClick={() => void op(j.paused ? 'resume' : 'pause')}>
            {j.paused ? '恢复' : '暂停'}
          </button>
        )}
        {canRetry(j) && !(j.stage === 'delivery' && j.review_status) && (
          <button
            disabled={!writable}
            onClick={() =>
              void op(
                'retry',
                j.stage === 'delivery' ? '重新投递给明确失败的目标群？' : '重新排队处理此任务？',
              )
            }
          >
            重试
          </button>
        )}
        {j.status === 'partial_sent' && <Link to="/relay/review">按群重试</Link>}
        {(queued || scoring || j.status === 'in_outbox') && (
          <button
            className="danger"
            disabled={!writable}
            onClick={() => void op('cancel', '取消任务、关联候选及待发送记录？取消后不能直接重试。')}
          >
            取消
          </button>
        )}
      </div>
    </div>
  )
}

function Monitor({ queue: q }: { queue: Queue }) {
  const { group, act, writable } = useRelay()
  const {
    workers: { intake: i, outbound: o, history_paused },
    metrics: m,
    qwen,
  } = q
  function control(op: string, label: string, confirm?: string) {
    return (
      <button disabled={!writable} onClick={() => void act('queue_control', { op }, confirm)}>
        {label}
      </button>
    )
  }
  const toggle = (stage: string, name: string, paused: boolean) =>
    control(
      (paused ? 'resume_' : 'pause_') + stage,
      (paused ? '恢复' : '暂停') + name,
      paused ? '恢复' + name + '任务处理？' : undefined,
    )
  return (
    <>
      {q.alerts.map((a, k) => (
        <div className="notice" role="alert" key={k}>
          <Badge tone={a.level === 'error' ? 'danger' : 'warn'}>{a.code || '提醒'}</Badge> {a.message}
        </div>
      ))}
      {qwen.since ? (
        <p className="warn-text">
          Qwen 自 {stamp(qwen.since)} 离线，初评、复评共用退避时间。下次尝试 {stamp(qwen.until)} {qwen.error}
        </p>
      ) : qwen.recovered_at ? (
        <p>Qwen 于 {stamp(qwen.recovered_at)} 恢复连接</p>
      ) : null}
      <div className={css.grid}>
        <div className="panel stack">
          <div className="between">
            <h3>{modelLabel(i.model)} · 入库初评</h3>
            <Status value={i.state} />
            {toggle('intake', '初评', i.paused)}
          </div>
          <Metrics
            items={{
              '素材 / 预览图': i.current_batch_items + ' / ' + i.current_batch_images,
              本批耗时: duration(i.elapsed_seconds),
              '实时 / 重试 / 历史': [i.live_waiting, i.retry_waiting, i.history_waiting].join(' / '),
              每分钟处理: rate(i.rate_per_min),
              预计耗时: eta(i.eta_seconds),
            }}
          />
          {i.last_error && <p className="warn-text">{i.last_error}</p>}
        </div>
        <div className="panel stack">
          <div className="between">
            <h3>{modelLabel(o.model)} · 出库复评</h3>
            <Status value={o.state} />
            {toggle('outbound', '复评', o.paused)}
          </div>
          <Metrics
            items={{
              等待复评: o.waiting,
              'GPT 小时额度': o.hourly_used + ' / ' + o.hourly_limit,
              'GPT 今日额度': o.daily_used + ' / ' + o.daily_limit,
              平均耗时: duration(o.avg_seconds),
              额度恢复: stamp(o.recover_at),
            }}
          />
          {o.last_error && <p className="warn-text">{o.last_error}</p>}
        </div>
      </div>
      <div className="between">
        <div className="row">
          {toggle('history', '历史', history_paused)}
          {control('probe_models', '重新探测', '提交模型连接探测？')}
          {control('retry_failed', '重试失败任务', '将失败任务重新加入自动重试队列？')}
          {control(
            'clean_redundant_history',
            '清理冗余历史任务',
            '仅清理自动迁移产生的已评分素材冗余初评任务，保留素材和评分。确认继续？',
          )}
        </div>
        <span className="small muted">每 5 秒刷新</span>
      </div>
      <details className="panel">
        <summary>性能指标与来源群分布</summary>
        <Metrics
          items={{
            '新增/分钟': rate(m.new_items_per_min),
            '初评/分钟': rate(m.intake_per_min),
            '复评/分钟': rate(m.outbound_per_min),
            平均批耗时: rate(m.avg_batch_ms) + ' ms',
            'P50 / P95': rate(m.p50_ms) + ' / ' + rate(m.p95_ms) + ' ms',
            最长实时等待: duration(m.oldest_live_wait_seconds),
            超时率: rate(m.timeout_rate) + '%',
            'JSON 解析失败率': rate(m.invalid_json_rate) + '%',
            缓存命中率: rate(m.cache_hit_rate) + '%',
            今日请求: m.daily_requests,
            当前批大小: m.current_batch_size,
            近期失败率: rate(m.recent_failure_rate) + '%',
            预计清空: eta(m.eta_seconds),
          }}
        />
        <div className="table-wrap">
          <table>
            <thead>
              <tr>
                {['来源群', '新增', '待初评', '待复评', '待发送', '失败', '实时 / 重试 / 历史'].map((h) => (
                  <th key={h}>{h}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {q.by_source.map((r) => (
                <tr key={r.gid}>
                  <td>{group(r.gid)}</td>
                  <td>{r.new_items}</td>
                  <td>{r.pending_intake}</td>
                  <td>{r.pending_outbound}</td>
                  <td>{r.pending_delivery}</td>
                  <td>{r.failed}</td>
                  <td>{[r.live_waiting, r.retry_waiting, r.history_waiting].join(' / ')}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p>
          人工任务优先。Qwen 单件失败后依次等待 1、5、15、30、60 分钟，之后每小时重试。素材保留最多 72 小时。
        </p>
      </details>
    </>
  )
}

export function QueuePanel({ filters, change }: { filters: Fields; change: (v: Fields) => void }) {
  const { data, group, pending } = useRelay()
  const query = useQueryPath<Queue>(queryPath('queue', { limit: '60', ...filters }), {
    refetchInterval: pending ? false : 5000,
  })
  const q = query.data
  const gids = new Set([
    ...data.sources.map((s) => s.gid),
    ...(data.queue?.by_source || []).map((s) => s.gid),
    ...(q?.by_source || []).map((s) => s.gid),
  ])
  const choice = (key: string, label: string, options: Fields) => (
    <Choice
      label={label}
      value={filters[key] || ''}
      options={{ '': '全部' + label, ...options }}
      change={(v) => change({ ...filters, [key]: v })}
    />
  )
  return (
    <>
      {q && <Monitor queue={q} />}
      <div className="toolbar">
        {choice('gid', '来源群', Object.fromEntries([...gids].map((gid) => [gid, group(gid)])))}
        {choice('status', '状态', statuses)}
        {choice('tier', '优先级', tiers)}
        <button onClick={() => change({})}>重置</button>
        <span className="muted small">显示前 {q?.items.length || 0} 条任务</span>
      </div>
      {query.isError ? (
        <ErrorState error={query.error} retry={() => void query.refetch()} />
      ) : !q ? (
        <Loading />
      ) : (
        <section className="panel">
          <div className="row">
            {Object.entries(q.counts).map(([k, n]) => (
              <Badge key={k}>
                {statuses[k] || k} {n}
              </Badge>
            ))}
          </div>
          {q.items.map((j) => (
            <Task key={j.id} task={j} />
          ))}
          {!q.items.length && <Empty title="暂无匹配的队列任务" />}
        </section>
      )}
    </>
  )
}
export function Deliveries({ limit = 100 }: { limit?: number }) {
  const { data, group } = useRelay()
  return (
    <section className="panel">
      <div className="between">
        <h3>投递记录</h3>
        {limit < 100 && <Link to="/relay/deliveries">全部记录</Link>}
      </div>
      {data.deliveries.slice(0, limit).map((d) => (
        <div key={d.id} className="field-row">
          <div>
            <strong>
              {group(d.gid)} → {group(d.target)}
            </strong>
            <span className="muted small">
              　{stamp(d.at)} · {d.count} 条
            </span>
            {d.error && <p className="warn-text">{d.error}</p>}
          </div>
          <Status value={d.status} />
        </div>
      ))}
      {!data.deliveries.length && <Empty title="暂无投递记录" />}
    </section>
  )
}
export function Overview() {
  const { data } = useRelay()
  const { stats: s, funnel: f, quota: q, blind } = data
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h3>今日处理概览</h3>
          <Link to="/relay/decisions">查看跳过原因</Link>
        </div>
        <Metrics
          items={{
            今日采集: s.today_collected,
            待预检: s.prescreen_pending ?? 0,
            预检等待中: s.prescreen_waiting ?? '未上报',
            预检最长等待:
              s.prescreen_pending && s.prescreen_oldest_seconds != null
                ? s.prescreen_oldest_seconds + ' 秒'
                : '—',
            预检媒体失败: s.prescreen_media_failed ?? '未上报',
            预检模型失败: s.prescreen_model_failed ?? '未上报',
            '单图超限 · 停止重试': s.prescreen_oversized ?? '未上报',
            纯表情未入库: s.prescreen_dropped ?? 0,
            实时初评: f.intake_completed,
            初评通过: f.intake_passed,
            通过率: f.intake_completed ? f.intake_pass_rate + '%' : '—',
            复评完成: f.outbound_completed,
            待复评: f.pending_outbound,
            待人工审核: f.pending_manual,
            今日发送: s.today_sent,
            今日跳过: s.today_skipped,
            预筛跳过: s.prefiltered,
            'GPT 请求': q.gpt.requests + ' / ' + q.gpt.daily_limit,
            'Qwen 探测': data.probe.available ? '可用' : '未通过或待测',
          }}
        />
        <div className="row">
          {Object.entries(f.job_counts).map(([k, n]) => (
            <Badge key={k}>
              {statuses[k] || k} {n}
            </Badge>
          ))}
        </div>
        {f.skip_reasons.map((r) => (
          <span key={r.reason}>
            {r.reason} · {r.count}
          </span>
        ))}
        <p className="muted">
          {f.origins
            .map((r) =>
              [origins[r.origin] || r.origin, stages[r.stage], r.items + ' 件', '复用 ' + r.cached].join(' '),
            )
            .join(' · ')}
        </p>
      </section>
      {data.compression && <Compression settings={data.compression} />}
      <div className="panel stack">
        <div className="between">
          <h3>{data.v2.enabled ? 'V2 双阶段筛选' : 'V1 兼容模式'}</h3>
          <span>
            暂存 {s.count} 件 · {(s.bytes / 1048576).toFixed(1)} MiB / 2 GiB
          </span>
        </div>
        <div className="between">
          <Link to="/relay/sources">{data.sources.filter((x) => x.enabled).length} 个采集中来源</Link>
          <Link to="/relay/rules">{data.rules.filter((x) => x.enabled).length} 条启用规则</Link>
          <Link to="/relay/models">
            入库 {modelLabel(data.v2.intake_model)} · 出库 {modelLabel(data.v2.default_outbound_model)}
          </Link>
          <Link to="/relay/blind">
            盲测已投票 {blind.voted}/{blind.total}
          </Link>
        </div>
        {blind.report && <p>{blind.report}</p>}
      </div>
      <Deliveries limit={3} />
      <Jobs />
    </>
  )
}
