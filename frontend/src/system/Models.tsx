import { EffectiveModels } from './modelCenter/EffectiveModels'
import { useState } from 'react'
import { Link } from 'react-router-dom'
import { CheckCircle, Cpu, DatabaseZap, RefreshCw, TestTube2 } from 'lucide-react'
import { Badge, Empty, Switch } from '../ui'
import { defaults, Line, Links, Load, ListField, stamp, useAction, type Data } from './common'
import { ModelCenter } from './modelCenter'
import { Reasoning } from './Reasoning'
import { qwenTextNotice } from '../qwenText'
import css from './system.module.css'

export const levels = { low: 'Low', medium: 'Medium', high: 'High', xhigh: 'XHigh', max: 'Max' }
const original = { provider_default: '模型默认', ...levels }
const chats = { deepseek: 'DeepSeek', gpt: 'GPT' }
const errors: Record<string, string> = {
  queue_timeout: '排队超时',
  prepare_error: '请求准备失败',
  context_limit: '上下文超限',
  bad_request: '请求参数错误',
  stale: '内容过时',
  skipped: '已跳过',
  connect_failed: '连接失败',
  connect_timeout: '连接超时',
  first_timeout: '首段超时',
  generation_timeout: '生成超时',
  incomplete_stream: '输出提前结束',
  thinking_limit: '思考超限',
  bad_shape: '响应格式错误',
  candidate: '候选项越界',
  unsafe_output: '输出含隐私信息',
  probe_failed: '合成测试未通过',
  input_limit: '输入超限',
  invalid_json: '解码失败',
  network: '网络异常',
  timeout: '超时',
  rate_limit: '上游繁忙',
  busy: '并发已满',
  server: '服务异常',
  invalid: '结果校验失败',
  auth: '授权失败',
  model: '模型未找到',
  unconfigured: '服务未配置',
  request_too_large: '输入或上下文超限（HTTP 413）',
  http: '请求错误',
  paused: '已暂停',
  privacy: '脱敏未通过',
  foreground: '优先处理前台请求',
  truncated: '输出截断',
  empty: '未返回正文',
}

function General({ data: d }: { data: Data }) {
  const a = useAction()
  const [draft, set] = useState<Data>({})
  const config = { ...d.reasoning, ...draft }
  const catalog = d.models.items || {}
  return (
    <div className={css.columns}>
      <section className="panel">
        <h2 className="row">
          <Cpu size={16} />
          默认对话模型
        </h2>
        <EffectiveModels tasks={['chat.direct', 'chat.automatic']} />
        <EffectiveModels scope="private" tasks={['private.chat', 'private.agent']} />
        {['default', 'private'].map((scope) => {
          const title = scope === 'private' ? '主人私聊' : '全局默认'
          const options: Record<string, string> =
            scope === 'default' ? chats : { default: '跟随全局', ...chats }
          return (
            <Line
              key={scope}
              title={title}
              detail={scope === 'private' ? '私聊由个人助手处理' : '独立指定模型的群不受影响'}
            >
              <select
                aria-label={title}
                disabled={a.disabled}
                value={d.backend[scope]}
                onChange={(e) =>
                  a.execute(
                    'ui.model.backend',
                    { scope: scope === 'default' ? 'global' : scope, backend: e.target.value },
                    '将' + title + '切换为「' + options[e.target.value] + '」？',
                  )
                }
              >
                {Object.entries(options).map(([v, name]) => (
                  <option key={v} value={v}>
                    {name}
                  </option>
                ))}
              </select>
            </Line>
          )
        })}
        <details className={css.additional}>
          <summary>原有模式的推理强度与响应时限</summary>
          <form
            className="stack"
            onSubmit={(e) => {
              e.preventDefault()
              a.execute('ui.model.reasoning', config, '更新原有模式的推理档位和响应时限？').then((saved) => {
                if (saved) set({})
              })
            }}
          >
            <ListField
              title="私聊与明确提问"
              options={original}
              value={config.direct}
              onChange={(direct) => set({ ...draft, direct })}
            />
            <ListField
              title="主动接话"
              options={original}
              value={config.automatic}
              onChange={(automatic) => set({ ...draft, automatic })}
            />
            <label className="field">
              等待上限（秒，包含排队）
              <input
                type="number"
                min={60}
                max={300}
                required
                value={config.seconds}
                onChange={(e) => set({ ...draft, seconds: Number(e.target.value) })}
              />
            </label>
            <button className="primary" disabled={a.disabled}>
              保存推理参数
            </button>
          </form>
        </details>
        <details className={css.additional}>
          <summary className="danger-text">清空私聊记忆</summary>
          <button
            className="danger"
            disabled={a.disabled}
            onClick={() =>
              a.execute(
                'ui.private.reset',
                {},
                '确认清空主人私聊的聊天记忆和图片缓存？此操作无法撤销，群聊不受影响。',
              )
            }
          >
            清空主人私聊记忆
          </button>
        </details>
      </section>
      <section className="panel">
        <header className="between">
          <h2>GPT 模型</h2>
          <button
            disabled={a.disabled}
            onClick={() =>
              a.execute('ui.refresh', { kind: 'models', force: true }, undefined, '已读取模型目录')
            }
          >
            <RefreshCw size={14} />
            刷新模型
          </button>
        </header>
        <p className="small muted">
          {d.models.error || '上次读取 ' + stamp(d.models.at)} · 使用 GPT 的群和私聊共用此模型
        </p>
        {catalog.models?.map((m: Data) => (
          <Line key={m.id} title={m.name} detail={m.id}>
            {catalog.selected === m.id ? (
              <Badge tone="ok">
                <CheckCircle size={13} />
                使用中
              </Badge>
            ) : (
              <button
                disabled={a.disabled || !catalog.connected}
                onClick={() =>
                  a.execute('ui.model.select', { model: m.id }, '将共用模型切换到「' + m.name + '」？')
                }
              >
                使用
              </button>
            )}
          </Line>
        ))}
        {!catalog.models?.length && (
          <Empty
            title="还没有模型目录"
            detail="连接 ChatGPT 后，点击刷新模型。"
            action={<Link to="/accounts">查看账号</Link>}
          />
        )}
      </section>
    </div>
  )
}

