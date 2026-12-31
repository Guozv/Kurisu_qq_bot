import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Badge, Empty } from '../ui'
import { Content } from './Materials'
import {
  Choice,
  intakeModels,
  Jobs,
  Metrics,
  modelLabel,
  models,
  Options,
  origins,
  outboundModels,
  signals,
  signed,
  stamp,
  useRelay,
} from './shared'
import type { Fields, Material } from './types'
import css from './relay.module.css'

function Probe() {
  const { act, writable } = useRelay()
  return (
    <button type="button" disabled={!writable} onClick={() => void act('probe', {}, '提交模型连接探测？')}>
      测试模型连接
    </button>
  )
}
export function Models() {
  const { data, writable, act, group } = useRelay()
  const { quota: q, v2: v } = data
  const g = q.gpt
  const numbers = [
    ['intake_preview_limit', '入库图片预览上限', 1, 5],
    ['intake_batch_size', '入库单批素材数', 1, 4],
    ['outbound_preview_limit', '出库图片预览上限', 1, 5],
    ['max_auto_age_hours', '自动投递最大年龄（小时）', 1, 72],
    ['gpt_daily_limit', 'GPT 日请求上限', 0, 1000],
    ['gpt_hourly_limit', 'GPT 小时请求上限', 0, 100],
  ] as const
  const flags = [
    ['enabled', '启用 V2 双阶段筛选'],
    ['independent_review', '独立复评，隐藏初评结果'],
    ['use_preferences', '参考审美偏好，最多 2 正 2 负样例'],
  ] as const
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h3>今日额度 · {q.day} 北京时间</h3>
          <Badge tone={v.paused ? 'warn' : 'ok'}>
            {v.paused ? '评分已暂停' : '配置 v' + v.config_version}
          </Badge>
        </div>
        <Metrics
          items={{
            'GPT 今日': g.requests + ' / ' + g.daily_limit,
            'GPT 本小时': g.hourly_requests + ' / ' + g.hourly_limit,
            'GPT 输入 / 输出 Token': g.input_tokens + ' / ' + g.output_tokens,
            'GPT 平均耗时': g.avg_ms + ' ms',
            'GPT 失败': g.failures,
            'Qwen 请求': q.qwen.requests,
            缓存命中: q.total_cache_hits,
            复评积压: q.pending_outbound,
          }}
        />
        {!!g.recover_at && <p className="warn-text">已达本地限额，预计 {stamp(g.recover_at)} 恢复。</p>}
        <details>
          <summary>模型调用来源</summary>
          {q.by_origin.map((r, i) => (
            <div key={i} className="field-row">
              {modelLabel(r.model)} · {origins[r.origin] || r.origin}
              <span>
                {r.requests} 次请求 · {r.failures} 次失败 · {r.hits} 条缓存命中 · {r.input_tokens} /{' '}
                {r.output_tokens} tokens
              </span>
            </div>
          ))}
          <p className="muted">缓存复用不计入模型请求。这里的上限由本地配置，账号真实余额不可见。</p>
        </details>
      </section>
      <form
        className="panel stack"
        key={v.config_version}
        onSubmit={async (e) => {
          e.preventDefault()
          const form = new FormData(e.currentTarget)
          const settings = {
            intake_model: form.get('intake_model'),
            default_outbound_model: form.get('default_outbound_model'),
            gpt_reasoning_effort: form.get('gpt_reasoning_effort'),
            ...Object.fromEntries(flags.map(([k]) => [k, form.has(k)])),
            ...Object.fromEntries(numbers.map(([k]) => [k, Number(form.get(k))])),
            source_intake_models: Object.fromEntries(
              data.sources.map((s) => [s.gid, form.get('ov_' + s.gid)]).filter(([, value]) => value),
            ),
          }
          await act(
            'v2_settings',
            { settings, confirmed: true },
            '保存模型与额度设置？在途任务会重新校验配置与授权。',
          )
        }}
      >
        <div className="between">
          <h3>评分配置</h3>
          <div className="row">
            <Probe />
            <button
              type="button"
              disabled={!writable}
              onClick={() =>
                void act(
                  'pause_scoring',
                  { paused: !v.paused },
                  v.paused ? '恢复自动评分？' : '暂停自动评分？',
                )
              }
            >
              {v.paused ? '恢复评分' : '暂停评分'}
            </button>
          </div>
        </div>
        <fieldset disabled={!writable} className={'stack ' + css.settings}>
          <div className="row">
            {flags.map(([key, title]) => (
              <label key={key}>
                <input type="checkbox" name={key} defaultChecked={v[key]} />
                {title}
              </label>
            ))}
          </div>
          <div className={css.fields}>
            <label className="field">
              入库模型
              <select name="intake_model" defaultValue={v.intake_model}>
                <Options values={intakeModels} />
              </select>
            </label>
            <label className="field">
              默认出库模型
              <select name="default_outbound_model" defaultValue={v.default_outbound_model}>
                <Options values={outboundModels} />
              </select>
            </label>
            <label className="field">
              GPT 推理强度
              <select name="gpt_reasoning_effort" defaultValue={v.gpt_reasoning_effort}>
                <Options values={{ low: '低', medium: '中', high: '高' }} />
              </select>
            </label>
            {numbers.map(([key, title, min, max]) => (
              <label className="field" key={key}>
                {title}
                <input type="number" required name={key} defaultValue={v[key]} min={min} max={max} />
              </label>
            ))}
          </div>
          {!!data.sources.length && (
            <details>
              <summary>来源群入库模型覆盖 · {data.sources.length} 个来源</summary>
              <div className={css.fields}>
                {data.sources.map((s) => (
                  <label className="field" key={s.gid}>
                    {group(s.gid, true)}
                    <select name={'ov_' + s.gid} defaultValue={v.source_intake_models?.[s.gid] || ''}>
                      <Options values={{ '': '跟随全局', ...intakeModels }} />
                    </select>
                  </label>
                ))}
              </div>
            </details>
          )}
        </fieldset>
        <div className="between">
          <span className="muted small">Qwen 初评与复评失败时自动重试，不会改用 GPT。</span>
          <button className="primary" disabled={!writable}>
            保存设置
          </button>
        </div>
      </form>
      <Jobs />
    </>
  )
}

