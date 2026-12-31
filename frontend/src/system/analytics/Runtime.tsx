import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { Empty } from '../../ui'
import { root, pct, describe, stamp, Metrics, Choices, Toggle, Reload, Wait, useControl } from './common'
import { flags, runtimeReasons, thinking } from './labels'
import css from './analytics.module.css'

const path = root + 'runtime'
type Counts = Record<string, number>
type Timing = { samples: number; p50: number | null; p95: number | null }
type Stats = {
  events: number
  success: number
  success_rate: number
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
  accepted_rate?: number
  timeout_rate?: number
  format_errors?: number
  format_rate?: number
  thinking?: number
  fallback_rate?: number
  fallback_success?: number
  fallback_events?: number
  fallback_success_rate?: number
  fallback_latency?: Timing
  fallback_reasons: Counts
  reasons: Counts
  units: number
  ignored: number
  quiet_saved: number
}
type Settings = {
  values: Record<string, boolean | number | string>
  overrides: string[]
  ranges: Record<string, [number, number]>
  contexts: number[]
  thinking: string[]
}
type Report = {
  groups: number
  start: number
  end: number
  days: number
  group_id: string
  settings: Settings
  backlog: Counts
  memory: Counts & { reasons: Counts }
  auto: Counts
  index: Counts
  feedback: Counts
  lifecycle: Counts
  stats: Record<string, Stats>
  tasks: Record<string, string>
  expired: number
  sticker_blocked: number
  delivery: {
    events: number
    success: number
    auto: number
    searches: number
    latency: Timing
    queue: Timing
  }
}
const timing = (t?: Timing) => (t?.samples ? t.p50 + ' / ' + t.p95 + ' ms' : '未上报')
const wait = (n: number) => (n == null ? '—' : Math.floor(n / 60) + ' 分钟')
const usage = (s: Stats) => (s.usage ? s.input + ' / ' + s.output : '未上报')
function Summary({ stats: s }: { stats: Stats }) {
  return (
    <div className="stack">
      <Metrics
        values={{
          '成功 / 总计': s.success + ' / ' + s.events,
          成功率: pct(s.success_rate),
          '耗时 P50 / P95': timing(s.latency),
          '首包 P50 / P95': timing(s.first),
          '输入 / 输出 Token': usage(s),
          '截断 / 截断率': s.truncated + ' / ' + pct(s.truncation_rate),
          超时: s.timeouts,
          回退: s.fallbacks,
          ...(s.attempts != null
            ? {
                '实际请求 / 成功率': s.attempts + ' / ' + pct(s.accepted_rate),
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
      {[s.reasons, s.fallback_reasons].map(
        (r, i) =>
          describe(r, runtimeReasons) && (
            <p key={i} className="small warn-text">
              {i ? '回退异常' : '原因'} · {describe(r, runtimeReasons)}
            </p>
          ),
      )}
    </div>
  )
}

function Defaults({ settings: s }: { settings: Settings }) {
  const { disabled, save } = useControl(path + '?')
  function change(k: string, v: unknown) {
    return save(
      path,
      { changes: { [k]: v } },
      '全局默认设置已更新。',
      k === 'memory_processing' && v === false
        ? '暂停默认群记忆处理？消息仍会收集并按期清理，恢复后不会延长保留时间。'
        : undefined,
    )
  }
  const reset = (k: string) =>
    s.overrides.includes(k) && (
      <button type="button" disabled={disabled} onClick={() => void change(k, null)}>
        恢复默认
      </button>
    )
  function numeric(k: string, label: string) {
    const [min, max] = s.ranges[k]
    const amount = k.endsWith('_input') ? 100 : k.endsWith('_output') ? 8 : 1
    return (
      <form
        key={k + '-' + s.values[k]}
        className="field-row"
        onSubmit={(e) => {
          e.preventDefault()
          void change(k, Number(new FormData(e.currentTarget).get('value')))
        }}
      >
        <label className="row">
          {label}（{min}–{max}）
          <input
            name="value"
            type="number"
            min={min}
            max={max}
            disabled={disabled}
            aria-label={label}
            defaultValue={Number(s.values[k])}
            required
          />
        </label>
        <div className="row">
          {[-amount, amount].map((n) => (
            <button
              key={n}
              type="button"
              disabled={disabled}
              onClick={(e) => {
                const input = e.currentTarget.form!.elements.namedItem('value') as HTMLInputElement
                input.value = String(Math.max(min, Math.min(max, Number(input.value) + n)))
              }}
            >
              {n > 0 ? '+' : ''}
              {n}
            </button>
          ))}
          <button disabled={disabled}>应用</button>
          {reset(k)}
        </div>
      </form>
    )
  }
  return (
    <section className="panel stack">
      <div>
        <h2>全局默认设置</h2>
        <p className="muted small">应用于没有单独覆盖的群。私聊等待秒数仅影响进度提醒。</p>
      </div>
      <div className={css.grid}>
        {Object.entries({ memory_processing: '默认处理群记忆', ...flags }).map(([k, label]) => (
          <Toggle
            key={k}
            label={label}
            disabled={disabled}
            checked={!!s.values[k]}
            hint={reset(k)}
            onChange={(v) => void change(k, v)}
          />
        ))}
      </div>
      <details>
        <summary>进度提醒延迟</summary>
        {numeric('group_delay', '群聊等待秒数')}
        {numeric('private_delay', '私聊等待秒数')}
      </details>
      <details>
        <summary>辅助模型参数</summary>
        {['context', 'thinking'].map((k) => (
          <div className="field-row" key={k}>
            <label className="row">
              {k === 'context' ? '上下文窗口' : '推理与流式输出'}
              <select
                value={String(s.values[k])}
                disabled={disabled}
                onChange={(e) => void change(k, k === 'context' ? Number(e.target.value) : e.target.value)}
              >
                {(k === 'context' ? s.contexts : s.thinking).map((v) => (
                  <option value={v} key={v}>
                    {thinking[v] || v}
                  </option>
                ))}
              </select>
            </label>
            {reset(k)}
          </div>
        ))}
        {Object.entries({ judge: '接话判断', sticker: '表情选择', url: '链接概括' }).map(([key, label]) => (
          <details key={key}>
            <summary>
              {label} · {s.values[key + '_seconds']} 秒
            </summary>
            {numeric(key + '_seconds', label + '超时秒数')}
            {numeric(key + '_input', label + '输入 Token 上限')}
            {numeric(key + '_output', label + '输出 Token 上限')}
          </details>
        ))}
      </details>
    </section>
  )
}
function FeatureUsage() {
  const [days, setDays] = useState(7)
  type Entry = {
    kind: string
    name: string
    label?: string
    calls: number
    successes: number
    failures: number
    elapsed_ms: number
  }
  const query = useQueryPath<{ items: Entry[]; start: string; end: string }>(path + '/usage?days=' + days)
  const data = query.data
  const labels: Record<string, string> = { plugin: 'QQ 插件', tool: 'Agent 工具', admin: '管理操作' }
  const sum = (key: 'calls' | 'successes' | 'failures' | 'elapsed_ms') =>
    data?.items.reduce((n, r) => n + r[key], 0) || 0
  const average = (ms: number, n: number) => (n ? (ms / n).toFixed(1) + ' ms' : '—')
  return (
    <section className="panel stack">
      <div className="between">
        <h2>功能使用统计</h2>
        <Choices
          label="功能统计时段"
          items={[
            [7, '近 7 天'],
            [30, '近 30 天'],
          ]}
          value={days}
          change={setDays}
        />
        <Reload query={query} label="刷新使用统计" />
      </div>
      {query.isError || !data ? (
        <Wait query={query} />
      ) : !data.items.length ? (
        <Empty title="所选时段暂无功能调用记录" />
      ) : (
        <>
          <p className="small muted">
            {data.start} 至 {data.end} · 北京时间自然日。每 15 秒汇总，同一请求可计入多个功能。
          </p>
          <Metrics
            values={{
              调用次数: sum('calls'),
              成功: sum('successes'),
              失败: sum('failures'),
              平均耗时: average(sum('elapsed_ms'), sum('calls')),
            }}
          />
          <div className="table-wrap">
            <table>
              <thead>
                <tr>
                  {['类型', '功能', '调用', '成功', '失败', '平均耗时', '总耗时'].map((k) => (
                    <th key={k}>{k}</th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.items.map((r) => (
                  <tr key={r.kind + r.name}>
                    <td>{labels[r.kind]}</td>
                    <td>
                      {r.label} {r.name}
                    </td>
                    <td>{r.calls}</td>
                    <td>{r.successes}</td>
                    <td>{r.failures}</td>
                    <td>{average(r.elapsed_ms, r.calls)}</td>
                    <td>{r.elapsed_ms} ms</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </>
      )}
    </section>
  )
}
function Analysis({ data: d }: { data: Report }) {
  const { backlog: b, memory: m, stats: s, auto: a, index: i, feedback: f, delivery: r, lifecycle: l } = d
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h2>当前积压</h2>
          <span className="muted small">
            {d.groups} 个授权群 · 每群保留最近 {b.window} 条在近期窗口
          </span>
        </div>
        <Metrics
          values={{
            待压缩消息: b.pending,
            待重试批次: b.retry_batches,
            待重试消息: b.retry_rows,
            两小时内过期: b.urgent,
            最长等待: wait(b.oldest_seconds),
            待学习画像: b.profiles,
          }}
        />
      </section>
      {m && (
        <section className="panel stack">
          <div className="between">
            <h2>群记忆诊断</h2>
            <Link to="/groups">选择群聊查看待修复明细</Link>
          </div>
          <Metrics
            values={{
              待修复候选: m.pending,
              两小时内到期: m.urgent,
              最长等待: wait(m.oldest_seconds),
              '窗口外等待 P95（估算）':
                s.memory_wait.latency.p95 == null
                  ? '—'
                  : Math.round(s.memory_wait.latency.p95 / 1000) + ' 秒',
              短期批次成功率: pct(m.short_rate),
              '首次入库 / 候选': m.accepted + ' / ' + m.proposed,
              首次入库率: pct(m.first_rate),
              本地纠正引用: m.realigned,
              模型重试: m.repair_attempts,
              已恢复候选: m.recovered,
              已结束候选恢复率: pct(m.recovery_rate),
              核验后排除: m.discarded,
              耗尽或到期: m.exhausted + ' / ' + m.expired,
              缺少有效主题: m.unrepairable,
              跳过纯占位消息: m.placeholder_messages,
            }}
          />
          {!!Object.keys(m.reasons).length && (
            <p className="warn-text">候选校验失败 · {describe(m.reasons, runtimeReasons)}</p>
          )}
          <details>
            <summary>近 {d.days * 24} 小时群记忆模型用量</summary>
            <Metrics
              values={{
                原模型调用: s.memory_call.events,
                '输入 / 输出 Token': usage(s.memory_call),
                'Qwen 尝试': s.qwen_memory.attempts,
                'Qwen 输入 / 输出 Token': usage(s.qwen_memory),
              }}
            />
          </details>
        </section>
      )}
      <Defaults settings={d.settings} />
      <section className="panel stack">
        <div className="between">
          <h2>聊天回复</h2>已确认进度提醒 {s.progress.success} 次
        </div>
        <Summary stats={s.chat} />
        <details>
          <summary>近期交付指标 · 最多 7 天</summary>
          <Metrics
            values={{
              交付记录: r.events,
              已确认: r.success,
              自动接话: r.auto,
              '生成 P50 / P95': timing(r.latency),
              '排队 P50 / P95': timing(r.queue),
              记忆检索: r.searches,
            }}
          />
        </details>
      </section>
      <section className="panel stack">
        <h2>辅助模型分流</h2>
        <Summary stats={s.qwen} />
        {Object.entries(d.tasks)
          .filter(([k]) => s[k]?.events)
          .map(([k, name]) => (
            <details key={k}>
              <summary>
                {name} · {s[k].success} / {s[k].events} 成功
              </summary>
              <Summary stats={s[k]} />
            </details>
          ))}
      </section>
      <section className="panel stack">
        <h2>记忆压缩与召回</h2>
        <p className="small muted">
          含重试共 {s.compression.units} 条次 · 闲聊 {s.compression.ignored} 批 · 低频提取成功{' '}
          {s.compression.quiet_saved} 批 · 已过期 {d.expired} 条
        </p>
        <Summary stats={s.compression} />
        {l && (
          <details>
            <summary>压缩重试与消息去向</summary>
            <Metrics
              values={{
                '重试恢复 / 尝试': l.recovered + ' / ' + l.retries,
                恢复率: pct(l.recovery_rate),
                尚未处理: b.unprocessed,
                两小时内到期: b.urgent_unprocessed,
                未处理过期: l.expired_unprocessed,
                已提取后过期: l.extracted,
                重试耗尽: l.exhausted,
                超容量移除: l.capacity,
                旧版未分类过期: l.legacy_expired,
              }}
            />
          </details>
        )}
        <Metrics
          values={{
            召回尝试: s.recall.events,
            '命中 / 命中率': s.recall.success + ' / ' + pct(s.recall.success_rate),
            '检索 P50 / P95': timing(s.recall.latency),
            '已索引 / 有效记忆': i.indexed + ' / ' + i.active,
            索引覆盖率: pct(i.coverage),
          }}
        />
      </section>
      <div className={css.grid}>
        <section className="panel stack">
          <h2>主动接话与自动配图</h2>
          <Metrics
            values={{
              判断次数: a.judged,
              通过判断: a.judge_pass,
              实际接话: a.sent,
              补充后重答: a.retry,
              过时取消: a.cancel,
              配图任务: s.sticker.events,
              '配图 / 配图率': s.sticker.success + ' / ' + pct(s.sticker.success_rate),
              '配图等待 P50 / P95': timing(s.sticker.latency),
              审核拦截: d.sticker_blocked,
            }}
          />
        </section>
        <section className="panel stack">
          <h2>用户反馈</h2>
          <Metrics
            values={{
              当前待审核: f.pending,
              正向反馈: f.positive,
              负向反馈与纠正: f.negative,
              不应接话: f.restrained,
              图片误选: f.not_sticker,
              旧显卡信息: f.gpu,
              称呼纠正: f.no_name,
            }}
          />
        </section>
      </div>
    </>
  )
}
export default function Runtime() {
  const [days, setDays] = useState(1)
  const query = useQueryPath<Report>(path + '?days=' + days)
  const data = query.data
  return (
    <>
      <div className="between">
        <h2>群聊运行分析</h2>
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
      {!data || query.isError ? (
        <Wait query={query} />
      ) : (
        data.group_id === '0' && (
          <>
            <p className="small muted">
              北京时间 {stamp(data.start)} 至 {stamp(data.end)} · 仅统计服务实际上报的计时和用量。
            </p>
            <Analysis data={data} />
          </>
        )
      )}
      <FeatureUsage />
    </>
  )
}
