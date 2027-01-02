import { useState } from 'react'
import {
  capability,
  scopeKinds,
  scopeLabel,
  type Policy,
  type Task,
  type Snapshot,
  type ProviderOption,
} from './snapshot'
import css from './editor.module.css'

export type EditableTask = Task & Required<Pick<Task, 'options' | 'policy' | 'fallback_modes'>>
export type Draft = { task: string; scopes: string[]; policy: Policy | null }
const fallbackNames = {
  original: '沿用原策略',
  stop: '停止本次任务',
  wait: '等待重试',
  backup: '指定备用模型',
}
const efforts: Record<string, Record<string, string>> = {
  gpt: {
    provider_default: '模型默认',
    low: 'Low',
    medium: 'Medium',
    high: 'High',
    xhigh: 'XHigh',
    max: 'Max',
  },
  deepseek: { enabled: '开启思考', disabled: '关闭思考' },
}
const supportsOutput = (provider: string) => provider === 'deepseek' || provider === 'qwen'
const optionLabel = ({ name, id }: { name: string; id: string }) =>
  name && name !== id ? name + ' · ' + id : id
function allowed(options: ProviderOption[], provider: string, model: string) {
  const option = options.find((o) => o.provider === provider)
  return (
    option?.enabled &&
    (model ? option.models.some((m) => m.id === model && m.usable) : provider !== 'qoder_cn')
  )
}