export function Preferences() {
  const {
    data: { preferences: p },
    writable,
    act,
  } = useRelay()
  const t = p.totals
  return (
    <>
      <section className="panel stack">
        <h3>审美偏好与反馈</h3>
        <Metrics
          items={{
            '喜欢 / 顶级好屎': t.positive + ' / ' + t.top_tier,
            不喜欢: t.negative,
            人工评分: t.manual_scored,
            分类纠错: t.wrong_category,
            初评平均误差: p.intake_mae,
            复评平均误差: p.outbound_mae,
          }}
        />
        <p className="muted">
          最近 {p.total} 条反馈中，{p.with_category} 条有分类，{p.with_intake_score}{' '}
          条已关联初评。偏好样例检索不额外请求 GPT。
        </p>
      </section>
      <div className={css.grid}>
        <section className="panel">
          <h3>分类偏好</h3>
          {p.by_category.map((c) => (
            <div key={c.category} className="field-row">
              <div>
                <b>{c.category}</b>
                <p className="muted small">
                  喜欢 {c.positive} · 不喜欢 {c.negative} · 人工均分 {c.manual_avg ?? '—'}
                </p>
              </div>
              <Badge>{c.like_rate == null ? '—' : c.like_rate + '%'}</Badge>
            </div>
          ))}
          {!p.by_category.length && <Empty title="暂无分类偏好" />}
        </section>
        <section className="panel">
          <h3>最近反馈</h3>
          {p.recent.map((r) => (
            <div key={r.id} className="field-row">
              <div>
                <b>{signals[r.signal]}</b> {r.corrected_category || r.category} {r.manual_score ?? ''}
                <p className="muted small">
                  {stamp(r.at)} {r.note}
                </p>
              </div>
              <button
                disabled={!writable}
                onClick={() => void act('remove_feedback', { id: r.id }, '撤销该条反馈？')}
              >
                撤销
              </button>
            </div>
          ))}
          {!p.recent.length && <Empty title="暂无反馈" />}
        </section>
      </div>
    </>
  )
}
export function Compare() {
  const {
    data: { compare: c },
  } = useRelay()
  const pct = (n?: number) => (n == null ? '—' : n + '%')
  return (
    <>
      <section className="panel stack">
        <h3>模型对照</h3>
        <Metrics
          items={{
            配对素材: c.paired_count,
            'Qwen 均分': c.qwen_avg,
            'GPT 均分': c.gpt_avg,
            'Qwen 人工一致率': pct(c.qwen_agreement),
            'GPT 人工一致率': pct(c.gpt_agreement),
          }}
        />
        <h3>差值分布 · GPT − Qwen</h3>
        <Metrics items={c.diff_bins} />
        <p className="muted">
          仅统计已有配对结果。需要补评时，请在<Link to="/relay/library">素材库</Link>单独确认请求。
        </p>
      </section>
      <div className={css.grid}>
        {[c.qwen_high_gpt_low, c.gpt_high_qwen_low].map((rows, i) => (
          <section key={i} className="panel">
            <h3>{i ? 'GPT 高 / Qwen 低' : 'Qwen 高 / GPT 低'}</h3>
            {rows.map((r) => (
              <div className="field-row" key={r.item_id}>
                <div>
                  <b>
                    {r.qwen_cat} → {r.gpt_cat}　差值 {signed(r.diff)}
                  </b>
                  <p>
                    Qwen {r.qwen_score} · {r.qwen_reason}
                  </p>
                  <p>
                    GPT {r.gpt_score} · {r.gpt_reason}
                  </p>
                </div>
              </div>
            ))}
            {!rows.length && <Empty title="暂无显著分歧样本" />}
          </section>
        ))}
      </div>
      {!!c.category_mismatches.length && (
        <div className="panel">
          <h3>常见分类差异</h3>
          {c.category_mismatches.map((r) => (
            <div className="field-row" key={r.pair}>
              {r.pair}
              <Badge>{r.count} 次</Badge>
            </div>
          ))}
        </div>
      )}
    </>
  )
}

