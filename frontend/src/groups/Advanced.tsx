import { EffectiveModels } from '../system/modelCenter/EffectiveModels'
import { ReasoningEditor } from '../system/Reasoning'
import { QwenPanel } from '../system/analytics/QwenPanel'
import { qwenTextNotice, qwenTextMode } from '../qwenText'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { post, useQueryPath } from '../api'
import { Badge, Empty } from '../ui'
import {
  Choices,
  GROUPS,
  Grid,
  Metrics,
  Pager,
  Status,
  Toggle,
  params,
  stamp,
  useAction,
  type Data,
  type Group,
} from './common'
import s from './groups.module.css'

export default function Advanced({ data, part = 'settings' }: { data: Data; part?: string }) {
  const { group: g, hybrid: h, group_image_stats: i = {} } = data
  const { disabled, submit } = useAction()
  const path = '/groups/' + g.id + '/advanced'
  const options: Record<string, string> = {
    settings: '辅助模型与授权',
    reasoning: '推理分级',
    interaction: '互动与反馈',
    runtime: '运行分析',
  }
  const hybrid = (changes: Data, confirm?: string) =>
    submit('ui.group.hybrid', { group: g.id, changes }, confirm)
  return (
    <>
      <div className="between">
        <div className={s.links}>
          {Object.entries(options).map(([k, v]) => (
            <Link
              key={k}
              to={path + (k === 'settings' ? '' : '/' + k)}
              aria-current={k === part ? 'page' : undefined}
            >
              {v}
            </Link>
          ))}
        </div>
        <Link to="/system/models">全局模型中心 ↗</Link>
      </div>
      {part === 'settings' && (
        <EffectiveModels scope={'group:' + g.id} tasks={['chat.judge', 'link.summary', 'sticker.choose']} />
      )}
      {part === 'reasoning' ? (
        <Reasoning g={g} />
      ) : part === 'interaction' ? (
        <Interaction g={g} />
      ) : part === 'runtime' ? (
        <Runtime g={g} />
      ) : (
        <>
          {h && (
            <section className="panel">
              <div className="between">
                <h2>辅助任务分流 · {h.runtime.model || 'Qwen'}</h2>
                <Badge>
                  {!h.runtime.available
                    ? '服务端未启用'
                    : !h.runtime.configured
                      ? '配置不完整'
                      : !h.enabled
                        ? '全局关闭'
                        : h.runtime.blocked
                          ? '暂不可用'
                          : '已配置'}
                </Badge>
              </div>
              <div className="field-row">
                运行模式
                <Choices
                  label="运行模式"
                  items={{ original: '原模式', hybrid: '混合模式' }}
                  value={h.mode}
                  disabled={disabled}
                  onChange={(mode) =>
                    hybrid(
                      { mode },
                      mode === 'hybrid'
                        ? `允许「${g.name}」按${qwenTextMode(h.redact_text)}模式发送已选任务的文字？${qwenTextNotice} 请先告知群成员并取得同意。`
                        : undefined,
                    )
                  }
                />
              </div>
              <div className="field-row">
                本群 Qwen 文字
                <Choices
                  label="本群 Qwen 文字"
                  items={{ raw: '原文', redacted: '脱敏' }}
                  value={h.redact_text ? 'redacted' : 'raw'}
                  disabled={disabled}
                  onChange={(mode) =>
                    hybrid(
                      { redact_text: mode === 'redacted' },
                      mode === 'raw' ? `将「${g.name}」切换为原文？${qwenTextNotice}` : undefined,
                    )
                  }
                />
              </div>
              <p className="small muted">
                {qwenTextNotice} 仅影响本群已授权的辅助任务，不改变私人资料、群记忆和搬运授权。
              </p>
              {h.mode === 'hybrid' &&
                Object.entries(h.labels as Record<string, string>).map(([k, v]) => (
                  <Toggle
                    key={k}
                    label={v}
                    checked={h.tasks[k]}
                    disabled={disabled}
                    onChange={(enabled) => hybrid({ [k]: enabled })}
                  />
                ))}
              <Metrics
                values={{
                  今日请求: h.today.attempts,
                  成功: h.today.success,
                  失败: h.today.failed,
                  回退GPT: h.today.gpt,
                  回退DeepSeek: h.today.deepseek,
                  累计请求: h.total.attempts,
                }}
              />
              <details>
                <summary>辅助模型分流统计</summary>
                {[h.today, h.total].map((n, index) => (
                  <div className="stack" key={index}>
                    <h3>{index ? '累计' : '今日 · ' + h.date}</h3>
                    <Metrics
                      values={{
                        请求: n.attempts,
                        成功: n.success,
                        失败: n.failed,
                        并发已满: n.busy,
                        平均耗时: n.avg_ms == null ? '—' : n.avg_ms + ' ms',
                        P95: n.p95_ms == null ? '—' : n.p95_ms + ' ms',
                        '输入 / 输出 Token': n.usage ? n.input + ' / ' + n.output : '未上报',
                      }}
                    />
                    <p className="small muted">
                      {Object.entries(h.labels)
                        .map(
                          ([k, label]) =>
                            label +
                            ' · ' +
                            (n.tasks[k] ? n.tasks[k].success + ' / ' + n.tasks[k].total : '暂无任务'),
                        )
                        .join('　')}
                    </p>
                  </div>
                ))}
              </details>
            </section>
          )}
          <section className="panel stack">
            <h2>历史群图读取</h2>
            <Metrics
              values={{
                工具调用: i.calls || 0,
                成功: i.successes || 0,
                送入模型: i.sent || 0,
                未能读取: i.failed || 0,
                缓存命中: i.cache_hits || 0,
                平均耗时: i.batches ? Math.round(i.elapsed_ms / i.batches) + ' ms' : '—',
              }}
            />
          </section>
          <details className="panel">
            <summary className="danger-text">危险操作 · 本群记忆与授权</summary>
            <ClearMemory g={g} />
            <div className="field-row">
              <span>人工底稿保留，清除聊天记录、动态画像及图片缓存。</span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  submit(
                    'ui.group.reset',
                    { group: g.id },
                    '清空「' + g.name + '」聊天记忆、动态画像和图片缓存？人工底稿保留。',
                  )
                }
              >
                清空聊天与动态画像
              </button>
            </div>
            <div className="field-row">
              <span>删除所有人工与动态画像，关闭本群画像。</span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  submit(
                    'ui.group.clear_profiles',
                    { group: g.id },
                    '删除「' + g.name + '」全部人工与动态画像并关闭画像？',
                  )
                }
              >
                清空全部画像
              </button>
            </div>
            <div className="field-row">
              <span>清除本群配置、画像、订阅和待发通知。</span>
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  submit(
                    'ui.group.access',
                    { group: g.id, enabled: false },
                    '撤销「' +
                      g.name +
                      '」（' +
                      g.id +
                      '）授权？该群配置、人工与动态画像、订阅和待发通知将被清理。',
                  )
                }
              >
                移除群授权
              </button>
            </div>
          </details>
        </>
      )}
    </>
  )
}

