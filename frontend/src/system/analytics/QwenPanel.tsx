import { Link } from 'react-router-dom'
import { pct, describe, Metrics } from './common'
import { runtimeReasons } from './labels'

export type Counts = Record<string, number>
export type Timing = { samples: number; p50: number | null; p95: number | null }
export type Stats = {
  events: number
  success: number
  success_rate: number | null
  latency: Timing
  first: Timing
  usage: number
  input: number
  output: number
  truncated: number
  truncation_rate: number
  timeouts: number
  fallbacks: number
  attempts?: number
  queue?: Timing
  skipped?: number
  retries?: number
  retry_reasons: Counts
  skip_reasons: Counts
  wait_outcomes: Counts
  accepted_rate?: number | null
  timeout_rate?: number | null
  format_errors?: number
  format_rate?: number | null
  thinking?: number
  fallback_rate?: number | null
  fallback_success?: number
  fallback_events?: number
  fallback_success_rate?: number | null
  fallback_latency?: Timing
  fallback_reasons: Counts
  reasons: Counts
  units: number
  ignored: number
  quiet_saved: number
}
export const timing = (t?: Timing) => (t?.samples ? t.p50 + ' / ' + t.p95 + ' ms' : '未上报')
export const usage = (s: Stats) => (s.usage ? s.input + ' / ' + s.output : '未上报')
export function Summary({ stats: s }: { stats: Stats }) {
  return (
    <div className="stack">
      <Metrics
        values={{
          ...(s.attempts == null
            ? { '成功 / 总计': s.success + ' / ' + s.events, 成功率: pct(s.success_rate) }
            : { '完成 / 符合条件': s.success + ' / ' + s.events, 整体完成率: pct(s.success_rate) }),
          '耗时 P50 / P95': timing(s.latency),
          '首包 P50 / P95': timing(s.first),
          '输入 / 输出 Token': usage(s),
          '截断 / 截断率': s.truncated + ' / ' + pct(s.truncation_rate),
          超时: s.timeouts,
          回退: s.fallbacks,
          ...(s.attempts != null
            ? {
                '实际调用 / 通过率': s.attempts + ' / ' + pct(s.accepted_rate),
                '排队 P50 / P95': timing(s.queue),
                排队样本: s.queue?.samples,
                重试: s.retries,
                跳过: s.skipped,
                请求超时率: pct(s.timeout_rate),
                '格式错误 / 占比': s.format_errors + ' / ' + pct(s.format_rate),
                含思考内容: s.thinking,
                回退率: pct(s.fallback_rate),
                '回退成功 / 已记录':
                  s.fallback_success + ' / ' + s.fallback_events + ' · ' + pct(s.fallback_success_rate),
                '回退额外耗时 P50 / P95': timing(s.fallback_latency),
              }
            : {}),
        }}
      />
      {!!s.events && (
        <span className="small muted">
          耗时样本 {s.latency.samples} · 首包样本 {s.first.samples} · 用量样本 {s.usage}
        </span>
      )}
      {Object.entries({
        未完成原因: s.reasons,
        跳过原因: s.skip_reasons,
        回退异常: s.fallback_reasons,
        重试原因: s.retry_reasons,
        排队结果: s.wait_outcomes,
      }).map(
        ([label, r]) =>
          describe(r, runtimeReasons) && (
            <p key={label} className="small warn-text">
              {label} · {describe(r, runtimeReasons)}
            </p>
          ),
      )}
    </div>
  )
}

export type Live = {
  labels: Record<string, string>
  active_tasks: string[] | null
  waiting: Counts | null
  context_tokens: number | null
  effective_context: number | null
  relay?: Counts | null
}

function LiveMetrics({ live }: { live: Live }) {
  const { labels, active_tasks, waiting, relay } = live
  const unknown = '未上报'
  return (
    <>
      <Metrics
        values={{
          当前占用任务: active_tasks ? active_tasks.map((k) => labels[k]).join('、') || '空闲' : unknown,
          等待中: waiting ? describe(waiting, labels) || '无' : unknown,
          服务上下文上限: live.context_tokens ? live.context_tokens + ' Token' : unknown,
          [relay === undefined ? '本群前台有效上限' : '全局前台默认有效上限']: live.effective_context
            ? live.effective_context + ' Token'
            : unknown,
          ...(relay === undefined
            ? {}
            : {
                搬运待预检: relay?.prescreen_pending ?? unknown,
                搬运等待中: relay?.prescreen_waiting ?? unknown,
                搬运最长等待:
                  relay?.prescreen_oldest_seconds == null ? unknown : relay.prescreen_oldest_seconds + ' 秒',
                搬运媒体失败: relay?.prescreen_media_failed ?? unknown,
                搬运模型失败: relay?.prescreen_model_failed ?? unknown,
                '单图超限 · 停止重试': relay?.prescreen_oversized ?? unknown,
              }),
        }}
      />
      <div className="between small muted">
        <span>全局槽位快照 · 状态可能延迟 15 秒。{relay !== undefined && '搬运预检单独统计。'}</span>
        {relay !== undefined && <Link to="/relay/overview">查看搬运概览</Link>}
      </div>
    </>
  )
}

export function QwenPanel({
  stats,
  tasks,
  rollups,
  live,
}: {
  stats: Record<string, Stats>
  tasks: Record<string, string>
  rollups: Record<string, string>
  live?: Live | null
}) {
  return (
    <section className="panel stack">
      <div className="between">
        <h2>Qwen 辅助模型分流</h2>
        <Link to="/system/models/hybrid">模型与连接状态</Link>
      </div>
      <p className="small muted">
        默认 8K 上下文、单槽。配置的上下文窗口不能突破服务实际上限。接话默认 10 秒超时回退，表情默认 20
        秒超时跳过，链接概括默认 15 秒。
      </p>
      {live && <LiveMetrics live={live} />}
      <p className="small muted">
        整体完成率按符合分流条件的任务计算，调用通过率按实际请求计算，含重试。接话返回 SKIP 和表情返回 0
        均算完成。排队仅统计有等待耗时的样本。
      </p>
      {Object.entries({ qwen: '前台', qwen_background: '后台' }).map(([key, label]) => {
        const total = stats[key]
        return (
          total && (
            <div className="stack" key={label}>
              <div className="between">
                <h3>{label}群聊任务</h3>
                <span className="small muted">
                  完成 {total.success} / {total.events} · 调用 {total.attempts} · 回退 {total.fallbacks} ·
                  跳过 {total.skipped}
                </span>
              </div>
              {Object.entries(tasks)
                .filter(([k]) => rollups[k] === key)
                .map(([k, title]) => {
                  const task = stats[k]
                  return (
                    <details key={k}>
                      <summary>
                        <strong>{title}</strong> ·{' '}
                        {task.events ? (
                          <>
                            整体完成率 {pct(task.success_rate)}（{task.success}/{task.events}） · 调用通过率{' '}
                            {task.attempts
                              ? `${pct(task.accepted_rate)}（${task.success}/${task.attempts}）`
                              : '未调用'}{' '}
                            · 回退 {task.fallbacks} · 跳过 {task.skipped}
                          </>
                        ) : (
                          '暂无分流任务'
                        )}
                      </summary>
                      <Summary stats={task} />
                    </details>
                  )
                })}
            </div>
          )
        )
      })}
      <p className="small muted">
        回退按未完成且未标记跳过的任务估算，展开任务可核对实际回退记录、排队和首包耗时。
      </p>
    </section>
  )
}
