import { useEffect, useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { ChevronRight, Search } from 'lucide-react'
import { Badge, Empty, Modal, Split } from '../../ui'
import {
  scopeKinds,
  scopeLabel,
  capability,
  StatusBadge,
  type Provider,
  type Snapshot,
  type Task,
} from './snapshot'
import { useRouteEditor, HistoryButton } from './Changes'
import css from './models.module.css'

const efforts: Record<string, string> = {
  smart: '智能分级',
  provider_default: '模型默认',
  enabled: '开启',
  disabled: '关闭',
  low: 'Low',
  medium: 'Medium',
  high: 'High',
  xhigh: 'XHigh',
  max: 'Max',
}
const effort = (task: Task) => efforts[task.effort] || task.effort || '—'
const hasOverride = (task: Task) => task.override || task.overrides > 0
const abnormal = (task: Task) => ['unavailable', 'limited', 'unconfigured'].includes(task.status)
const initial = { search: '', module: '', provider: '', overrides: false, abnormal: false }
const screenSize = '(max-width:1119px)'

function RoutingDetail({
  task,
  catalog,
  edit,
  usage,
}: {
  task: Task
  catalog: Map<string, Provider>
  edit: ReactNode
  usage?: string
}) {
  const provider = catalog.get(task.provider)
  const policy = task.policy
  const reason = task.reason || task.read_only_reason || (task.status !== 'ready' && provider?.detail)
  return (
    <div className="stack">
      <div className="between">
        <span className="small muted">
          {task.module}
          {task.module !== scopeKinds[task.scope] && ' · ' + scopeKinds[task.scope]}
        </span>
        <StatusBadge value={task.status} />
      </div>
      <p className="muted">{task.description}</p>
      {edit}
      {usage && (
        <Link className="small" to={usage}>
          查看此任务用量 ↗
        </Link>
      )}
      {reason && <p className={'notice ' + (abnormal(task) ? css.warning : '')}>{reason}</p>}
      <dl className={css.properties}>
        <dt>提供方</dt>
        <dd>{provider?.name || task.provider || '—'}</dd>
        <dt>型号</dt>
        <dd className="mono">{task.model || '—'}</dd>
        <dt>推理强度</dt>
        <dd>{effort(task)}</dd>
        <dt>回退策略</dt>
        <dd>{task.fallback || '—'}</dd>
        {policy?.fallback === 'backup' && (
          <>
            <dt>备用模型</dt>
            <dd>
              {catalog.get(policy.backup_provider)?.name || policy.backup_provider} ·{' '}
              {policy.backup_model || '提供方默认'}
            </dd>
          </>
        )}
        {policy?.seconds != null && (
          <>
            <dt>超时</dt>
            <dd>{policy.seconds} 秒</dd>
          </>
        )}
        {policy?.input_limit != null && (
          <>
            <dt>输入上限</dt>
            <dd>{policy.input_limit.toLocaleString('zh-CN')} Token（估算）</dd>
          </>
        )}
        {policy?.output_limit != null && (
          <>
            <dt>输出上限</dt>
            <dd>{policy.output_limit.toLocaleString('zh-CN')} Token</dd>
          </>
        )}
        <dt>配置来源</dt>
        <dd>{task.origin || '—'}</dd>
        {task.overrides > 0 && (
          <>
            <dt>局部覆盖</dt>
            <dd>{task.overrides} 处</dd>
          </>
        )}
      </dl>
      {task.capabilities.length > 0 && (
        <div className="row">
          <span className="muted small">所需能力</span>
          {task.capabilities.map((key) => (
            <Badge key={key}>{capability(key)}</Badge>
          ))}
        </div>
      )}
      <dl className={css.properties}>
        {task.providers.length > 0 && (
          <>
            <dt>候选提供方</dt>
            <dd>{task.providers.map((id) => catalog.get(id)?.name || id).join('、')}</dd>
          </>
        )}
        <dt>运行服务</dt>
        <dd>{task.role || '—'}</dd>
        <dt>任务标识</dt>
        <dd className="mono">{task.id}</dd>
      </dl>
    </div>
  )
}

export function TaskRoutes({ data }: { data: Snapshot }) {
  const [params, navigate] = useSearchParams()
  const [filters, set] = useState(initial)
  const [mobile, setMobile] = useState(() => matchMedia(screenSize).matches)
  useEffect(() => {
    const media = matchMedia(screenSize)
    const update = () => setMobile(media.matches)
    media.addEventListener('change', update)
    return () => media.removeEventListener('change', update)
  }, [])
  const catalog = new Map(data.providers.map((p) => [p.id, p]))
  const modules = Array.from(new Set(data.tasks.map((t) => t.module)))
  const providers = Array.from(new Set(data.tasks.map((t) => t.provider).filter(Boolean)))
  const search = filters.search.trim().toLowerCase()
  const tasks = data.tasks.filter(
    (t) =>
      (!filters.module || t.module === filters.module) &&
      (!filters.provider || t.provider === filters.provider) &&
      (!filters.overrides || hasOverride(t)) &&
      (!filters.abnormal || abnormal(t)) &&
      (!search ||
        [t.id, t.name, t.description, t.module, t.provider, catalog.get(t.provider)?.name, t.model]
          .join(' ')
          .toLowerCase()
          .includes(search)),
  )
  const requested = params.get('task')
  const missing = requested && !data.tasks.some((t) => t.id === requested)
  const selected = tasks.find((t) => t.id === requested) ?? (mobile || missing ? undefined : tasks[0])
  function select(task?: string) {
    const next = new URLSearchParams(params)
    if (task) next.set('task', task)
    else next.delete('task')
    navigate(next, { replace: true })
  }
  const editor = useRouteEditor(selected, data)
  const detail = selected && (
    <RoutingDetail
      task={selected}
      edit={editor.button}
      catalog={catalog}
      usage={
        data.phase >= 5
          ? '/system/models/usage?' + new URLSearchParams({ scope: data.scope, task: selected.id })
          : undefined
      }
    />
  )
  return (
    <div className={css.layout}>
      <div className={css.filters}>
        <select
          aria-label="查看范围"
          value={data.scope}
          onChange={(e) => navigate({ scope: e.target.value })}
        >
          {Object.entries(scopeKinds).map(([id, label]) => {
            const options = data.scopes.filter((s) => s.kind === id)
            return (
              options.length > 0 && (
                <optgroup key={id} label={label}>
                  {options.map((s) => (
                    <option key={s.id} value={s.id}>
                      {scopeLabel(s)}
                    </option>
                  ))}
                </optgroup>
              )
            )
          })}
        </select>
        <label className={css.search}>
          <Search size={15} />
          <input
            type="search"
            aria-label="搜索任务或型号"
            placeholder="搜索任务或型号"
            value={filters.search}
            onChange={(e) => set({ ...filters, search: e.target.value })}
          />
        </label>
        <select
          aria-label="筛选模块"
          value={filters.module}
          onChange={(e) => set({ ...filters, module: e.target.value })}
        >
          <option value="">全部模块</option>
          {modules.map((m) => (
            <option key={m} value={m}>
              {m}
            </option>
          ))}
        </select>
        <select
          aria-label="筛选提供方"
          value={filters.provider}
          onChange={(e) => set({ ...filters, provider: e.target.value })}
        >
          <option value="">全部提供方</option>
          {providers.map((id) => (
            <option key={id} value={id}>
              {catalog.get(id)?.name || id}
            </option>
          ))}
        </select>
        <button
          aria-pressed={filters.overrides}
          onClick={() => set({ ...filters, overrides: !filters.overrides })}
        >
          仅看覆盖
        </button>
        <button
          aria-pressed={filters.abnormal}
          onClick={() => set({ ...filters, abnormal: !filters.abnormal })}
        >
          仅看异常
        </button>
      </div>
      {missing && (
        <div role="status" className="notice between">
          <span>当前范围没有此任务</span>
          <button
            onClick={() => {
              set(initial)
              select()
            }}
          >
            查看全部任务
          </button>
        </div>
      )}
      <Split
        detail={
          selected &&
          (mobile ? (
            <Modal drawer title={selected.name} onClose={() => select()}>
              {detail}
            </Modal>
          ) : (
            <aside className="detail" aria-label="任务详情">
              <header>
                <h2>{selected.name}</h2>
                {selected.explicit && <Badge tone="info">独立配置</Badge>}
              </header>
              <div className="detail-body" key={selected.id}>
                {detail}
              </div>
            </aside>
          ))
        }
      >
        <section className="panel flush">
          <header className={css.summary}>
            <h2>任务路由</h2>
            <span role="status" className="muted small">
              {tasks.length === data.tasks.length
                ? '共 ' + tasks.length
                : tasks.length + ' / ' + data.tasks.length}{' '}
              项
            </span>
            <HistoryButton data={data} />
            {Object.values(filters).some(Boolean) && (
              <button className="quiet" onClick={() => set(initial)}>
                清空筛选
              </button>
            )}
          </header>
          {tasks.length === 0 ? (
            <Empty title={data.tasks.length ? '没有匹配的任务' : '此范围暂无任务'} />
          ) : (
            <table className={css.routes} aria-label="任务路由">
              <thead>
                <tr>
                  <th>任务 / 模块</th>
                  <th>提供方 / 型号</th>
                  <th className={css.extra}>推理 / 来源</th>
                  <th>状态</th>
                </tr>
              </thead>
              <tbody>
                {tasks.map((t) => (
                  <tr key={t.id} aria-selected={selected === t} onClick={() => select(t.id)}>
                    <td>
                      <button className={css.task} aria-current={selected === t || undefined}>
                        {t.name}
                      </button>
                      <small>
                        {t.module}
                        {hasOverride(t) && (
                          <span className={css.override}>
                            {' '}
                            · 覆盖{t.overrides > 0 ? ' ' + t.overrides : ''}
                          </span>
                        )}
                      </small>
                    </td>
                    <td>
                      {catalog.get(t.provider)?.name || t.provider || '—'}
                      <small className="mono truncate" title={t.model}>
                        {t.model || '—'}
                      </small>
                    </td>
                    <td className={css.extra}>
                      {effort(t)}
                      <small className="truncate" title={t.origin}>
                        {t.origin || '—'}
                      </small>
                    </td>
                    <td>
                      <div className={css.state}>
                        <StatusBadge value={t.status} />
                        <ChevronRight size={15} />
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      </Split>
      {editor.dialog}
    </div>
  )
}