function Reasoning({ g }: { g: Group }) {
  return <ReasoningEditor key={g.id} audience={g.id} />
}

function Interaction({ g }: { g: Group }) {
  const path = GROUPS + '/' + g.id + '/interaction'
  const [offset, page] = useState(0)
  const [relation, more] = useState(0)
  const result = useQueryPath<Data>(path + '?' + params({ offset, relation_offset: relation }))
  const { disabled, run } = useAction()
  const d = result.data
  if (!d) return <Status query={result} />
  const statuses: Record<string, string> = {
    active: '生效中',
    pending: '待审核',
    rejected: '已驳回',
    revoked: '已撤销',
  }
  return (
    <>
      <section className="panel">
        <Toggle
          label="学习群友互动习惯"
          checked={d.controls.relations}
          disabled={disabled}
          onChange={(enabled) => run(() => post(path + '/switch', { key: 'relations', enabled }))}
          hint={d.learning ? '仅记录双方都允许学习的互动' : '画像或学习已关闭，暂停使用'}
        />
        <Toggle
          label="接受并使用反馈"
          checked={d.controls.feedback}
          disabled={disabled}
          onChange={(enabled) => run(() => post(path + '/switch', { key: 'feedback', enabled }))}
        />
      </section>
      <section className="panel stack">
        <h2>反馈审批</h2>
        {!d.feedback.length && <Empty title="暂无反馈" />}
        {d.feedback.map((i: Data) => (
          <div className="field-row" key={i.id}>
            <div>
              {i.label} · {i.status === 'active' && !d.controls.feedback ? '已暂停' : statuses[i.status]}
              <p className="muted small">
                {i.scope} · QQ {i.actor} · {stamp(i.at)}
              </p>
            </div>
            <div className="row">
              {Object.entries({ approve: '批准', reject: '驳回', revoke: '撤销' })
                .filter(([k]) => (k === 'revoke' ? i.status === 'active' : i.status === 'pending'))
                .map(([action, label]) => (
                  <button
                    key={action}
                    disabled={disabled || (action === 'approve' && !d.controls.feedback)}
                    onClick={() => run(() => post(path + '/feedback/' + i.id, { action }))}
                  >
                    {label}
                  </button>
                ))}
            </div>
          </div>
        ))}
        <Pager total={d.total} offset={offset} size={d.page_size} page={page} />
      </section>
      <section className="panel stack">
        <h2>直接互动习惯</h2>
        {d.relations.map((i: Data, n: number) => (
          <div className="field-row" key={n}>
            {i.label} · QQ {i.first} 与 {i.second} · {i.n} 次 · {i.days} 天
            <Badge>权重 {Math.round(i.weight * 100)}%</Badge>
          </div>
        ))}
        <Pager total={d.relation_total} offset={relation} size={d.page_size} page={more} />
      </section>
    </>
  )
}

