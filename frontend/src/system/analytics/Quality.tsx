import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQueryPath } from '../../api'
import { Badge, Empty } from '../../ui'
import {
  agent,
  stamp,
  pct,
  ratio,
  describe,
  Metrics,
  Choices,
  Toggle,
  Reload,
  Wait,
  useControl,
} from './common'
import { categories, intents, routes, qualityLabels, trendsReasons } from './labels'
import css from './analytics.module.css'

const path = agent + 'quality'
type Week = {
  start: number
  end: number
  completed: number
  rate?: number
  turns: number
  advice: string[]
  votes: Record<string, number>
  failed_by_reason: { reason: string; count: number }[]
  patterns: { intent: string; correction: string; route: string; count: number }[]
}
type Summary = {
  current: Week
  previous: Week[]
  more: boolean
  settings: { weekly_quality: boolean; quality: boolean }
  votes: { id: number; at: number; category: string; label: string }[]
  benchmark?: {
    at: number
    samples: number
    recall: number
    casual_false_upgrade_rate: number
    operation_accuracy: number
  }
}
type Key = 'judge' | 'sticker' | 'url' | 'gpt' | 'qq' | 'agent'
const keys = Object.keys(qualityLabels) as Key[]
type Bucket = {
  total: number
  success: number
  rate: number | null
  eligible?: number
  completion_rate?: number | null
  retries?: number
  retry_reasons?: Record<string, number>
  skipped?: number
  fallbacks?: number
  reasons: Record<string, number>
  bypassed?: number
  fallback_rate?: number
  fallback_success_rate?: number
  fallback_success?: number
  fallback_events?: number
  fallback_gap?: boolean
  format_rate?: number
  timeout_rate?: number
  status?: string
}
type Period = { start: number; end: number } & Record<Key, Bucket>
const commands = {
  chat_preflight_retry: [
    '正文发送前等待重连',
    '只在尚未提交且原问题仍有效时等待一次。超时、回执不明和部分送达均不自动重发。',
  ],
  workflow_combinations: ['多来源研究与预约表格任务', '关闭后，进行中的组合任务和未投递表格将失效。'],
  patrol_simulation: ['模拟本轮巡查', '允许使用规则和基线判断变化。预演会计入模型额度，不发通知。'],
}
type Data = {
  at: number
  started?: number
  version?: string
  windows: { day: Period; week: Period }
  hours: Period[]
  days: Period[]
  before?: Period
  after?: Period
  comparison_expired: boolean
  delivery_gap: boolean
  gpt_available: boolean
  acceptance: { since: number; day_elapsed: boolean; week_elapsed: boolean; judge: Bucket; sticker: Bucket }
  controls: Record<keyof typeof commands, boolean> & { revision: number }
}
const fraction = (n?: number) => (n == null ? '—' : ratio(n, 1))
const interval = (r: Period) => stamp(r.start) + ' 至 ' + stamp(r.end)
const count = (b: Bucket) => (b.total ? b.success + ' / ' + b.total : '暂无样本')
function Weekly({ week: w }: { week: Week }) {
  return (
    <div className="stack">
      <Metrics
        values={{
          已结束的任务轮次: w.completed,
          任务成功率: fraction(w.rate),
          私聊分级轮次: w.turns,
          已记录的纠错: w.patterns.reduce((n, p) => n + p.count, 0),
        }}
      />
      {!!w.failed_by_reason.length && (
        <p className="warn-text">
          失败原因 · {w.failed_by_reason.map((e) => e.reason + ' ' + e.count + ' 次').join('，')}
        </p>
      )}
      {w.patterns.map((e, i) => (
        <div className="between" key={i}>
          <b>
            {intents[e.intent] || e.intent} → {intents[e.correction] || e.correction}
          </b>
          <span>
            {routes[e.route] || e.route} · {e.count} 次
          </span>
        </div>
      ))}
      {!!Object.keys(w.votes).length && <p>已生效的反馈 · {describe(w.votes, categories)}</p>}
      {w.advice.map((line, i) => (
        <p key={i}>{line}</p>
      ))}
    </div>
  )
}
function Chart({ rows, metric, hourly }: { rows: Period[]; metric: Key; hourly: boolean }) {
  if (!rows.some((r) => r[metric].total)) return <Empty title="这段时间没有可用样本" />
  return (
    <>
      <p className="small muted">
        {hourly ? '最近 24 小时，每 4 小时一组' : '最近 7 个北京时间自然日，含今天'}。空白表示无样本。
      </p>
      <svg
        className={css.chart}
        role="img"
        aria-label={qualityLabels[metric] + '成功率趋势'}
        viewBox="0 0 420 136"
      >
        <line x1="0" x2="420" y1="112" y2="112" stroke="var(--line)" />
        {rows.map((r, i) => {
          const b = r[metric]
          const x = ((i + 0.5) * 420) / rows.length
          const h = (b.rate ?? 0) * 0.87
          const date = stamp(r.start)
          return (
            <g key={i} textAnchor="middle" fontSize="11">
              <title>
                {interval(r)} · {count(b)} · {pct(b.rate)}
              </title>
              {!!b.total && (
                <rect x={x - 16} y={112 - h} height={Math.max(1, h)} width="32" rx="3" fill="var(--accent)" />
              )}
              <text fill="var(--text)" x={x} y={106 - h}>
                {b.rate == null ? '—' : pct(Math.round(b.rate * 10) / 10)}
              </text>
              <text fill="var(--muted)" x={x} y={130}>
                {hourly ? date.slice(-5) : date.slice(5, 10)}
              </text>
            </g>
          )
        })}
      </svg>
      <details>
        <summary>各时段成功次数与总次数</summary>
        {rows.map((r, i) => (
          <div className="field-row" key={i}>
            {interval(r)}
            <span>
              {count(r[metric])} · {pct(r[metric].rate)}
            </span>
          </div>
        ))}
      </details>
    </>
  )
}
function Compare({ data: d }: { data: Data }) {
  const { before, after } = d
  if (!before || !after) return <Empty title="记录上线时间并积累实际请求后可对照" />
  if (d.comparison_expired) return <Empty title="上线前数据已超出 30 天留存期" />
  return (
    <>
      <p>版本 {d.version || '4.7'} · 上线前后等长时段，最多各 7 天。</p>
      <p className="small muted">
        上线前 {interval(before)}　上线后 {interval(after)}
      </p>
      {keys.map((k) => {
        const a = before[k],
          b = after[k]
        const difference =
          a.rate != null && b.rate != null && !(k === 'qq' && d.delivery_gap)
            ? Math.round((b.rate - a.rate) * 100) / 100
            : null
        return (
          <div className="field-row" key={k}>
            <strong>{qualityLabels[k]}</strong>
            <span>
              {pct(a.rate)}（{count(a)}） → {pct(b.rate)}（{count(b)}）
            </span>
            <Badge>
              {difference == null ? '缺少可比样本' : (difference > 0 ? '+' : '') + difference + ' 个百分点'}
            </Badge>
          </div>
        )
      })}
      <p className="muted small">
        仅比较保留样本的成功率，旧版未单独记录回退和格式异常。
        {d.delivery_gap && '上线前部分 QQ 投递已超过 7 天留存期。'}
      </p>
    </>
  )
}
function Trends() {
  const { disabled, save } = useControl(path + '-trends')
  const query = useQueryPath<Data>(path + '-trends')
  const [period, setPeriod] = useState<'day' | 'week' | 'compare'>('day')
  const [metric, setMetric] = useState<Key>('judge')
  if (query.isError || !query.data) return <Wait query={query} />
  const d = query.data
  const range = period === 'compare' ? undefined : d.windows[period]
  const current = range?.[metric]
  const acceptance = d.acceptance
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h2>运行质量与版本对照</h2>
          <Choices<'day' | 'week' | 'compare'>
            label="统计范围"
            items={[
              ['day', '最近 24 小时'],
              ['week', '最近 7 天'],
              ['compare', '版本对照'],
            ]}
            value={period}
            change={setPeriod}
          />
          <Reload query={query} label="刷新趋势" />
        </div>
        <p className="muted small">
          截至 {stamp(d.at)} · 汇总已授权群及主人私人助理。Qwen
          趋势按实际调用计算，含重试，排除合成探测与未发出的任务。QQ 最多保留 7 天、2,048 条聊天投递。
        </p>
        {range && current ? (
          <>
            <Metrics
              values={Object.fromEntries(
                keys.map((k) => [
                  qualityLabels[k],
                  <>
                    {pct(range[k].rate)}
                    <small>{count(range[k])}</small>
                  </>,
                ]),
              )}
            />
            <Choices<Key>
              label="查看趋势"
              items={keys.map((k) => [k, qualityLabels[k]])}
              value={metric}
              change={setMetric}
            />
            <Chart rows={period === 'day' ? d.hours : d.days} hourly={period === 'day'} metric={metric} />
            {current.eligible != null && (
              <p className="small muted">
                整体完成率 {pct(current.completion_rate)}（{current.success} / {current.eligible}） · 未发出{' '}
                {current.bypassed} · 实际调用 {current.total}（含重试 {current.retries}） · 跳过{' '}
                {current.skipped} · 回退 {current.fallbacks}（{pct(current.fallback_rate)}） · 原模型正常返回{' '}
                {pct(current.fallback_success_rate)}（{current.fallback_success} / {current.fallback_events}）
                {current.fallback_gap && '部分任务缺少回退记录。'}
              </p>
            )}
            {current.retry_reasons && current.retries ? (
              <p className="small muted">重试原因 · {describe(current.retry_reasons, trendsReasons)}</p>
            ) : null}
            {metric === 'gpt' && (
              <p>GPT 请求成功率目标 99%。{!d.gpt_available && '此版本尚未采集 GPT 连接指标。'}</p>
            )}
            {metric === 'qq' && <p>QQ 聊天投递确认率目标 99.5%。</p>}
            {!!Object.keys(current.reasons).length && (
              <p className="warn-text">未成功或跳过 · {describe(current.reasons, trendsReasons)}</p>
            )}
          </>
        ) : (
          <Compare data={d} />
        )}
      </section>
      <section className="panel stack">
        <h3>Qwen 上线观察</h3>
        {d.started ? (
          <>
            <p className="muted small">
              自 {stamp(acceptance.since)} 起 ·{' '}
              {acceptance.week_elapsed
                ? '已满 7 天'
                : acceptance.day_elapsed
                  ? '已满 24 小时'
                  : '未满 24 小时'}
              。各项累计 100 次真实请求后判断。成功率至少 90%，格式错误率低于 3%，超时率低于 5%。
            </p>
            {(['judge', 'sticker'] as const).map((k) => {
              const s = acceptance[k]
              return (
                <div className="between" key={k}>
                  {qualityLabels[k]} · {s.total} 次
                  <span>
                    成功 {pct(s.rate)} · 格式错误 {pct(s.format_rate)} · 超时 {pct(s.timeout_rate)}
                  </span>
                  <Badge tone={s.status === 'pass' ? 'ok' : s.status === 'fail' ? 'danger' : 'muted'}>
                    {s.status === 'pass' ? '达标' : s.status === 'fail' ? '未达标' : '待观察'}
                  </Badge>
                </div>
              )
            })}
          </>
        ) : (
          <p className="muted">尚未记录上线时间，暂不判断是否达标。</p>
        )}
        {d.controls && (
          <div>
            {(Object.keys(commands) as (keyof typeof commands)[]).map((key) => (
              <Toggle
                key={key}
                label={commands[key][0]}
                hint={commands[key][1]}
                checked={d.controls[key]}
                disabled={disabled}
                onChange={(value) =>
                  void save(
                    path + '-trends',
                    { key, value, revision: d.controls.revision },
                    '控制设置已更新。',
                    !value && key === 'workflow_combinations' ? commands[key][1] + '确认关闭？' : undefined,
                  )
                }
              />
            ))}
          </div>
        )}
      </section>
    </>
  )
}
export default function Quality() {
  const [offset, setOffset] = useState(0)
  const query = useQueryPath<Summary>(path + '?offset=' + offset)
  const { disabled, save } = useControl(path + '?')
  const d = query.data
  const b = d?.benchmark
  return (
    <>
      {query.isError || !d ? (
        <Wait query={query} />
      ) : (
        <section className="panel stack">
          <div className="between">
            <h2>本周质量概览</h2>
            <Reload query={query} />
          </div>
          <p className="small muted">
            按北京时间从周一开始统计，任务以实际结束的轮次计数，包含没有新变化的检查。日常纠错不代表所有回答的误判率。
          </p>
          <Weekly week={d.current} />
          <Toggle
            label="每周保存内部统计"
            hint="仅保存在网页，不发 QQ，不更改推理策略。"
            disabled={disabled}
            checked={d.settings.weekly_quality}
            onChange={(weekly_quality) =>
              void save(path + '/settings', { weekly_quality }, '周报设置已更新。')
            }
          />
        </section>
      )}
      <Trends />
      {d && !query.isError && (
        <>
          <section className="panel stack">
            <div className="between">
              <h3>小样本评测</h3>
              <Link to="/system/models/reasoning/review">查看分类评测与纠错</Link>
            </div>
            {b ? (
              <Metrics
                values={{
                  评测时间: stamp(b.at),
                  样本数: b.samples,
                  求问召回: fraction(b.recall),
                  闲聊误升档: fraction(b.casual_false_upgrade_rate),
                  操作识别: fraction(b.operation_accuracy),
                }}
              />
            ) : (
              <span className="muted">暂无人工标注评测结果。</span>
            )}
          </section>
          <section className="panel stack">
            <h2>个人反馈</h2>
            <Toggle
              label="接受私聊反馈"
              checked={d.settings.quality}
              disabled={disabled}
              hint="关闭后暂停新反馈、报告格式、来源与静默偏好。已保存的聊天偏好可在私人记忆中管理。"
              onChange={(quality) => void save(path + '/settings', { quality }, '反馈设置已更新。')}
            />
            <div>
              {d.votes.map((v) => (
                <div key={v.id} className="field-row">
                  <span>
                    {v.label}　
                    <span className="small muted">
                      {stamp(v.at)} · {categories[v.category]}
                    </span>
                  </span>
                  <button
                    className="danger"
                    disabled={disabled}
                    onClick={async () => {
                      if (
                        (await save(path + '/' + v.id + '/undo', {}, '已撤销反馈。', '确定撤销这条反馈？')) &&
                        d.votes.length === 1
                      )
                        setOffset(Math.max(0, offset - 40))
                    }}
                  >
                    撤销反馈
                  </button>
                </div>
              ))}
            </div>
            {!d.votes.length && <Empty title="还没有保留的反馈" />}
            {(d.more || offset > 0) && (
              <div className="row">
                <button disabled={!offset} onClick={() => setOffset(offset - 40)}>
                  上一页
                </button>
                <button disabled={!d.more} onClick={() => setOffset(offset + 40)}>
                  下一页
                </button>
              </div>
            )}
          </section>
          <section className="panel stack">
            <h3>历史周报</h3>
            <p className="small muted">保留一年。后续撤销反馈不会改写历史计数。</p>
            {d.previous.map((w) => (
              <details key={w.start}>
                <summary>
                  {stamp(w.start).slice(0, 10)} 至 {stamp(w.end - 1).slice(0, 10)}
                </summary>
                <Weekly week={w} />
              </details>
            ))}
            {!d.previous.length && <Empty title="暂无历史周报" />}
          </section>
        </>
      )}
    </>
  )
}
