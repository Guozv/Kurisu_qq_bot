import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import {
  ArrowRight,
  Check,
  ChevronRight,
  CircleAlert,
  CircleCheck,
  CircleDot,
  Clock3,
  Hourglass,
  Inbox,
  ListChecks,
  Mail,
  PencilLine,
  Plus,
  RefreshCw,
  Server,
  ShieldCheck,
  TriangleAlert,
  type LucideIcon,
} from 'lucide-react'
import { useQueryPath } from '../api'
import { Badge, Empty, ErrorState, Loading, Modal, PageHeader, useNotify } from '../ui'
import { entries, groupPages, taskPath, type Entry } from '../navigation'
import css from './workbench.module.css'

type Job = { id: string; title: string; kind: string; state: string; updated: number }
type Snapshot = {
  now: number
  network: string
  local: string
  owner: boolean
  restarts: string[]
  background_errors: string[]
  expired?: number
  issues?: number
  vector_files?: boolean
  vector_ready?: boolean | null
  incomplete: string[]
  groups?: number
  counts: Record<string, number>
  attention: Record<string, number>
  relay: Record<string, number> | null
  jobs: Job[]
  recent: { action: string; state: string; created_at: number }[]
}
type Tone = 'ok' | 'muted' | 'warn' | 'danger' | 'info'
type Alert = {
  title: string
  description: string
  action: string
  path: string
  icon: LucideIcon
  tone: Tone
}
type Health = { label: string; tone: Tone }

const network: Record<string, Health> = {
  healthy: { label: '正常', tone: 'ok' },
  paused: { label: '已暂停', tone: 'warn' },
  stale: { label: '待复查', tone: 'warn' },
  failed: { label: '连接异常', tone: 'danger' },
}
const local: Record<string, Health> = {
  recent: { label: '近期可用', tone: 'ok' },
  off: { label: '未启用', tone: 'muted' },
  configured: { label: '已配置', tone: 'muted' },
  paused: { label: '部分暂停', tone: 'warn' },
  failed: { label: '需检查', tone: 'danger' },
}
const kinds: Record<string, string> = {
  research: '深度研究',
  read: '资料阅读',
  workflow: '多步委托',
  patrol: '定时巡查',
  watch: '持续监控',
  github: '仓库监控',
  schedule: '定时任务',
  goal: '长期目标',
}
const states: Record<string, [string, Tone]> = {
  queued: ['等待执行', 'info'],
  running: ['执行中', 'info'],
  awaiting: ['待确认', 'warn'],
  paused: ['已暂停', 'muted'],
  done: ['已完成', 'ok'],
  failed: ['失败', 'danger'],
  cancelled: ['已取消', 'muted'],
  uncertain: ['待核对', 'warn'],
  expired: ['已过期', 'muted'],
}
const actions: Record<string, string> = {
  'ui.refresh': '刷新目录',
  'ui.group.access': '调整群授权',
  'ui.group.autoreply': '更新自动接话',
  'ui.group.batch': '批量修改群设置',
  'ui.group.subscription': '修改群订阅',
  'ui.group.backend': '调整群模型',
  'ui.group.learning': '调整画像学习',
  'ui.group.stickers': '调整聊天配图',
  'ui.group.url_auto_summary': '设置链接自动概括',
  'ui.group.hybrid': '更新群分流',
  'ui.group.profiles': '修改画像开关',
  'ui.sticker.upload': '上传表情',
  'ui.sticker.send': '发送表情',
  'ui.sticker.delete': '移除表情',
  'ui.model.reasoning': '调整推理强度',
  'ui.model.select': '修改 GPT 模型',
  'ui.model.backend': '调整默认模型',
  'ui.task.create': '新建下载',
  'ui.hybrid.check': '检查 Qwen',
  'ui.query': '运行查询',
  'ui.artifact.send': '发送查询结果',
  feature: '修改功能开关',
}
export const workbenchKey = '/api/console/workbench'
const clock = (seconds: number, day = false) =>
  new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
    ...(day ? { month: '2-digit', day: '2-digit' } : { second: '2-digit' }),
  }).format(seconds * 1000)