function Runtime({ g }: { g: Group }) {
  const [days, range] = useState('1')
  const [scope, choose] = useState('group')
  const path = GROUPS + '/' + g.id + '/runtime'
  const result = useQueryPath<Data>(path + '?' + params({ days, scope }))
  const { run, disabled } = useAction()
  const d = result.data
  const labels = {
    memory_processing: '处理本群记忆',
    progress: '长时间处理时发送进度提醒',
    topics: '用直接引用补充记忆检索',
    freshness: '发送前检查讨论进展',
    recall: '按需回忆相关内容',
    relations: '学习群友互动习惯',
    feedback: '接受并使用反馈',
    quiet_memory: '提取低频群的长期记忆',
  }
  return (
    <>
      <div className="toolbar">
        <Choices
          label="统计时段"
          items={{ 1: '1 天', 7: '7 天', 30: '30 天' }}
          value={days}
          onChange={range}
        />
        <Choices
          label="统计范围"
          items={{ group: '本群', all: '全部授权群' }}
          value={scope}
          onChange={choose}
        />
        <button onClick={() => result.refetch()}>刷新统计</button>
      </div>
      {!d ? (
        <Status query={result} />
      ) : (
        <>
          <span className="muted small">
            {d.groups} 个群 · 北京时间 {stamp(d.start)} 至 {stamp(d.end)}
          </span>
          <Metrics
            values={{
              待压缩: d.backlog.pending,
              待重试: d.backlog.retry_batches,
              两小时内到期: d.backlog.urgent,
              实际接话: d.auto.sent,
              配图成功: d.stats.sticker.success,
              待审核: d.feedback.pending,
            }}
          />
          <section className="panel stack">
            <h2>任务与耗时</h2>
            <Grid
              rows={
                Object.entries({
                  chat: '聊天回复',
                  compression: '记忆压缩',
                  recall: '记忆召回',
                  sticker: '自动配图',
                }).map(([k, label]) => ({ label, ...d.stats[k] })) as Data[]
              }
              empty="暂无任务"
              columns={[
                { header: '任务', accessorKey: 'label' },
                { header: '次数', accessorKey: 'events' },
                { header: '成功', accessorKey: 'success' },
                {
                  header: '耗时 P95',
                  cell: ({ row }) => (row.original.latency?.samples ? row.original.latency.p95 + ' ms' : '—'),
                },
                { header: '超时', accessorKey: 'timeouts' },
                { header: '回退', accessorKey: 'fallbacks' },
              ]}
            />
          </section>
          <QwenPanel stats={d.stats} tasks={d.tasks} rollups={d.task_rollups} live={d.qwen_live} />
          <RuntimeDetails data={d} path={path} />
          <section className="panel">
            <h2>本群设置 · {g.name}</h2>
            <p className="muted small">设置只影响当前群。暂停记忆处理后仍收集消息，已有记忆照常到期。</p>
            {Object.entries(labels)
              .filter(([key]) => key !== 'memory_processing' || scope === 'group')
              .map(([key, label]) => (
                <Toggle
                  key={key}
                  label={label}
                  checked={d.settings.values[key]}
                  disabled={disabled}
                  hint={
                    d.settings.overrides.includes(key) ? (
                      <button
                        disabled={disabled}
                        onClick={() => run(() => post(path, { changes: { [key]: null } }))}
                      >
                        恢复跟随全局
                      </button>
                    ) : (
                      '跟随全局'
                    )
                  }
                  onChange={(value) => run(() => post(path, { changes: { [key]: value } }))}
                />
              ))}
            <RuntimeControls config={d.settings} path={path} />
          </section>
        </>
      )}
    </>
  )
}

