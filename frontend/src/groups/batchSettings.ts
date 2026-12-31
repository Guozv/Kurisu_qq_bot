import { BACKENDS, EAGERNESS, FREQUENCY, TIBO_SECTIONS } from './common'

export type Entry = {
  id: string
  values: Record<string, boolean | number | string | Record<string, boolean>> & {
    cs: Record<string, boolean>
  }
}
export type Snapshot = {
  items: Entry[]
  revision: string
  limits: Record<string, [number, number]>
  flags: Record<string, boolean>
}
export type Source = { id: string; name: string }
export type Catalog = { teams: Source[]; events: Source[] }
export type Draft = Record<string, string>
export type Field = {
  key: string
  label: string
  options?: Record<string, string>
  flags?: string[]
}
const toggle = { true: '开启', false: '关闭' }
const subscribe = { true: '订阅', false: '取消订阅' }
export const sections: { label: string; fields: Field[]; help: string }[] = [
  {
    label: '接话与配图',
    fields: [
      { key: 'auto_enabled', label: '主动接话', options: toggle, flags: ['chat', 'autoreply'] },
      { key: 'auto_level', label: '接话积极度', options: EAGERNESS },
      { key: 'cooldown', label: '回复冷却' },
      { key: 'check_interval', label: '判断间隔' },
      { key: 'sticker_enabled', label: '自动配图', options: toggle, flags: ['chat', 'sticker'] },
      { key: 'sticker_level', label: '配图频率', options: FREQUENCY },
    ],
    help: '只修改有填写的项目。关闭主动接话后，群友仍可 @ 机器人提问。',
  },
  {
    label: '模型与画像',
    fields: [
      { key: 'backend', label: '聊天后端', options: BACKENDS, flags: ['chat'] },
      { key: 'profiles', label: '使用群成员画像', options: toggle, flags: ['group_profiles'] },
      {
        key: 'learning',
        label: '自动学习新消息',
        options: toggle,
        flags: ['group_profiles', 'group_profile_learning'],
      },
    ],
    help: 'Qwen 分流仍需逐群授权。关闭画像会暂停学习，已有画像保留。',
  },
  {
    label: '链接概括',
    fields: [
      {
        key: 'url_enabled',
        label: '自动概括群内链接',
        options: toggle,
        flags: ['linkreader', 'url_auto_summary'],
      },
      { key: 'include_share_cards', label: '解析 QQ 分享卡片', options: toggle },
      { key: 'url_cooldown', label: '链接冷却' },
    ],
    help: '保留各群的域名黑名单。分享卡片设置只在链接概括开启时生效。',
  },
  {
    label: '订阅与推送',
    fields: [
      { key: 'tibo', label: 'Tibo 公告板块', options: TIBO_SECTIONS, flags: ['tibo'] },
      { key: 'steam', label: 'Steam 优惠推送', options: subscribe, flags: ['steam'] },
      { key: 'top20', label: '年度 Top 20', options: subscribe, flags: ['cs'] },
      { key: 'default_cs', label: '默认赛事订阅群', options: { true: '加入', false: '移出' }, flags: ['cs'] },
    ],
    help: 'Tibo 可选重置相关、GPT / Codex 动态或全部公告。修改默认赛事群会保留已有赛事和战队订阅。',
  },
  {
    label: '赛事与战队',
    fields: [],
    help: '可一次修改多项。已订阅的项目排在前面，目录外的项目可输入 HLTV 编号或链接。',
  },
]
const fixed = new Map(sections.flatMap((s) => s.fields).map((f) => [f.key, f]))
export const isSource = (key: string) => key.startsWith('event:') || key.startsWith('team:')

export function sourceNames(catalog?: Catalog) {
  const names = new Map<string, string>()
  for (const item of catalog?.events || []) names.set('event:' + item.id, item.name)
  for (const item of catalog?.teams || []) names.set('team:' + item.id, item.name)
  return names
}

export function fieldFor(key: string, names: Map<string, string>): Field {
  const regular = fixed.get(key)
  if (regular) return regular
  const [kind, id] = key.split(':')
  const name = names.get(key)
  const label = (kind === 'event' ? '赛事' : '战队') + (name ? ' ' + name : '') + ' #' + id
  return { key, label, options: subscribe, flags: ['cs'] }
}

export function current(item: Entry, key: string) {
  return String(isSource(key) ? (item.values.cs[key] ?? false) : item.values[key])
}

export function display(field: Field, value: string) {
  if (field.options === subscribe) return value === 'true' ? '已订阅' : '未订阅'
  if (field.key === 'default_cs') return value === 'true' ? '已加入' : '未加入'
  return field.options ? field.options[value] || value : value + ' 秒'
}

export function distribution(items: Entry[], field: Field) {
  const counts = new Map<string, number>()
  for (const item of items) {
    const key = current(item, field.key)
    counts.set(key, (counts.get(key) ?? 0) + 1)
  }
  if (isSource(field.key)) return '已订阅 ' + (counts.get('true') || 0) + ' / ' + items.length + ' 群'
  if (counts.size === 1) return '当前 ' + display(field, current(items[0], field.key))
  if (!field.options) {
    const values = [...counts.keys()].map(Number)
    return '当前 ' + Math.min(...values) + '–' + Math.max(...values) + ' 秒'
  }
  return [...counts].map(([v, n]) => display(field, v) + ' ' + n + ' 群').join(' · ')
}

// Empty controls are omitted. In particular, false and “follow global” are intentional edits.
export function prepare(snapshot: Snapshot, draft: Draft) {
  const changes: Record<string, unknown> = {}
  const cs: Record<string, boolean> = {}
  const errors: Record<string, string> = {}
  for (const [key, value] of Object.entries(draft)) {
    if (isSource(key)) cs[key] = value === 'true'
    else if (snapshot.limits[key]) {
      const [lo, hi] = snapshot.limits[key]
      const n = Number(value)
      if (!/^[0-9]+$/.test(value) || n < lo || n > hi) errors[key] = '请输入 ' + lo + '–' + hi + ' 的整数'
      changes[key] = n
    } else changes[key] = value === 'true' || value === 'false' ? value === 'true' : value
  }
  if (Object.keys(cs).length) changes.cs = cs
  const differences = snapshot.items.map((item) => ({
    item,
    keys: Object.keys(draft).filter(
      (key) => current(item, key) !== String(isSource(key) ? cs[key] : changes[key]),
    ),
  }))
  const affected = differences.filter((row) => row.keys.length).length
  return { changes, errors, differences, affected }
}