function Samples({ items }: { items: Material[] }) {
  return items.length ? (
    items.map((i) => <Content item={i} key={i.id} />)
  ) : (
    <p className="muted">未选中素材</p>
  )
}
const votes: Fields = { a: '选 A', b: '选 B', both: '都好', neither: '都不好' }
const modelKeys = ['qwen', 'gpt'] as const
export function Blind() {
  const { data, group, writable, act } = useRelay()
  const { blind: b, probe } = data
  const { pool, current, results } = b
  const sources = data.sources.filter((s) => s.enabled && s.models)
  const [history, setHistory] = useState('')
  const scope = b.history_source
    ? group(b.history_source, true) + ' 的暂存和新消息'
    : '已获授权来源群的新消息'
  const authorized = b.history_source ? sources.some((s) => s.gid === b.history_source) : !!sources.length
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h3>Qwen 与 GPT 盲测</h3>
          <Badge>
            {b.model
              ? '已选 ' + models[b.model]
              : results
                ? '待选模型'
                : current
                  ? '请投票'
                  : b.running
                    ? '盲测中'
                    : b.ready
                      ? '已暂停'
                      : '未开始'}
          </Badge>
        </div>
        <div className="row">
          <progress aria-label="盲测投票进度" max={b.total} value={b.voted} />
          已投票 {b.voted} / {b.total} · 已生成 {b.ready} 组 · 待投 {b.ready - b.voted} 组
        </div>
        {b.report && <p>{b.report}</p>}
        {!results && (
          <>
            <p>
              取样范围 · {scope}
              。两组只比较选材和分类，盲测期间不投递消息。图片需来源群单独授权和模型视觉支持。
            </p>
            {pool && (
              <p>
                可筛选 {pool.available} · 等待重试 {pool.waiting} · 范围外历史 {pool.history} · 等待满 30 秒{' '}
                {pool.settling}
              </p>
            )}
            {!!b.retry_at && <p>下次自动重试 {stamp(b.retry_at)}</p>}
            {b.ready < b.total && (
              <div className="row">
                {authorized && !b.running && (
                  <button
                    className="primary"
                    disabled={!writable}
                    onClick={() =>
                      void act(
                        'blind_start',
                        { history_source: b.history_source || undefined, confirmed: true },
                        '将' + scope + '提交给 Qwen 和 GPT，确认开始？',
                      )
                    }
                  >
                    {b.ready ? '继续对比' : '开始对比'}
                  </button>
                )}
                {!!sources.length && (
                  <>
                    <Choice
                      label="取样来源群"
                      value={history}
                      change={setHistory}
                      options={{
                        '': '选择历史来源',
                        ...Object.fromEntries(sources.map((s) => [s.gid, group(s.gid, true)])),
                      }}
                    />
                    <button
                      disabled={!writable || !history}
                      onClick={() =>
                        void act(
                          'blind_start',
                          { history_source: history, confirmed: true },
                          '保留已有组和投票，后续仅将 ' +
                            group(history, true) +
                            ' 的新增与暂存素材（含补拉历史）交给 Qwen 和 GPT？',
                        )
                      }
                    >
                      从暂存库取样
                    </button>
                  </>
                )}
                <Link to="/relay/sources">管理来源群与补拉历史</Link>
              </div>
            )}
          </>
        )}
        <div className="between">
          <span className="muted small">
            {probe.detail} {probe.available && (probe.vision ? 'Qwen 支持图片' : 'Qwen 仅支持文字')}
          </span>
          <Probe />
        </div>
      </section>
      {current && (
        <section className="panel stack" key={current.id}>
          <h3>
            第 {b.voted + 1} 组 {current.images_omitted && '· 仅比较文字'}
          </h3>
          <div className={css.grid}>
            {(['a', 'b'] as const).map((side) => (
              <div className="stack" key={side}>
                <strong>
                  方案 {side.toUpperCase()}　{current[side].category}
                </strong>
                <Samples items={current[side].items} />
              </div>
            ))}
          </div>
          <details open={!current.a.items.length && !current.b.items.length}>
            <summary>本轮全部候选 · {current.items.length} 条</summary>
            <Samples items={current.items} />
          </details>
          <div className="row">
            {Object.entries(votes).map(([vote, label]) => (
              <button
                key={vote}
                disabled={!writable}
                onClick={() => void act('vote', { id: current.id, vote })}
              >
                {label}
              </button>
            ))}
          </div>
        </section>
      )}
      {results && (
        <section className="panel stack">
          <h3>
            盲测结果 · 都好 {results.both} 组 · 都不好 {results.neither} 组 · 选择一致 {results.same} 组
          </h3>
          <div className={css.grid}>
            {modelKeys.map((key) => {
              const m = results[key]
              return (
                <div className="stack" key={key}>
                  <h3>
                    {models[key]} · 胜出 {m.wins} 组
                  </h3>
                  <p>
                    平均 {m.ms} ms · P95 {m.p95} ms · 调用 {m.calls} 次 · 错误 {m.errors} 次 ·{' '}
                    {m.tokens == null ? '未返回用量' : m.tokens + ' tokens'} · 预计每天 {m.daily} 次
                  </p>
                  <button
                    disabled={!writable || b.model === key}
                    onClick={() =>
                      void act(
                        'select_model',
                        { model: key, confirmed: true },
                        '选择 ' + models[key] + ' 将停用自动规则并取消待发消息，确认继续？',
                      )
                    }
                  >
                    {b.model === key ? '已选' : '选择'} {models[key]}
                  </button>
                </div>
              )
            })}
          </div>
          {!!results.examples?.length && (
            <details>
              <summary>复盘分歧与双差样本</summary>
              {results.examples.map((r) => (
                <div key={r.id}>
                  <h3>当时投票 · {votes[r.vote] || models[r.vote]}</h3>
                  <div className={css.grid}>
                    {modelKeys.map((k) => (
                      <div key={k}>
                        <strong>
                          {models[k]} · {r[k].category}
                        </strong>
                        <p>{r[k].reason}</p>
                        <Samples items={r[k].items} />
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </details>
          )}
        </section>
      )}
      <Jobs />
    </>
  )
}
