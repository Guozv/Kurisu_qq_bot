import { createContext, useContext, type ReactNode } from 'react'
import { Badge } from '../ui'
import type { Fields, RelayData, Task } from './types'
import css from './relay.module.css'

export const root = '/api/workspace/relay'
export const kinds: Fields = { forward: '合并转发', image: '图片' }
export const lanes: Fields = { fun: '屎', art: '涩图' }
export const categories = Object.values(lanes)
export const reviewLabels = { pending: '待核', skipped: '已跳过' }
// Only older responses omit the server's normalized display category.
export function categoryLabel(value?: string) {
  if (
    !value ||
    [
      '普通内容',
      '普通日常',
      '普通图片',
      '普通照片',
      '普通截图',
      '壁纸',
      '反应表情',
      '单纯情绪表达',
      '反应动图',
      '无法辨认',
      '无法分类',
      '未评分',
      '未分类',
    ].includes(value)
  )
    return ''
  return [
    '涩图',
    '瑟图',
    '插画',
    '二次元插画',
    '艺术创作',
    '写真',
    '成人Cosplay',
    '公开成人写真',
    '写真待核',
  ].includes(value)
    ? lanes.art
    : lanes.fun
}
export const models: Fields = { qwen: 'Qwen', gpt: 'GPT' }
export const intakeModels = { ...models, paused: '暂停评分' }
export const outboundModels = {
  gpt: 'GPT 独立复评',
  qwen: 'Qwen 独立复评',
  local: '本地规则',
  manual: '人工审核',
}
export const signals: Fields = {
  like: '喜欢',
  dislike: '不喜欢',
  top_tier: '顶级好屎',
  not_funny: '没槽点',
  needs_context: '缺少上下文',
  wrong_category: '分类修正',
  manual_score: '人工评分',
  exclude: '排除',
}
export const origins: Fields = {
  live: '实时',
  history: '历史',
  manual: '人工重评',
  mixed: '混合批次',
  repair: '历史补分',
  reassessment: '隔离重评',
}
export const stages: Fields = { intake: '初评', outbound: '复评', delivery: '投递', context: '上下文' }
export const statuses: Fields = {
  review_pending: '待核',
  skipped: '已跳过',
  collected: '已采集',
  archived: '已归档',
  pending_intake: '等待初评',
  intake_done: '初评完成',
  pending_context: '等待上下文',
  pending_outbound: '等待复评',
  outbound_done: '复评完成',
  pending_delivery: '等待投递',
  in_outbox: '已入发件箱',
  sending: '发送中',
  sent: '已确认发送',
  partial_sent: '部分成功',
  intake_below: '初评未达标',
  category_mismatch: '超出规则范围',
  missing_context: '缺少上下文',
  outbound_below: '复评未达标',
  duplicate: '重复素材',
  waiting_quota: '等待额度',
  waiting_intake_quota: '等初评额度',
  waiting_outbound_quota: '等复评额度',
  waiting_delivery_quota: '目标群限流',
  waiting_vision: '等视觉恢复',
  model_unavailable: '模型不可用',
  excluded: '已排除',
  revoked: '授权已撤销',
  expired: '已过期',
  delivery_failed: '投递失败',
  delivery_uncertain: '送达未知',
  review_only: '仅供审阅',
  waiting_manual: '待人工审核',
  cancelled: '已取消',
  paused: '已暂停',
}
const otherStatus: Fields = {
  picked: '已选中',
  queued: '已排队',
  pending: '待发送',
  running: '处理中',
  done: '已完成',
  failed: '失败',
  uncertain: '送达未知',
  trial: '试运行',
  prefiltered: '预筛跳过',
  qwen_error: 'Qwen 出错',
  gpt_error: 'GPT 出错',
  working: '工作中',
  idle: '空闲',
  offline: '离线',
}
export function Status({ value }: { value: string }) {
  const tone = ['done', 'sent', 'working', 'outbound_done', 'intake_done'].includes(value)
    ? 'ok'
    : [
          'uncertain',
          'delivery_failed',
          'delivery_uncertain',
          'failed',
          'offline',
          'model_unavailable',
          'gpt_error',
          'qwen_error',
        ].includes(value)
      ? 'danger'
      : [
            'review_pending',
            'partial_sent',
            'missing_context',
            'waiting_manual',
            'waiting_vision',
            'waiting_quota',
            'paused',
          ].includes(value)
        ? 'warn'
        : value.startsWith('pending') || ['running', 'sending', 'queued'].includes(value)
          ? 'info'
          : 'muted'
  return <Badge tone={tone}>{statuses[value] || otherStatus[value] || value}</Badge>
}
const formatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai',
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  hour12: false,
})
export function stamp(at?: number) {
  return at ? formatter.format(at * 1000) : '—'
}
export function signed(value: number) {
  return value > 0 ? '+' + value : String(value)
}
export function modelLabel(key?: string) {
  return key && (models[key] || (key === 'local' ? '本地规则' : key === 'manual' ? '人工审核' : key))
}
export function queryPath(path: string, values: Fields) {
  const params = new URLSearchParams(Object.entries(values).filter(([, value]) => value))
  return root + '/' + path + '?' + params
}
export function canRetry(task: Task) {
  if (!task.id || task.excluded || task.paused || (task.lease_until || 0) > Date.now() / 1000) return false
  if (task.stage === 'delivery') return task.status === 'delivery_failed'
  return (
    [
      'model_unavailable',
      'missing_context',
      'waiting_vision',
      'waiting_quota',
      'waiting_intake_quota',
      'waiting_outbound_quota',
    ].includes(task.status) ||
    (task.status === 'pending_' + task.stage && !!task.last_error_code)
  )
}
export type WriteResult = { message: string }
type RelayContextValue = {
  data: RelayData
  writable: boolean
  pending: boolean
  group: (id: string, full?: boolean) => string
  act: <T extends WriteResult = WriteResult>(
    action: string,
    body: object,
    confirmation?: string,
  ) => Promise<T | undefined>
}
export const RelayContext = createContext<RelayContextValue | null>(null)
export function useRelay() {
  const context = useContext(RelayContext)
  if (!context) throw new Error('缺少搬屎模块状态')
  return context
}
export function Options({ values }: { values: Fields }) {
  return Object.entries(values).map(([v, label]) => (
    <option key={v} value={v}>
      {label}
    </option>
  ))
}
export function Choice({
  label,
  value,
  options,
  change,
}: {
  label: string
  value: string
  options: Fields
  change: (v: string) => void
}) {
  return (
    <select aria-label={label} value={value} onChange={(e) => change(e.target.value)}>
      <Options values={options} />
    </select>
  )
}
export function Targets({
  label,
  groups,
  selected,
  change,
}: {
  label: string
  groups: Fields
  selected: string[]
  change: (ids: string[]) => void
}) {
  return (
    <fieldset className={css.choices}>
      <legend>
        {label} · {selected.length}/10
      </legend>
      {Object.entries(groups).map(([id, text]) => (
        <label key={id}>
          <input
            type="checkbox"
            checked={selected.includes(id)}
            disabled={selected.length >= 10 && !selected.includes(id)}
            onChange={(e) => change(e.target.checked ? [...selected, id] : selected.filter((v) => v !== id))}
          />
          {text}
        </label>
      ))}
      {!Object.keys(groups).length && <span className="muted">暂无已授权的群聊</span>}
    </fieldset>
  )
}
export function destinations(data: RelayData, except?: string) {
  return Object.fromEntries(
    data.groups
      .filter((g) => g.joined && g.allowed && g.id !== except)
      .map((g) => [g.id, g.name + ' · ' + g.id]),
  )
}
export function Pager({
  page,
  size,
  total,
  change,
}: {
  page: number
  size: number
  total: number
  change: (value: number) => void
}) {
  return (
    <div className="row">
      <button disabled={!page} onClick={() => change(page - 1)}>
        上一页
      </button>
      <span className="small muted">
        第 {page + 1} / {Math.max(1, Math.ceil(total / size))} 页
      </span>
      <button disabled={(page + 1) * size >= total} onClick={() => change(page + 1)}>
        下一页
      </button>
    </div>
  )
}
export function Metrics({ items }: { items: Record<string, ReactNode> }) {
  return (
    <dl className={css.metrics}>
      {Object.entries(items).map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>{value ?? '—'}</dd>
        </div>
      ))}
    </dl>
  )
}
export function Jobs() {
  const { data } = useRelay()
  const names: Fields = {
    backfill: '历史补拉',
    probe: '模型探测',
    trial: '规则试运行',
    compression: '图片压缩',
  }
  return (
    <section className="panel">
      <h3>后台任务</h3>
      {data.jobs.map((j, i) => (
        <div className="field-row" key={i}>
          <div>
            <b>{names[j.action] || j.action}</b>{' '}
            <span className="small muted">
              {stamp(j.at)} · {j.message}
            </span>
          </div>
          <Status value={j.status} />
        </div>
      ))}
      {!data.jobs.length && <p className="muted">暂无后台任务</p>}
    </section>
  )
}