function ModelChoice({
  backup = false,
  data,
  task,
  provider,
  model,
  onChange,
}: {
  backup?: boolean
  data: Snapshot
  task: EditableTask
  provider: string
  model: string
  onChange: (provider: string, model: string) => void
}) {
  const prefix = backup ? '备用' : ''
  const current = task.options.find((o) => o.provider === provider)
  const explicit = provider === 'qoder_cn'
  const selected = current?.models.find((m) => m.id === model)
  const info = data.providers.find((p) => p.id === provider)
  const detail = info?.models.find((m) => m.id === (model || info.selected))
  const reason = current?.reason || selected?.reason
  return (
    <>
      <div className={css.pair}>
        <label className="field">
          {prefix}提供方
          <select
            aria-label={prefix + '提供方'}
            value={provider}
            onChange={(e) => onChange(e.target.value, '')}
            required
          >
            {!current && (
              <option value={provider} disabled>
                {provider || '选择提供方'}
              </option>
            )}
            {task.options.map((o) => (
              <option key={o.provider} value={o.provider} disabled={!o.enabled}>
                {data.providers.find((p) => p.id === o.provider)?.name || o.provider}
                {!o.enabled && ' · ' + (o.reason || '不可用')}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          {prefix}型号
          <select
            aria-label={prefix + '型号'}
            value={model}
            disabled={!current?.enabled}
            required={explicit}
            onChange={(e) => onChange(provider, e.target.value)}
          >
            <option value="" disabled={explicit}>
              {explicit ? '选择已验证型号' : '跟随提供方默认'}
            </option>
            {model && !selected && (
              <option value={model} disabled>
                {model} · 当前不可用
              </option>
            )}
            {current?.models.map((m) => (
              <option key={m.id} value={m.id} disabled={!m.usable}>
                {optionLabel(m)}
                {!m.usable && ' · ' + (m.reason || '不可用')}
              </option>
            ))}
          </select>
        </label>
      </div>
      {detail && (
        <div className="row small muted">
          {detail.context_length != null && (
            <span>上下文 {detail.context_length.toLocaleString()} Token</span>
          )}
          {detail.vision != null && <span>{detail.vision ? '支持视觉输入' : '不支持视觉输入'}</span>}
          {detail.credit_multiplier != null && <span>标称积分倍率 {detail.credit_multiplier}×</span>}
          {!!detail.verified?.length && <span>已验证 {detail.verified.map(capability).join('、')}</span>}
        </div>
      )}
      {reason && <p className="small warn-text">{reason}</p>}
    </>
  )
}

function ScopeChoices({
  options,
  ids,
  select,
}: {
  options: Snapshot['scopes']
  ids: string[]
  select: (ids: string[]) => void
}) {
  const [text, setText] = useState('')
  const shown = options.filter((s) => scopeLabel(s).toLowerCase().includes(text.trim().toLowerCase()))
  const union = Array.from(new Set([...ids, ...shown.map((s) => s.id)]))
  return (
    <div className={css.scopes}>
      <div className="toolbar">
        <input
          type="search"
          aria-label="筛选目标范围"
          value={text}
          placeholder="按名称或编号筛选"
          onChange={(e) => setText(e.target.value)}
        />
        <button
          type="button"
          disabled={union.length > 100 || union.length === ids.length}
          onClick={() => select(union)}
        >
          选择匹配项
        </button>
        <button type="button" disabled={!ids.length} onClick={() => select([])}>
          清空
        </button>
        <span className="small muted">已选 {ids.length} / 100</span>
      </div>
      <div className={css.targets} role="group" aria-label="目标范围">
        {shown.map((s) => (
          <label key={s.id}>
            <input
              type="checkbox"
              checked={ids.includes(s.id)}
              disabled={ids.length >= 100 && !ids.includes(s.id)}
              onChange={(e) => select(e.target.checked ? [...ids, s.id] : ids.filter((id) => id !== s.id))}
            />
            {scopeLabel(s)}
          </label>
        ))}
        {!shown.length && <p className="small muted">没有匹配的范围</p>}
      </div>
    </div>
  )
}
export function PolicyEditor({
  task,
  data,
  preview,
}: {
  task: EditableTask
  data: Snapshot
  preview: (draft: Draft) => void
}) {
  const [policy, set] = useState(task.policy)
  const [reset, inherit] = useState(false)
  const [local, chooseLocal] = useState(data.scope !== 'global')
  const [targets, select] = useState(data.scope === 'global' ? [] : [data.scope])
  const options = data.scopes.filter((s) => s.kind === task.scope && s.kind !== 'global')
  const scopes = local ? targets : ['global']
  const all = task.scope !== 'global' && data.scope === 'global' && options.length > 0
  const { provider, model, backup_provider, backup_model, fallback } = policy
  const backup = fallback === 'backup'
  const maxSeconds = provider === 'qoder_cn' || (backup && backup_provider === 'qoder_cn') ? 180 : 300
  const valid =
    reset ||
    (task.fallback_modes.includes(fallback) &&
      allowed(task.options, provider, model) &&
      (!backup || allowed(task.options, backup_provider, backup_model)))
  const canReset = task.explicit || scopes.some((id) => id !== data.scope)
  const update = (values: Partial<Policy>) => set({ ...policy, ...values })
  return (
    <form
      className="stack"
      onSubmit={(e) => {
        e.preventDefault()
        if (scopes.length && valid && (!reset || canReset))
          preview({ task: task.id, scopes, policy: reset ? null : policy })
      }}
    >
      <div className="between">
        <h3>生效范围</h3>
        {all ? (
          <div className="row">
            <button
              type="button"
              aria-pressed={!local}
              onClick={() => {
                chooseLocal(false)
                inherit(false)
              }}
            >
              全局默认
            </button>
            <button
              type="button"
              aria-pressed={local}
              onClick={() => {
                chooseLocal(true)
                inherit(false)
              }}
            >
              指定{scopeKinds[task.scope]}
            </button>
          </div>
        ) : (
          <span className="muted small">{local ? scopeKinds[task.scope] : '全局默认'}</span>
        )}
      </div>
      {local ? (
        <ScopeChoices
          options={options}
          ids={targets}
          select={(ids) => {
            select(ids)
            if (!task.explicit && ids.every((id) => id === data.scope)) inherit(false)
          }}
        />
      ) : (
        task.overrides > 0 && (
          <p className="small muted">当前有 {task.overrides} 处局部覆盖，请核对预览中的实际影响。</p>
        )
      )}
      {canReset && (
        <label className="row">
          <input type="checkbox" checked={reset} onChange={(e) => inherit(e.target.checked)} />
          恢复继承，移除所选范围的独立路由
        </label>
      )}
      {!reset && (
        <>
          <ModelChoice
            data={data}
            task={task}
            provider={provider}
            model={model}
            onChange={(next, id) =>
              update(
                next === provider
                  ? { model: id }
                  : {
                      provider: next,
                      model: id,
                      effort: '',
                      output_limit: supportsOutput(next) ? policy.output_limit : null,
                    },
              )
            }
          />
          <div className={css.pair}>
            {efforts[provider] && (
              <label className="field">
                推理强度
                <select
                  aria-label="推理强度"
                  value={policy.effort}
                  onChange={(e) => update({ effort: e.target.value })}
                >
                  <option value="">沿用当前策略</option>
                  {Object.entries(efforts[provider]).map(([value, label]) => (
                    <option key={value} value={value}>
                      {label}
                    </option>
                  ))}
                </select>
              </label>
            )}
            <label className="field">
              失败时
              <select
                aria-label="失败时"
                value={fallback}
                onChange={(e) =>
                  update({
                    fallback: e.target.value as Policy['fallback'],
                    backup_provider: '',
                    backup_model: '',
                  })
                }
              >
                {task.fallback_modes.map((k) => (
                  <option key={k} value={k}>
                    {fallbackNames[k]}
                  </option>
                ))}
              </select>
            </label>
          </div>
          {backup && (
            <ModelChoice
              backup
              data={data}
              task={task}
              provider={backup_provider}
              model={backup_model}
              onChange={(backup_provider, backup_model) => update({ backup_provider, backup_model })}
            />
          )}
          <div className={css.bounds}>
            {(
              [
                ['seconds', '超时（秒）', 1, maxSeconds],
                ['input_limit', '输入上限（估算 Token）', 256, 1048576],
                ['output_limit', '输出上限（Token）', 8, 16384],
              ] as const
            ).map(
              ([key, label, min, max]) =>
                (key !== 'output_limit' || supportsOutput(provider)) && (
                  <label className="field" key={key}>
                    {label}
                    <input
                      type="number"
                      value={policy[key] ?? ''}
                      placeholder="沿用默认"
                      min={min}
                      max={max}
                      onChange={(e) =>
                        update({ [key]: e.target.value === '' ? null : e.target.valueAsNumber })
                      }
                    />
                  </label>
                ),
            )}
          </div>
          <p className="small muted">输入超出预算时不发送本次请求，不会截断工具参数或系统指令。</p>
        </>
      )}
      <div className="between">
        <span className="small muted">预览后再确认保存</span>
        <button className="primary" disabled={!scopes.length || !valid || (reset && !canReset)}>
          预览变更
        </button>
      </div>
    </form>
  )
}
