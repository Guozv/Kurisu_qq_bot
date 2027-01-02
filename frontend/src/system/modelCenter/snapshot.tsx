import { Badge } from '../../ui'

type Status = 'ready' | 'unavailable' | 'unknown' | 'disabled' | 'limited' | 'unconfigured'
type ScopeKind = 'global' | 'group' | 'source' | 'rule' | 'private'
export type Provider = {
  id: string
  name: string
  status: Status
  detail: string
  selected: string
  at: number | null
  models: {
    id: string
    name: string
    vision: boolean | null
    context_length: number | null
    credit_multiplier: number | null
    verified: string[]
    failed?: string[]
  }[]
}
export type Fallback = 'original' | 'stop' | 'wait' | 'backup'
export type Policy = {
  provider: string
  model: string
  effort: string
  fallback: Fallback
  backup_provider: string
  backup_model: string
  seconds: number | null
  input_limit: number | null
  output_limit: number | null
}
export type ProviderOption = {
  provider: string
  enabled: boolean
  reason: string
  models: { id: string; name: string; usable: boolean; reason: string }[]
}
export type Task = {
  editable?: boolean
  read_only_reason?: string
  writable_module?: 'groups' | 'agent' | 'relay' | 'stickers' | 'system'
  policy?: Policy
  fallback_modes?: Fallback[]
  explicit?: boolean
  options?: ProviderOption[]
  id: string
  name: string
  module: string
  description: string
  scope: ScopeKind
  role: string
  capabilities: string[]
  providers: string[]
  provider: string
  model: string
  effort: string
  fallback: string
  origin: string
  override: boolean
  overrides: number
  status: Status
  reason: string
  usage: {
    calls: number
    failures: number
    fallbacks: number
    input: number | null
    output: number | null
    p95_ms: number | null
  } | null
}
export type Snapshot = {
  phase: number
  revision: string
  history?: { revision: number; at: number; summary: string; revertible: boolean }[]
  scope: string
  scopes: { id: string; name: string; kind: ScopeKind }[]
  providers: Provider[]
  tasks: Task[]
  days: 1 | 7 | 30
  limits: { id: string; name: string; value: number | null; unit: string; detail: string; href: string }[]
}
export const scopeKinds = {
  global: '全局',
  private: '主人私聊',
  group: '群聊',
  source: '来源群',
  rule: '转发规则',
}
const statuses = {
  ready: ['就绪', 'ok'],
  unavailable: ['不可用', 'danger'],
  unknown: ['待确认', 'muted'],
  disabled: ['已关闭', 'muted'],
  limited: ['受限', 'warn'],
  unconfigured: ['未配置', 'warn'],
} as const
export function StatusBadge({ value }: { value: Status }) {
  const [label, tone] = statuses[value] ?? statuses.unknown
  return <Badge tone={tone}>{label}</Badge>
}
const capabilities: Record<string, string> = {
  text: '文本',
  vision: '视觉',
  tools: '工具调用',
  web: '联网',
  json: '结构化输出',
  embedding: '向量',
  speech: '语音',
  generation: '生成',
}
export const capability = (key: string) => capabilities[key] || key

export function scopeLabel(scope: Snapshot['scopes'][number]) {
  const { name, kind, id } = scope
  if (kind === 'global' || kind === 'private') return name
  const suffix = id.slice(kind.length + 1)
  return scopeKinds[kind] + ' · ' + name + (name.includes(suffix) ? '' : ' · ' + suffix)
}
export const canManage = (data: Snapshot) => data.phase >= 2 && !!data.revision
export const qoderCaps = (data: Snapshot) => ({
  daily: data.limits.find((l) => l.id === 'qoder_daily')?.value,
  hourly: data.limits.find((l) => l.id === 'qoder_hourly')?.value,
})