function Hybrid({ data: h }: { data: Data }) {
  const a = useAction()
  const [today, choose] = useState(true)
  const r = h.runtime || {}
  const stats = today ? h.today : h.total
  const ready = r.configured && r.available
  const paused =
    r.blocked ||
    r.paused_until > Date.now() / 1000 ||
    Object.values<number>(r.paused_tasks || {}).some((v) => v > Date.now() / 1000)
  const state = !r.available
    ? '服务未启用'
    : !r.configured
      ? '尚未配置'
      : !h.enabled
        ? '已关闭'
        : paused
          ? '部分暂停'
          : r.last_error_at > (r.last_success || 0)
            ? '上次请求失败'
            : r.last_success
              ? '可用'
              : '待检测'
  return (
    <div className={css.columns}>
      <section className="panel">
        <div className="between">
          <h2 className="row">
            <DatabaseZap size={17} />
            Qwen 分流
          </h2>
          <Badge tone={paused || state === '上次请求失败' ? 'warn' : ready && h.enabled ? 'ok' : 'muted'}>
            {state}
          </Badge>
        </div>
        <EffectiveModels tasks={['chat.judge', 'link.summary', 'sticker.choose']} />
        <Line title="允许群聊分流" detail="只作用于已选择混合模式的群。关闭后保留各群配置。">
          <Switch
            checked={h.enabled}
            label="允许群聊分流"
            disabled={a.disabled || !r.available}
            onChange={(enabled) =>
              a.execute(
                'ui.hybrid.enabled',
                { enabled },
                enabled
                  ? '按各群原文或脱敏设置重新启用已选择混合模式的群？' + qwenTextNotice
                  : '暂停全部群聊分流，保留每个群的配置？',
              )
            }
          />
        </Line>
        <p className="small muted">
          {qwenTextNotice} <Link to="/system/analytics">查看分任务完成率、排队与回退</Link>
        </p>
        <Line
          title={r.model || '辅助模型'}
          detail={
            r.last_error
              ? '最近异常 · ' + stamp(r.last_error_at) + ' ' + (errors[r.last_error] || r.last_error)
              : '最近成功 · ' + stamp(r.last_success)
          }
        >
          <Badge>{r.active ? '处理中 ' + r.active : '空闲'}</Badge>
          <span className="small muted">{r.last_ms == null ? '—' : r.last_ms + ' ms'}</span>
        </Line>
        <div className="toolbar">
          {['models', 'inference'].map((kind, i) => (
            <button
              disabled={!ready || a.disabled}
              key={kind}
              onClick={() =>
                a.execute(
                  'ui.hybrid.check',
                  { kind },
                  i ? '仅向辅助模型发送固定测试文字，继续？' : undefined,
                  '检测已完成',
                )
              }
            >
              {i ? <TestTube2 size={14} /> : <RefreshCw size={14} />}
              {i ? '测试推理' : '测试连接'}
            </button>
          ))}
          <button
            disabled={a.disabled || !paused || !ready}
            onClick={() => a.execute('ui.hybrid.resume', {}, '清除分流暂停状态？')}
          >
            恢复分流
          </button>
        </div>
        <div className={css.additional}>
          {Object.entries<string>(h.labels).map(([key, label]) => {
            const until = r.paused_tasks?.[key]
            const detail =
              until > Date.now() / 1000
                ? '暂停至 ' + stamp(until)
                : r.recovering?.includes(key)
                  ? '等待合成测试'
                  : r.half_open?.includes(key)
                    ? '等待试运行'
                    : null
            const count = stats.tasks?.[key]
            return (
              <Line
                key={key}
                title={label}
                detail={detail || (count ? '成功 ' + count.success + ' / ' + count.total : '暂无样本')}
              >
                {r.constraints?.[key] !== undefined && (
                  <Badge>{r.constraints[key] ? '输出约束已验证' : '本地校验'}</Badge>
                )}
                {detail && ['judge', 'url', 'sticker'].includes(key) && (
                  <button
                    disabled={!ready || a.disabled || !!r.blocked}
                    onClick={() => a.execute('ui.hybrid.resume', { kind: key }, '恢复「' + label + '」？')}
                  >
                    恢复
                  </button>
                )}
              </Line>
            )
          })}
        </div>
      </section>
      <section className="panel">
        <header className="between">
          <h2>模型调用</h2>
          <div className="row">
            <button aria-pressed={today} onClick={() => choose(true)}>
              今日
            </button>
            <button aria-pressed={!today} onClick={() => choose(false)}>
              累计
            </button>
          </div>
        </header>
        {Object.entries({
          attempts: '分流请求',
          success: '成功',
          failed: '失败',
          gpt: '回退 GPT',
          deepseek: '回退 DeepSeek',
          busy: '并发已满',
          avg_ms: '平均耗时',
          p95_ms: 'P95 耗时',
          input: '输入 Token',
          output: '输出 Token',
        }).map(([k, title]) => (
          <Line key={k} title={title}>
            <strong>
              {stats[k] === null || stats[k] === undefined
                ? '—'
                : stats[k] + (k.endsWith('_ms') ? ' ms' : '')}
            </strong>
          </Line>
        ))}
        {Object.keys(stats.reasons || {}).length > 0 && (
          <p className="small muted">
            {Object.entries(stats.reasons)
              .map(([k, n]) => (errors[k] || k) + ' ' + n)
              .join(' · ')}
          </p>
        )}
        <p className="small subtle">北京时间统计，手动测试不计入分流调用。</p>
      </section>
    </div>
  )
}
export function Models({ part, tab }: { part: string; tab: string }) {
  return (
    <>
      <Links
        label="模型设置"
        links={{
          '/system/models': '任务路由',
          '/system/models/providers': '提供方与型号',
          '/system/models/usage': '用量与限额',
          '/system/models/chat': '对话模型',
          '/system/models/hybrid': 'Qwen 分流',
          '/system/models/reasoning': '推理分级',
          '/system/models/reasoning/review': '分类评测与纠错',
        }}
      />
      {part === 'reasoning' ? (
        <Reasoning tab={tab} />
      ) : part === 'hybrid' || part === 'chat' ? (
        <Load path={defaults}>
          {(d) => (part === 'hybrid' ? <Hybrid data={d.hybrid} /> : <General data={d} />)}
        </Load>
      ) : (
        <ModelCenter part={part} />
      )}
    </>
  )
}