function ClearMemory({ g }: { g: Group }) {
  const { disabled, run } = useAction()
  return (
    <div className="field-row">
      <span>分别清除本群共享的短期摘要或长期记忆。</span>
      <div className="row">
        {Object.entries({ short: '短期摘要与缓冲', long: '长期记忆库' }).map(([k, v]) => (
          <button
            className="danger"
            key={k}
            disabled={disabled}
            onClick={() => {
              if (confirm('清空「' + g.name + '」全部' + v + '？此操作不可恢复。'))
                void run(() => post(GROUPS + '/' + g.id + '/memories/clear-' + k, {}))
            }}
          >
            清空{v}
          </button>
        ))}
      </div>
    </div>
  )
}

function RuntimeDetails({ data: d, path }: { data: Data; path: string }) {
  const { disabled, run } = useAction()
  const m = d.memory
  const rate = (n: number | null) => (n == null ? '—' : n + '%')
  return (
    <div className="stack">
      <details className="panel">
        <summary>接话、交付与用户反馈</summary>
        <div className="stack">
          <Metrics
            values={{
              接话判断: d.auto.judged,
              判断通过: d.auto.judge_pass,
              实际接话: d.auto.sent,
              补充重答: d.auto.retry,
              过时取消: d.auto.cancel,
              配图审核拦截: d.sticker_blocked,
            }}
          />
          <Metrics
            values={{
              交付记录: d.delivery.events,
              已确认: d.delivery.success,
              自动接话: d.delivery.auto,
              记忆检索: d.delivery.searches,
              正向反馈: d.feedback.positive,
              负向与纠正: d.feedback.negative,
              不应接话: d.feedback.restrained,
              图片误选: d.feedback.not_sticker,
              称呼纠正: d.feedback.no_name,
            }}
          />
        </div>
      </details>
      {m && (
        <details className="panel">
          <summary>群记忆诊断 · 待修复 {m.pending} 项</summary>
          <div className="stack">
            <Metrics
              values={{
                待修复: m.pending,
                两小时内到期: m.urgent,
                短期成功率: rate(m.short_rate),
                首次入库率: rate(m.first_rate),
                重试: m.repair_attempts,
                已恢复: m.recovered,
                恢复率: rate(m.recovery_rate),
                耗尽: m.exhausted,
                过期: m.expired,
                索引覆盖率: rate(d.index.coverage),
                召回命中率: rate(d.stats.recall.success_rate),
              }}
            />
            {d.scope === 'group' ? (
              <>
                <p className="muted small">
                  手动与自动重试共用 {m.max_attempts} 次机会。提前重试只会在本群排队。
                </p>
                {m.jobs.map((i: Data, n: number) => (
                  <div className="field-row" key={n}>
                    <div>
                      待核对证据 · {i.reason} · 已尝试 {i.attempts} 次
                      <div className="muted small">{stamp(i.expires)} 到期</div>
                    </div>
                    {!i.ticket ? (
                      '最后一次已领取'
                    ) : i.due <= d.end ? (
                      '已排队'
                    ) : (
                      <button
                        disabled={disabled || !d.settings.values.memory_processing}
                        onClick={() =>
                          run(() => post(path + '/memory-retry', { ticket: i.ticket }), '已提前排队')
                        }
                      >
                        提前重试
                      </button>
                    )}
                  </div>
                ))}
              </>
            ) : (
              <p>切换到本群查看待修复明细。</p>
            )}
          </div>
        </details>
      )}
    </div>
  )
}

