import { EffectiveModels } from './modelCenter/EffectiveModels'
import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Download } from 'lucide-react'
import { apiUrl } from '../api'
import { Badge } from '../ui'
import { Line, Load, ListField, stamp, useAction, workspace, type Data } from './common'
import css from './system.module.css'

const base = workspace + 'reasoning/'
const labels: Record<string, string> = { question: '实质求问', casual: '普通闲聊', operation: '操作指令' }
const routes: Record<string, string> = {
  agent: '个人助手',
  local: '本地操作',
  ordinary: '普通回答',
  tool: '模型升档',
  explicit: '明确分析',
  image: '图片分析',
  followup: '延续追问',
  fixed: '固定档位',
  original: '原有模式',
}
const levels = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'XHigh', max: 'Max' }
const pct = (x?: number | null) => (x == null ? '—' : (100 * x).toFixed(1) + '%')

function Corrections({ rows, audience }: { rows: Data[]; audience?: string }) {
  const a = useAction()
  const groups = useAction('groups')
  return (
    <div>
      {rows.map((row) => {
        const scope = audience || row.audience
        const action = scope === 'private' ? a : groups
        const locked = action.disabled || (!audience && a.disabled)
        const correct = (intent: string | null) =>
          action.send(base + scope + '/correction', { id: row.id, intent }, undefined, '已更新纠正记录')
        return (
          <Line
            key={scope + '/' + row.id}
            title={
              (scope === 'private' ? '主人私聊' : '群 ' + scope) +
              ' · ' +
              labels[row.intent] +
              (row.correction ? ' → ' + labels[row.correction] : '')
            }
            detail={[
              stamp(row.at),
              routes[row.route],
              row.automatic ? '主动接话' : '',
              row.effort,
              row.millis != null ? row.millis + ' ms' : '',
              row.completed === false ? '未完成' : '',
            ]
              .filter(Boolean)
              .join(' · ')}
          >
            {Object.entries(labels).map(
              ([key, label]) =>
                key !== row.intent &&
                key !== row.correction && (
                  <button key={key} disabled={locked} onClick={() => correct(key)}>
                    改为{label}
                  </button>
                ),
            )}
            {row.correction && (
              <button disabled={locked} onClick={() => correct(null)}>
                撤销纠正
              </button>
            )}
          </Line>
        )
      })}
      {!rows.length && <p className="muted small">暂无记录</p>}
    </div>
  )
}