function status(state: string) {
  const [label, tone] = states[state] || ['待核对', 'warn']
  return <Badge tone={tone}>{label}</Badge>
}
function health(title: string, to: string, state: Health = { label: '待检测', tone: 'muted' }) {
  return (
    <Link to={to}>
      <span>{title}</span>
      <b data-tone={state.tone}>
        <i />
        {state.label}
      </b>
    </Link>
  )
}
function alerts(data: Snapshot, qq: Health): Alert[] {
  const out: Alert[] = []
  function add(
    title: string,
    description: string,
    action: string,
    path: string,
    icon: LucideIcon,
    tone: Tone = 'warn',
  ) {
    out.push({ title, description, action, path, icon, tone })
  }
  if (qq.tone === 'danger')
    add('QQ 连接异常', '请检查登录状态和最近的断线记录', '检查连接', '/accounts/qq', TriangleAlert, 'danger')
  if (data.background_errors.length)
    add('后台任务异常', data.background_errors.join('、'), '查看运行', '/accounts/qq', Server, 'danger')
  if (!data.owner)
    add('个人助手暂未连接', '连接后可查看私人任务和待确认事项', '查看连接', '/accounts/qq', CircleAlert)
  if (data.expired)
    add(
      data.expired + ' 项网站授权已过期',
      '需要重新登录才能读取最新资料',
      '前往授权',
      '/accounts/sites',
      ShieldCheck,
    )
  if (data.network in network && data.network !== 'healthy')
    add(
      'GPT 专线' + network[data.network].label,
      '查看最近的连接记录和失败原因',
      '查看网络',
      '/system/analytics/network',
      Server,
    )
  if (['paused', 'failed'].includes(data.local))
    add(
      'Qwen 分流' + local[data.local].label,
      '检查当前配置与可用性',
      '检查模型',
      '/system/models/hybrid',
      Server,
    )
  if (data.vector_ready === false)
    add(
      '机器人未能加载记忆向量模型',
      '目前使用关键词检索，请检查机器人容器内的 BGE 文件及依赖',
      '查看索引',
      '/system/analytics',
      CircleAlert,
    )
  else if (data.vector_files === false)
    add(
      '管理页缺少记忆预览模型',
      '请检查管理服务的 BGE 文件，机器人的加载状态单独显示',
      '查看索引',
      '/system/analytics',
      CircleAlert,
    )
  if (data.issues)
    add(
      data.issues + ' 条私人投递待核对',
      '发送失败或回执不明，请确认是否已送达',
      '核对通知',
      '/agent/inbox/notifications',
      Mail,
    )
  const q = data.relay
  if (q?.delivery_uncertain || q?.delivery_failed || q?.partial_sent)
    add(
      Number(q.delivery_uncertain || 0) +
        Number(q.delivery_failed || 0) +
        Number(q.partial_sent || 0) +
        ' 条搬屎投递需检查',
      '先核对目标群和回执，避免重复发送',
      '查看投递',
      '/relay/deliveries',
      CircleAlert,
    )
  if (q?.model_unavailable)
    add(
      q.model_unavailable + ' 项评分暂时不可用',
      '可在队列查看原因及下一次重试时间',
      '查看队列',
      '/relay/queue',
      Hourglass,
    )
  if (data.restarts.length)
    add('最近一小时有后台任务重启', data.restarts.join('、'), '检查状态', '/accounts/qq', RefreshCw)
  const p = data.attention
  if (p.approvals)
    add(p.approvals + ' 项任务待批准', '核对执行范围和周期', '查看任务', '/agent/pending', ListChecks, 'info')
  if (p.drafts)
    add(p.drafts + ' 项邮件提醒草稿', '核对时间后创建或更新提醒', '查看草稿', '/agent/pending', Mail, 'info')
  if (p.records || p.proposals)
    add(
      (p.records || 0) + (p.proposals || 0) + ' 条项目与记忆待核实',
      '检查归属、内容和冲突',
      '前往核对',
      '/agent/pending',
      Inbox,
      'info',
    )
  if (p.goals)
    add(
      p.goals + ' 条目标事件待确认',
      '检查事件冲突及提醒草稿',
      '查看目标',
      '/agent/goals',
      CircleDot,
      'info',
    )
  if (q?.waiting_manual)
    add(
      q.waiting_manual + ' 份素材待审核',
      '确认内容、评分和投递范围',
      '查看素材',
      '/relay/review',
      CircleCheck,
      'info',
    )
  if (data.incomplete.length)
    add(
      '部分数据未能读取',
      data.incomplete.map((k) => (k === 'agent' ? '助手待处理' : '搬屎队列')).join('、'),
      '查看运行',
      '/system/analytics',
      CircleAlert,
    )
  return out
}
function Box({ title, action, children }: { title: ReactNode; action?: ReactNode; children: ReactNode }) {
  return (
    <section className={css.box}>
      <header>
        <h2>{title}</h2>
        {action}
      </header>
      {children}
    </section>
  )
}
const starKey = 'kurisu.console.quick.v2'
const defaults = entries.slice(0, 6).map((x) => x.path)
const custom: Entry[] = [
  ...entries,
  ...Object.entries(groupPages).map(([k, title]) => ({
    title,
    path: 'group:' + k,
    icon: ListChecks,
    keywords: '',
  })),
]
function pinned(): string[] {
  try {
    const saved = JSON.parse(localStorage.getItem(starKey) || 'null')
    if (
      Array.isArray(saved) &&
      saved.length &&
      saved.length <= 6 &&
      saved.every((p) => custom.some((x) => x.path === p))
    )
      return [...new Set<string>(saved)]
  } catch {
    /* disabled or obsolete settings */
  }
  return defaults
}
function Shortcuts({ chooseGroup }: { chooseGroup: (key: string) => void }) {
  const [items, setItems] = useState(pinned)
  const [editing, edit] = useState<string[]>()
  const notify = useNotify()
  function save() {
    if (!editing?.length) return
    setItems(editing)
    try {
      localStorage.setItem(starKey, JSON.stringify(editing))
    } catch {
      notify('当前设备未允许保存，快捷入口仅本次有效。', 'info')
    }
    edit(undefined)
  }
  return (
    <Box
      title="常用操作"
      action={
        <button className="quiet" onClick={() => edit(items)}>
          <PencilLine size={14} />
          编辑
        </button>
      }
    >
      <div className={css.shortcuts}>
        {items.map((path) => {
          const { icon: Icon, title } = custom.find((e) => e.path === path)!
          const text = (
            <>
              <i>
                <Icon size={18} />
              </i>
              <span>{title}</span>
              <ChevronRight size={14} />
            </>
          )
          return path.startsWith('group:') ? (
            <button key={path} onClick={() => chooseGroup(path.slice(6))}>
              {text}
            </button>
          ) : (
            <Link key={path} to={path}>
              {text}
            </Link>
          )
        })}
      </div>
      {editing && (
        <Modal
          title="编辑常用操作"
          onClose={() => edit(undefined)}
          footer={
            <>
              <button className="quiet" onClick={() => edit(defaults)}>
                恢复默认
              </button>
              <button className="primary" disabled={!editing.length} onClick={save}>
                保存 · {editing.length}/6
              </button>
            </>
          }
        >
          <p className="muted small">按勾选顺序显示，最多保留 6 个。仅保存在这台设备上。</p>
          <div className={css.options}>
            {custom.map(({ path, title }) => {
              const selected = editing.includes(path)
              return (
                <button
                  key={path}
                  aria-pressed={selected}
                  disabled={!selected && editing.length === 6}
                  onClick={() => edit(selected ? editing.filter((p) => p !== path) : [...editing, path])}
                >
                  {selected ? <Check size={15} /> : <Plus size={15} />}
                  {path.startsWith('group:') ? '群 · ' : ''}
                  {title}
                </button>
              )
            })}
          </div>
        </Modal>
      )}
    </Box>
  )
}
export default function Home({ chooseGroup }: { chooseGroup: (key: string) => void }) {
  const query = useQueryPath<Snapshot>(workbenchKey, { refetchInterval: 60_000 })
  const qq = useQueryPath('/api/status')
  const client = useQueryClient()
  const [expanded, expand] = useState(false)
  if (!query.data)
    return query.isError ? <ErrorState error={query.error} retry={query.refetch} /> : <Loading />
  const data = query.data
  const connected: Health = qq.isPending
    ? { label: '检查中', tone: 'muted' }
    : qq.data?.ready && !qq.isError
      ? { label: '在线', tone: 'ok' }
      : { label: '需检查', tone: 'danger' }
  const alertsList = alerts(data, connected)
  const date = new Date(data.now * 1000).toLocaleDateString('zh-CN', {
    timeZone: 'Asia/Shanghai',
    month: 'long',
    day: 'numeric',
    weekday: 'long',
  })
  return (
    <>
      <PageHeader
        title={
          <span className={css.title}>
            工作台 <span>{date}</span>
          </span>
        }
        actions={
          <>
            <small className="subtle">更新于 {clock(data.now)}</small>
            <button
              disabled={query.isFetching}
              onClick={() => {
                query.refetch()
                client.invalidateQueries({ queryKey: ['/api/status'] })
              }}
            >
              <RefreshCw size={15} className={query.isFetching ? 'spin' : ''} />
              刷新
            </button>
          </>
        }
      />
      {query.isError && <p className="notice">刷新失败，以下为上一次成功读取的状态。</p>}
      <div className={css.grid}>
        <div className={css.left}>
          <Box
            title={
              <>
                待处理 <span className={css.count}>{alertsList.length}</span>
              </>
            }
            action={
              alertsList.length > 5 && (
                <button className="quiet" onClick={() => expand(!expanded)}>
                  {expanded ? '收起' : '展开全部'}
                </button>
              )
            }
          >
            {!alertsList.length ? (
              <div className={css.clear}>
                <CircleCheck size={21} />
                <strong>暂无待处理事项</strong>
              </div>
            ) : (
              alertsList
                .slice(0, expanded ? undefined : 5)
                .map(({ title, description, path, icon: Icon, tone, action }) => (
                  <Link className={css.alert} key={title} to={path}>
                    <i data-tone={tone}>
                      <Icon size={17} />
                    </i>
                    <span>
                      <strong>{title}</strong>
                      <small>{description}</small>
                    </span>
                    <span>
                      {action}
                      <ChevronRight size={14} />
                    </span>
                  </Link>
                ))
            )}
          </Box>
          <Box
            title="最近任务"
            action={
              <Link to="/agent/tasks">
                全部任务
                <ArrowRight size={14} />
              </Link>
            }
          >
            {data.jobs.length ? (
              <div className={css.jobs}>
                {data.jobs.map((j) => (
                  <Link to={taskPath(j)} key={j.id}>
                    <span className="truncate">
                      <strong>{j.title}</strong>
                      <small>{kinds[j.kind] || '个人任务'}</small>
                    </span>
                    {status(j.state)}
                    <time>{clock(j.updated, true)}</time>
                    <ChevronRight size={15} />
                  </Link>
                ))}
              </div>
            ) : (
              <Empty title="暂无最近任务" action={<Link to="/agent/tasks">打开任务列表</Link>} />
            )}
          </Box>
          {!!data.recent.length && (
            <Box
              title="管理动态"
              action={
                <Link to="/system/activity">
                  操作记录
                  <ArrowRight size={14} />
                </Link>
              }
            >
              {data.recent.map((r, i) => (
                <Link key={i} to="/system/activity" className={css.log}>
                  <Clock3 size={15} />
                  <span>{actions[r.action] || r.action}</span>
                  {status(r.state)}
                  <time>{clock(r.created_at, true)}</time>
                </Link>
              ))}
            </Box>
          )}
        </div>
        <div className={css.right}>
          <Shortcuts chooseGroup={chooseGroup} />
          <Box
            title="运行状态"
            action={
              <Link to="/system/analytics">
                监控
                <ArrowRight size={14} />
              </Link>
            }
          >
            <div className={css.health}>
              {health('QQ 连接', '/accounts/qq', connected)}
              {health('GPT 专线', '/system/analytics/network', network[data.network])}
              {health('Qwen 分流', '/system/models/hybrid', local[data.local])}
              {data.vector_ready !== undefined &&
                health(
                  '群记忆向量模型',
                  '/system/analytics',
                  data.vector_ready == null
                    ? { label: '等待心跳', tone: 'muted' }
                    : data.vector_ready
                      ? { label: '已加载', tone: 'ok' }
                      : { label: '加载失败', tone: 'warn' },
                )}
              {health(
                '个人助手',
                '/agent',
                data.owner ? { label: '已连接', tone: 'ok' } : { label: '未连接', tone: 'warn' },
              )}
            </div>
          </Box>
        </div>
      </div>
    </>
  )
}
