import {
  Activity,
  AlarmClock,
  AppWindow,
  Bell,
  BookOpen,
  Bot,
  Boxes,
  Brain,
  CalendarDays,
  CircleCheckBig,
  CloudDownload,
  Contact,
  Database,
  FileText,
  Files,
  Gauge,
  Gift,
  Image,
  Inbox,
  Layers,
  LayoutDashboard,
  Link2,
  ListChecks,
  ListFilter,
  Mail,
  MessagesSquare,
  Monitor,
  Network,
  NotebookTabs,
  RadioTower,
  Search,
  Settings2,
  ShieldCheck,
  Smile,
  SquareStack,
  SlidersHorizontal,
  Target,
  Users,
  Zap,
  type LucideIcon,
} from 'lucide-react'

export const navigation = [
  { id: 'home', title: '工作台', icon: LayoutDashboard, path: '/' },
  { id: 'groups', title: '群管理', icon: Users, path: '/groups' },
  { id: 'agent', title: '个人助手', icon: Bot, path: '/agent' },
  { id: 'relay', title: '搬屎', icon: SquareStack, path: '/relay' },
  { id: 'stickers', title: '表情库', icon: Smile, path: '/stickers' },
  { id: 'accounts', title: '账号', icon: Link2, path: '/accounts' },
  { id: 'system', title: '系统', icon: Settings2, path: '/system' },
] as const
export const groupPages: Record<string, string> = {
  chat: '接话与配图',
  members: '成员画像',
  memories: '三层记忆',
  quiz: '竞猜',
  subscriptions: '订阅与推送',
  tasks: '本群任务',
  'advanced/reasoning': '群推理分级',
  'advanced/interaction': '互动与反馈',
  'advanced/runtime': '群运行分析',
  advanced: '群高级设置',
}
export interface Entry {
  title: string
  path: string
  icon: LucideIcon
  keywords: string
}
export const entries: Entry[] = [
  {
    title: '群聊设置',
    path: '/groups',
    icon: Users,
    keywords: '群管理 接话 配图 频率 群目录 批量设置 全选 多群',
  },
  { title: '素材审核', path: '/relay/review', icon: CircleCheckBig, keywords: '审核 AI 精选 待审' },
  { title: '表情库', path: '/stickers', icon: Smile, keywords: '贴图 梗图 共享 上传' },
  { title: '全部任务', path: '/agent/tasks', icon: ListChecks, keywords: '任务中心 委托 研究 定时 监控' },
  { title: '账号授权', path: '/accounts', icon: Link2, keywords: '账号连接 登录 ChatGPT Gmail Pixiv' },
  { title: '运行监控', path: '/system/analytics', icon: Activity, keywords: '运行分析 性能 诊断' },
  { title: '素材库', path: '/relay/library', icon: Image, keywords: '图片 评分 搬屎 转发' },
  { title: '新旧评分对比', path: '/relay/reassessment', icon: ListFilter, keywords: '素材库 重评 Qwen' },
  {
    title: '私聊进度',
    path: '/agent/tasks/work',
    icon: ListChecks,
    keywords: 'Agent 工作记忆 证据 复核 补充资料',
  },
  { title: '私人提醒', path: '/agent/tasks/reminders', icon: AlarmClock, keywords: 'DDL 提醒 截止' },
  { title: '待处理', path: '/agent/pending', icon: Inbox, keywords: '待审批 确认 草稿' },
  { title: '长期目标', path: '/agent/goals', icon: Target, keywords: '追踪 事件 证据' },
  { title: '巡查中心', path: '/agent/patrol', icon: RadioTower, keywords: '巡检 监控 巡查' },
  { title: '定时任务', path: '/agent/patrol/calendar', icon: CalendarDays, keywords: '日历 周期' },
  { title: '联网查询', path: '/agent/patrol/query', icon: Search, keywords: '网页 检索' },
  { title: '工具与权限', path: '/agent/tasks/tools', icon: ShieldCheck, keywords: '工具 授权' },
  { title: '研究报告', path: '/agent/library/reports', icon: FileText, keywords: '报告' },
  { title: '邮件中心', path: '/agent/inbox/mail', icon: Mail, keywords: '邮件 Gmail' },
  { title: '通知中心', path: '/agent/inbox/notifications', icon: Bell, keywords: '投递 送达 重发' },
  { title: '项目工作区', path: '/agent/library/projects', icon: Boxes, keywords: '项目' },
  { title: '私人记忆', path: '/agent/library/memory', icon: Brain, keywords: '事实 纠正' },
  { title: '私人知识库', path: '/agent/library/documents', icon: Files, keywords: '资料 文件' },
  { title: '早晚报', path: '/agent/inbox/briefing', icon: NotebookTabs, keywords: '个人早报 晚报' },
  { title: '处理队列', path: '/relay/queue', icon: Layers, keywords: '搬屎 重试 失败' },
  { title: '转发规则', path: '/relay/rules', icon: SlidersHorizontal, keywords: '搬屎 自动 目标群' },
  { title: '来源群', path: '/relay/sources', icon: MessagesSquare, keywords: '采集 补拉 历史' },
  { title: '投递记录', path: '/relay/deliveries', icon: ListFilter, keywords: '搬屎 回执' },
  { title: '模型与额度', path: '/relay/models', icon: Gauge, keywords: '搬屎 对照 评测' },
  { title: '模型盲测', path: '/relay/blind', icon: ListChecks, keywords: '搬屎 盲测' },
  { title: '审美偏好', path: '/relay/preferences', icon: Gift, keywords: '搬屎 偏好' },
  { title: '自动配图', path: '/stickers/policy', icon: Image, keywords: '表情 配图 设置' },
  { title: '表情识别', path: '/stickers/diagnostics', icon: ListChecks, keywords: '诊断 待审核' },
  { title: 'QQ 登录', path: '/accounts/qq', icon: Contact, keywords: '扫码 连接 重连 运行状态' },
  { title: 'HUB 与网站', path: '/accounts/sites', icon: BookOpen, keywords: '教务 课表 考试 成绩 学分 网站' },
  { title: '登录设备', path: '/accounts/devices', icon: Monitor, keywords: '设备 会话' },
  { title: '校园跑账户', path: '/accounts/sports', icon: Activity, keywords: '校园跑 运动 账户' },
  { title: '全局开关', path: '/system/features', icon: SlidersHorizontal, keywords: '系统设置 全局功能' },
  {
    title: '模型中心',
    path: '/system/models',
    icon: Zap,
    keywords: '模型与分流 任务路由 覆盖 回退 推理强度',
  },
  {
    title: '提供方与型号',
    path: '/system/models/providers',
    icon: Boxes,
    keywords: '模型目录 GPT DeepSeek Qwen 千问 Qoder CN',
  },
  {
    title: '用量与限额',
    path: '/system/models/usage',
    icon: Gauge,
    keywords: '模型中心 限制 额度',
  },
  {
    title: '对话模型',
    path: '/system/models/chat',
    icon: MessagesSquare,
    keywords: '私聊 全局默认 GPT DeepSeek 混合',
  },
  { title: '网络健康', path: '/system/analytics/network', icon: Network, keywords: '专线 GPT 网络' },
  { title: '权限与限制', path: '/system/permissions', icon: ShieldCheck, keywords: '黑名单 管理' },
  { title: '查询工具', path: '/system/tools', icon: Search, keywords: '查询 HLTV Steam' },
  { title: '日报与公告', path: '/system/tools/daily', icon: BookOpen, keywords: 'AI 日报 Tibo Top20' },
  { title: '主人下载', path: '/system/tools/downloads', icon: CloudDownload, keywords: '下载 B站 Pixiv' },
  { title: '操作记录', path: '/system/activity', icon: Database, keywords: '日志 回执 审计' },
  { title: 'Gemini 邮件转发', path: '/agent/inbox/gemini', icon: Mail, keywords: '邮箱 自发自收 通知' },
  {
    title: '分类评测与纠错',
    path: '/system/models/reasoning/review',
    icon: ListChecks,
    keywords: '标注 推理分级 日常纠错',
  },
  { title: '推理分级', path: '/system/models/reasoning', icon: Brain, keywords: '档位 等待时间' },
  {
    title: '模型用量',
    path: '/system/analytics/usage',
    icon: Gauge,
    keywords: '额度 配额 GPT 用量 限额 协作',
  },
  {
    title: '质量与反馈',
    path: '/system/analytics/quality',
    icon: CircleCheckBig,
    keywords: '质量趋势 纠错 恢复',
  },
  { title: '性能分析', path: '/system/analytics/performance', icon: Activity, keywords: '耗时 性能 P95' },
  { title: 'Qwen 分流', path: '/system/models/hybrid', icon: Zap, keywords: '千问 混合模型 回退' },
  { title: 'HLTV 海报', path: '/system/tools/posters', icon: Image, keywords: 'Top20 偷谱榜 选手 海报' },
  { title: '图片理解', path: '/system/analytics/vision', icon: AppWindow, keywords: '图像 视觉 看图' },
]
export const titleFor = (path: string) => navigation.find((n) => n.id === path.split('/')[1]) || navigation[0]
const legacyGroups: Record<string, string> = {
  settings: 'chat',
  reasoning: 'advanced/reasoning',
  members: 'members',
  member: 'members',
  memories: 'memories',
  interaction: 'advanced/interaction',
  quiz: 'quiz',
  runtime: 'advanced/runtime',
  subscriptions: 'subscriptions',
  tasks: 'tasks',
}
const legacyGlobal: Record<string, string> = {
  connections: 'accounts',
  devices: 'accounts/devices',
  projects: 'agent/library/projects',
  reasoning: 'system/models/reasoning',
  quality: 'system/analytics/quality',
  'private-memory': 'agent/library/memory',
  documents: 'agent/library/documents',
  briefing: 'agent/inbox/briefing',
  mail: 'agent/inbox/mail',
  gemini: 'agent/inbox/gemini',
  settings: 'system/features',
  runtime: 'system/analytics',
  vision: 'system/analytics/vision',
  models: 'system/models',
  reminders: 'agent/tasks/reminders',
  tasks: 'system/tools/downloads',
  tools: 'system/tools',
  daily: 'system/tools/daily',
  stickers: 'stickers',
  accounts: 'accounts/sports',
  blacklist: 'system/permissions',
  activity: 'system/activity',
  status: 'accounts/qq',
}
const legacyAgent: Record<string, string> = {
  home: 'agent',
  inventory: 'agent/tasks',
  goals: 'agent/goals',
  jobs: 'agent/tasks',
  pending: 'agent/pending',
  query: 'agent/patrol/query',
  patrol: 'agent/patrol',
  calendar: 'agent/patrol/calendar',
  events: 'agent/goals',
  sites: 'accounts/sites',
  history: 'agent/patrol/history',
  notifications: 'agent/inbox/notifications',
  monitor: 'agent/tasks?category=monitor',
  reports: 'agent/library/reports',
  usage: 'system/analytics/usage',
  perf: 'system/analytics/performance',
  network: 'system/analytics/network',
  tools: 'agent/tasks/tools',
}
export function resolveLegacy(hash: string): string {
  if (hash.startsWith('#/')) return hash.slice(1)
  const [a, b, c, d] = hash.replace(/^#/, '').split('/')
  const id = (s?: string) => (s && /^[a-z0-9_-]{1,80}$/i.test(s) ? s : '')
  const group = (s?: string) => (s && /^[1-9]\d{0,18}$/.test(s) ? s : '')
  if (a === 'group' && group(b)) {
    if (c === 'stickers') return '/stickers?group=' + b
    const sub = Object.hasOwn(legacyGroups, c) ? legacyGroups[c] : 'chat'
    return '/groups/' + b + '/' + sub + (['members', 'memories'].includes(sub) && group(d) ? '/' + d : '')
  }
  if (a === 'groups' && b === 'relay') return '/relay/' + (id(c) || 'overview')
  if (['groups', 'profiles', 'functions'].includes(a)) return '/groups'
  if (a === 'overview') return '/accounts/qq'
  if (a === 'stickers') return '/stickers'
  if (a === 'global' && b === 'agent') {
    const area = Object.hasOwn(legacyAgent, c) ? legacyAgent[c] : 'agent'
    if (id(d) && (c === 'patrol' || c === 'jobs')) return '/' + area + '/job/' + d
    if (id(d) && (c === 'goals' || c === 'events'))
      return '/' + area + '/' + d + (c === 'events' ? '/events' : '')
    return '/' + area
  }
  if (a === 'global' && b === 'reasoning' && c === 'review') return '/system/models/reasoning/review'
  if (a === 'global' && b === 'projects' && c === 'attention') return '/agent/pending'
  if (a === 'global' && Object.hasOwn(legacyGlobal, b)) {
    if (['projects', 'documents'].includes(b) && id(c))
      return '/' + legacyGlobal[b] + '?project=' + encodeURIComponent(c)
    return '/' + legacyGlobal[b]
  }
  return '/'
}
export function taskPath(task: { id: string; kind: string }) {
  if (task.kind === 'goal') return '/agent/goals/' + encodeURIComponent(task.id)
  return '/agent/' + (task.kind === 'patrol' ? 'patrol' : 'tasks') + '/job/' + encodeURIComponent(task.id)
}