function Editor({ audience, data }: { audience: string; data: Data }) {
  const global = audience === 'default'
  const owner = audience === 'private'
  const a = useAction(global || owner ? 'system' : 'groups')
  const [draft, set] = useState<Data>({})
  const c = { ...data.config, ...draft }
  const t = data.stats
  const save = async (reset = false) => {
    const values = reset ? { reset: true } : { ...c, automatic: owner ? c.casual : c.automatic }
    const scope = global ? '全局默认' : owner ? '主人私聊' : '群 ' + audience
    if (await a.send(base + audience, values, '确定' + (reset ? '重置' : '更新') + scope + '的推理策略？'))
      set({})
  }
  return (
    <div className={css.columns}>
      <form
        className="panel stack"
        onSubmit={(event) => {
          event.preventDefault()
          save()
        }}
      >
        <header className="between">
          <h2>GPT 推理策略</h2>
          <Badge>{global ? '全局默认' : data.overridden ? '独立设置' : '跟随全局'}</Badge>
        </header>
        <EffectiveModels
          scope={global ? 'global' : owner ? 'private' : 'group:' + audience}
          tasks={owner ? ['private.chat', 'private.agent'] : ['chat.direct', 'chat.automatic']}
        />
        <ListField
          title="推理模式"
          disabled={a.disabled}
          options={{ smart: '智能分级', original: '原有模式', fixed: '固定档位' }}
          value={c.mode}
          onChange={(mode) => set({ ...draft, mode })}
        />
        {c.mode === 'original' ? (
          <p className="muted">
            使用<Link to="/system/models/chat">对话模型</Link>中的原有推理档位和响应时限。
          </p>
        ) : (
          <>
            {c.mode === 'smart' && (
              <p className="muted small">
                明确求问、图片排错可直接使用求问档。其他消息由模型根据任务决定是否升档。
              </p>
            )}
            {Object.entries({
              casual: '普通闲聊',
              deep: '实质求问',
              automatic: '主动接话',
              fixed: '固定推理档位',
            }).map(
              ([k, label]) =>
                (k === 'fixed') === (c.mode === 'fixed') &&
                !(owner && k === 'automatic') && (
                  <ListField
                    key={k}
                    title={label}
                    disabled={a.disabled}
                    value={c[k]}
                    options={levels}
                    onChange={(v) => set({ ...draft, [k]: v })}
                  />
                ),
            )}
            <label className="field">
              总等待上限（秒）
              <input
                disabled={a.disabled}
                type="number"
                min={60}
                max={300}
                required
                value={c.seconds}
                onChange={(e) => set({ ...draft, seconds: Number(e.target.value) })}
              />
            </label>
          </>
        )}
        <div className="row">
          <button type="submit" className="primary" disabled={a.disabled}>
            保存推理设置
          </button>
          <button type="button" disabled={a.disabled} onClick={() => save(true)}>
            {global ? '恢复推荐设置' : '跟随全局默认值'}
          </button>
        </div>
        <Link to={global || owner ? '/system/analytics' : '/groups/' + audience + '/advanced/runtime'}>
          调整进度提示时间
        </Link>
      </form>
      <section className="panel stack">
        <h2>近 7 天推理</h2>
        <p className="muted small">
          {global ? '仅汇总已授权群。' : ''}统计不含聊天正文，未上报的 Token 用量以横线显示。
        </p>
        <div className={css.stats}>
          {Object.entries({
            总轮次: t.turns,
            模型请求: t.requests,
            接口尝试: t.attempts,
            申请升档: t.upgrades,
            升档完成: t.upgraded_ok,
            已纠正: t.corrections,
          }).map(([k, n]) => (
            <div key={k}>
              <small>{k}</small>
              <strong>{n}</strong>
            </div>
          ))}
        </div>
        <p className="muted small">
          {Object.entries(labels)
            .map(([k, v]) => v + ' ' + (t.intents[k] || 0))
            .join(' · ')}
        </p>
        {t.levels.map((g: Data) => (
          <Line
            key={g.effort}
            title={g.effort + ' · ' + g.count + ' 次'}
            detail={
              '平均 ' +
              g.average_ms +
              ' ms · P95 ' +
              g.p95_ms +
              ' ms · 失败 ' +
              g.failed +
              ' 次 · 降档 ' +
              g.fallback +
              ' 次'
            }
          >
            <span className="small muted">{g.samples ? g.input + ' / ' + g.output + ' Token' : '—'}</span>
          </Line>
        ))}
        {!global && (
          <details>
            <summary>分类与纠正 · 最近 {t.recent.length} 轮</summary>
            <Corrections rows={t.recent} audience={audience} />
          </details>
        )}
      </section>
    </div>
  )
}
export function ReasoningEditor({ audience }: { audience: string }) {
  return <Load path={base + audience}>{(d) => <Editor key={audience} audience={audience} data={d} />}</Load>
}