function RuntimeControls({ config: c, path }: { config: Data; path: string }) {
  const { run, disabled } = useAction()
  const modes: Record<string, string> = {
    auto: '自动探测',
    none: '关闭推理',
    template: '模板关闭思考',
    stream: '仅流式',
    default: '服务端默认',
  }
  const save = (key: string, value: number | string | null) =>
    run(() => post(path, { changes: { [key]: value } }))
  const reset = (key: string) =>
    c.overrides.includes(key) ? (
      <button type="button" disabled={disabled} onClick={() => save(key, null)}>
        跟随全局
      </button>
    ) : (
      <small className="muted">跟随全局</small>
    )
  function number(key: string, label: string) {
    const [min, max] = c.ranges[key]
    return (
      <form
        className="field-row"
        key={key + c.values[key]}
        onSubmit={(e) => {
          e.preventDefault()
          void save(key, Number(new FormData(e.currentTarget).get('value')))
        }}
      >
        <label className="row">
          {label}（{min} 至 {max}）
          <input
            className={s.delay}
            type="number"
            min={min}
            max={max}
            name="value"
            defaultValue={c.values[key]}
            required
            disabled={disabled}
          />
        </label>
        <div className="row">
          <button disabled={disabled}>应用</button>
          {reset(key)}
        </div>
      </form>
    )
  }
  return (
    <details>
      <summary>进度提示与辅助模型参数</summary>
      {number('group_delay', '进度提醒延迟（秒）')}
      <div className="field-row">
        上下文窗口
        <select
          aria-label="上下文窗口"
          value={c.values.context}
          disabled={disabled}
          onChange={(e) => save('context', Number(e.target.value))}
        >
          {c.contexts.map((v: number) => (
            <option key={v}>{v}</option>
          ))}
        </select>
        {reset('context')}
      </div>
      <div className="field-row">
        推理与流式输出
        <select
          aria-label="推理与流式输出"
          value={c.values.thinking}
          disabled={disabled}
          onChange={(e) => save('thinking', e.target.value)}
        >
          {c.thinking.map((v: string) => (
            <option key={v} value={v}>
              {modes[v] || v}
            </option>
          ))}
        </select>
        {reset('thinking')}
      </div>
      {Object.entries({ judge: '接话判断', sticker: '表情选择', url: '链接概括' }).map(([k, label]) => (
        <details key={k}>
          <summary>
            {label} · {c.values[k + '_seconds']} 秒
          </summary>
          {number(k + '_seconds', '超时秒数')}
          {number(k + '_input', '输入 Token 上限')}
          {number(k + '_output', '输出 Token 上限')}
        </details>
      ))}
    </details>
  )
}