function Deck({ data: d }: { data: Data }) {
  const [index, setIndex] = useState(() =>
    Math.max(
      0,
      d.items.findIndex((r: Data) => r.choice),
    ),
  )
  const a = useAction()
  const r = d.report
  const item = d.items[index]
  function next(labeled: boolean) {
    for (let i = 1; i <= d.items.length; i++) {
      const j = (index + i) % d.items.length
      if (Boolean(d.items[j].choice) === labeled) {
        setIndex(j)
        break
      }
    }
  }
  return (
    <section className="panel stack">
      <div className="between">
        <h2>小样本评测</h2>
        <Badge>{d.done} 条人工标注</Badge>
        {!!d.done && (
          <a
            download="labels.json"
            className="btn"
            href={apiUrl(
              base +
                'review/labels.json?partial=true&version=' +
                encodeURIComponent(d.version) +
                '&revision=' +
                d.revision,
            )}
          >
            <Download size={14} />
            导出标注
          </a>
        )}
      </div>
      {r ? (
        <>
          <div className={css.stats}>
            {Object.entries({
              回放样本: r.samples,
              求问召回率: pct(r.recall),
              闲聊误升档率: pct(r.casual_false_upgrade_rate),
              操作识别率: pct(r.operation_accuracy),
              失败: r.failed,
              跳过: r.skipped,
            }).map(([k, v]) => (
              <div key={k}>
                <small>{k}</small>
                <strong>{v}</strong>
              </div>
            ))}
          </div>
          <p className="muted small">
            {stamp(r.at)} · {r.model} · 规则命中 {r.shortcut_count} 条 · 模型调用 {r.model_calls} 次 · P50{' '}
            {r.model_p50_ms ?? '—'} ms · P95 {r.model_p95_ms ?? '—'} ms
          </p>
          {r.errors?.length > 0 && (
            <details>
              <summary>误判与未完成项 · {r.errors.length}</summary>
              {r.errors.map((it: Data, i: number) => (
                <Line
                  key={i}
                  title={it.text}
                  detail={
                    '标注 ' +
                    labels[it.expected] +
                    ' · 回放 ' +
                    (labels[it.predicted] || '未完成') +
                    ' · ' +
                    it.reason
                  }
                />
              ))}
            </details>
          )}
        </>
      ) : (
        <p className="muted">当前标注暂无回放结果。保留已有样本，可以只纠正日常分类。</p>
      )}
      {item && (
        <details>
          <summary>查看和修改样本</summary>
          <div className="stack">
            <small className="muted">
              第 {index + 1} / {d.items.length} 条 ·{' '}
              {item.scope === 'private' ? '私聊' : item.scope === 'auto' ? '主动接话' : '群聊'} ·{' '}
              {
                ({ plain: '文字', image: '附图', follow: '追问', quote: '引用' } as Record<string, string>)[
                  item.context
                ]
              }
            </small>
            <p>{item.text}</p>
            <div className="row">
              {[...Object.entries(labels), ['', '清除标注']].map(([key, label]) => (
                <button
                  key={key}
                  aria-pressed={item.choice === key}
                  disabled={a.disabled || item.choice === (key || null)}
                  onClick={() =>
                    a.send(
                      base + 'review/items',
                      { index, version: d.version, revision: d.revision, choice: key || null },
                      '修改后需要重新回放才会有评测结果。确认更新这条标注？',
                    )
                  }
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="row">
              <button disabled={!index || a.busy} onClick={() => setIndex(index - 1)}>
                上一条
              </button>
              <button disabled={index + 1 === d.items.length || a.busy} onClick={() => setIndex(index + 1)}>
                下一条
              </button>
              <button disabled={!d.done || a.busy} onClick={() => next(true)}>
                下一条已标
              </button>
              <button disabled={d.done === d.items.length || a.busy} onClick={() => next(false)}>
                下一条未标
              </button>
            </div>
          </div>
        </details>
      )}
    </section>
  )
}

function CorrectionPage({ data, offset, page }: { data: Data; offset: number; page: (n: number) => void }) {
  useEffect(() => {
    if (offset > 0 && !data.recent.length) page(Math.max(0, offset - 40))
  }, [data, offset, page])
  return <Corrections rows={data.recent} />
}

export function Reasoning({ tab }: { tab: string }) {
  const [offset, page] = useState(0)
  if (tab === 'review')
    return (
      <div className="stack">
        <Load path={base + 'review/items'}>{(d) => <Deck data={d} />}</Load>
        <Load path={base + 'review/corrections?offset=' + offset}>
          {(d) => (
            <section className="panel stack">
              <header className="between">
                <h2>日常纠错</h2>
                <Badge>{d.total} 条已纠正</Badge>
              </header>
              <p className="muted small">按北京时间定位，不保存聊天正文。修改记录不会自动切换推理策略。</p>
              <details>
                <summary>未纠正的私聊轮次</summary>
                <Corrections rows={d.recent_turns} />
              </details>
              <CorrectionPage data={d} offset={offset} page={page} />
              {d.total > 40 && (
                <div className="row">
                  <button disabled={offset === 0} onClick={() => page(offset - 40)}>
                    上一页
                  </button>
                  <button disabled={offset + 40 >= d.total} onClick={() => page(offset + 40)}>
                    下一页
                  </button>
                </div>
              )}
            </section>
          )}
        </Load>
      </div>
    )
  const owner = tab === 'private'
  return (
    <div className="stack">
      <div className="toolbar">
        <Link className={owner ? 'btn' : 'btn primary'} to="/system/models/reasoning">
          全局默认
        </Link>
        <Link className={owner ? 'btn primary' : 'btn'} to="/system/models/reasoning/private">
          主人私聊
        </Link>
      </div>
      <ReasoningEditor audience={owner ? 'private' : 'default'} />
    </div>
  )
}
