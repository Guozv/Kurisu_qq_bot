import { useMemo, useState } from 'react'
import { Link, Navigate, useLocation, useNavigate, useSearchParams } from 'react-router-dom'
import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type ColumnDef,
  type SortingState,
} from '@tanstack/react-table'
import { ArrowDown, ArrowUp, ArrowUpDown, ChevronRight } from 'lucide-react'
import { Empty, ErrorState, Loading, Modal } from '../ui'
import { job, useQueryPath } from '../api'
import {
  actions,
  Choices,
  External,
  Field,
  id,
  Line,
  local,
  names,
  Nav,
  Pager,
  Projects,
  root,
  type Row,
  stamp,
  State,
  Text,
  useAction,
  useNonce,
  View,
  words,
} from './common'
import { GoalEditor } from './goals'
import { wallTime } from './rules'
import { PatrolEditor } from './patrol'
import { Exports, Feedback, Recovery, Tools } from './tools'
import Work from './work'
import css from './agent.module.css'

const categoryNames = {
  '': '全部类型',
  research: '研究与委托',
  monitor: '定时与监控',
  patrol: '巡查',
  goal: '长期目标',
  ddl: 'DDL 提醒',
  download: '下载',
}
const stageNames = {
  '': '全部状态',
  active: '进行中',
  awaiting: '待确认',
  paused: '已暂停',
  failed: '失败',
  ended: '已结束',
}
type Task = {
  kind: string
  category: string
  title: string
  id: string
  version?: number
  state: string
  label: string
  updated: number
  frequency: string
  next_at: number
  ends: number
  result: string
  reason: string
  todo: string
  actions: string[]
}

function destination(t: Task, group: string) {
  if (t.category === 'download')
    return group === '0' ? '/system/tools/downloads' : '/groups/' + id(group) + '/tasks'
  if (t.kind === 'ddl') return '/agent/tasks/reminders/' + id(t.id)
  if (t.kind === 'goal') return '/agent/goals/' + id(t.id)
  return '/agent/' + (t.kind === 'patrol' ? 'patrol' : 'tasks') + '/job/' + id(t.id)
}

function Table({ items, group, fromList }: { items: Task[]; group: string; fromList: string }) {
  const [sorting, setSorting] = useState<SortingState>([])
  const columns = useMemo<ColumnDef<Task>[]>(
    () => [
      {
        accessorKey: 'title',
        header: '任务',
        cell: ({ row: { original: t } }) => (
          <>
            <Link
              className={css.taskTitle}
              to={destination(t, group)}
              state={{ fromList, task: { id: t.id, version: t.version, state: t.state, actions: t.actions } }}
            >
              {t.title}
            </Link>
            <div className="subtle small">
              #{t.id} · {t.frequency}
            </div>
          </>
        ),
      },
      { accessorKey: 'kind', header: '类型', cell: ({ row: { original: t } }) => names[t.kind] || t.kind },
      {
        accessorKey: 'state',
        header: '状态',
        cell: ({ row: { original: t } }) => <State value={t.state} label={t.label} />,
      },
      {
        accessorKey: 'next_at',
        header: '下次执行',
        cell: ({ row: { original: t } }) => (
          <>
            {stamp(t.next_at)}
            <div className="subtle small">
              {t.ends ? '截止 ' + stamp(t.ends) : '更新 ' + stamp(t.updated)}
            </div>
          </>
        ),
      },
      {
        accessorKey: 'result',
        header: '结果与待办',
        enableSorting: false,
        cell: ({ row: { original: t } }) => (
          <>
            {t.result}
            {t.reason && <div className="danger-text">{t.reason}</div>}
            {t.todo && <div className="warn-text">{t.todo}</div>}
            {!t.result && !t.reason && !t.todo && '—'}
          </>
        ),
      },
      {
        id: 'open',
        header: '',
        enableSorting: false,
        cell: ({ row: { original: t } }) => (
          <Link
            to={destination(t, group)}
            state={{ fromList, task: { id: t.id, version: t.version, state: t.state, actions: t.actions } }}
            aria-label={'查看 ' + t.title}
          >
            <ChevronRight size={16} />
          </Link>
        ),
      },
    ],
    [group, fromList],
  )
  const table = useReactTable({
    data: items,
    columns,
    state: { sorting },
    onSortingChange: setSorting,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  })
  return (
    <div className="table-wrap">
      <table className={css.table}>
        <thead>
          {table.getHeaderGroups().map((g) => (
            <tr key={g.id}>
              {g.headers.map((h) => {
                const sort = h.column.getIsSorted()
                const Icon = sort === 'asc' ? ArrowUp : sort === 'desc' ? ArrowDown : ArrowUpDown
                const title = flexRender(h.column.columnDef.header, h.getContext())
                return (
                  <th
                    key={h.id}
                    aria-sort={sort === 'asc' ? 'ascending' : sort === 'desc' ? 'descending' : undefined}
                  >
                    {h.column.getCanSort() ? (
                      <button className="quiet" title="本页排序" onClick={h.column.getToggleSortingHandler()}>
                        {title}
                        <Icon size={13} />
                      </button>
                    ) : (
                      title
                    )}
                  </th>
                )
              })}
            </tr>
          ))}
        </thead>
        <tbody>
          {table.getRowModel().rows.map((r) => (
            <tr key={r.id}>
              {r.getVisibleCells().map((c) => (
                <td key={c.id}>{flexRender(c.column.columnDef.cell, c.getContext())}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function Inventory() {
  const [params, set] = useSearchParams()
  const group = params.get('group') || '0',
    category = group === '0' ? params.get('category') || '' : 'download',
    stage = params.get('stage') || ''
  const offset = Math.min(100000, Math.max(0, Math.floor(Number(params.get('offset')) / 20) || 0) * 20)
  const groups = useQueryPath('/api/workspace/groups')
  const summary = useQueryPath(root + 'overview')
  const change = (patch: Record<string, string>) =>
    set({ group, category, stage, offset: '0', ...patch }, { replace: true })
  const info = summary.data
  const path = 'tasks?' + new URLSearchParams({ group, category, stage, offset: String(offset) })
  return (
    <>
      {group === '0' && info && (
        <div className={css.kpis}>
          <Link to="/agent/tasks/reminders">
            今日及逾期<strong>{info.tasks}</strong>
          </Link>
          <Link to="/agent/tasks?stage=awaiting">
            待确认任务<strong>{info.counts.awaiting || 0}</strong>
          </Link>
          <Link to="/agent/tasks?stage=active">
            执行中<strong>{info.counts.running || 0}</strong>
          </Link>
          <Link to="/agent/inbox/mail">
            邮件草稿<strong>{info.drafts}</strong>
          </Link>
        </div>
      )}
      {summary.isError && <ErrorState error={summary.error} retry={() => void summary.refetch()} />}
      <div className="between">
        <div className={css.filters}>
          <select
            aria-label="任务范围"
            value={group}
            onChange={(e) => change({ group: e.target.value, category: '' })}
          >
            <option value="0">主人私聊</option>
            {groups.data?.items
              .filter((g: Row) => g.allowed)
              .map((g: Row) => (
                <option key={g.id} value={g.id}>
                  {g.name} · {g.id}
                </option>
              ))}
          </select>
          <select
            aria-label="任务类型"
            value={category}
            disabled={group !== '0'}
            onChange={(e) => change({ category: e.target.value })}
          >
            <Choices choices={categoryNames} />
          </select>
          <select aria-label="任务状态" value={stage} onChange={(e) => change({ stage: e.target.value })}>
            <Choices choices={stageNames} />
          </select>
          {(group !== '0' || stage || category || offset > 0) && (
            <button className="quiet" aria-label="重置筛选" onClick={() => set({})}>
              重置
            </button>
          )}
        </div>
        <span className="muted small">
          {group !== '0' ? '仅显示本群下载任务' : info?.enabled === false ? '后台任务已暂停' : ''}
        </span>
      </div>
      {groups.isError && <ErrorState error={groups.error} retry={() => void groups.refetch()} />}
      <View<{ items: Task[]; more: boolean; group: string }> path={path}>
        {(data) => (
          <div className="panel flush">
            {data.items.length ? (
              <Table items={data.items} group={String(data.group)} fromList={'/agent/' + path} />
            ) : (
              <Empty
                title="没有符合条件的任务"
                detail={stage || category ? '调整类型或状态后再试。' : '可从右上角新建任务。'}
              />
            )}
            <Pager offset={offset} more={data.more} move={(n) => change({ offset: String(n) })} />
          </div>
        )}
      </View>
    </>
  )
}

function ReminderEditor({ item, onClose }: { item?: Row; onClose: () => void }) {
  const a = useAction()
  const values = Array.from(
    new Set<number>([10080, 4320, 1440, 60, 30, 10, 0, ...(item?.offsets || [])]),
  ).sort((x, y) => y - x)
  return (
    <Modal title={item ? '编辑提醒' : '新建 DDL 提醒'} onClose={onClose}>
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault()
          const fd = new FormData(e.currentTarget)
          const params = {
            title: String(fd.get('title')).trim(),
            due: fd.get('due'),
            offsets: fd.getAll('offset').map(Number),
            ...(item ? { reminder: item.id, revision: item.revision } : {}),
          }
          if (
            await a.run(() => job('ui.reminder.save', params), {
              ask: '确认保存私人提醒「' + params.title + '」？',
            })
          )
            onClose()
        }}
      >
        <Field title="提醒内容">
          <input name="title" required maxLength={200} defaultValue={item?.title} />
        </Field>
        <Field title="截止时间（北京）">
          <input
            name="due"
            required
            type="datetime-local"
            step="any"
            defaultValue={item?.due_at ? wallTime(item.due_at) : local(Date.now() / 1000 + 86400)}
          />
        </Field>
        <div className={css.checks}>
          {values.map((v) => (
            <label key={v}>
              <input
                type="checkbox"
                name="offset"
                value={v}
                defaultChecked={(item?.offsets || [1440, 60, 0]).includes(v)}
              />
              {v === 0 ? '到期时' : v % 1440 === 0 ? '提前 ' + v / 1440 + ' 天' : '提前 ' + v + ' 分钟'}
            </label>
          ))}
        </div>
        <button className="primary" disabled={a.disabled}>
          保存提醒
        </button>
      </form>
    </Modal>
  )
}

function Reminders({ selected }: { selected: string }) {
  const q = useQueryPath('/api/workspace/reminders')
  const [edit, setEdit] = useState<Row | null>()
  const a = useAction()
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!q.data) return <Loading />
  const list: Row[] = q.data.items
  const change = (r: Row, op: string) =>
    a.run(
      () =>
        job(
          'ui.reminder.' + op,
          { reminder: r.id },
          op === 'delete' ? { confirm: '删除提醒「' + r.title + '」？' } : {},
        ),
      { message: '提醒已更新。' },
    )
  return (
    <div className="panel">
      <div className="between">
        <h2>日程与 DDL</h2>
        <button onClick={() => setEdit(null)}>新增提醒</button>
      </div>
      {!list.length && <Empty title="暂无提醒" />}
      {[...list]
        .sort((x, y) => Number(String(y.id) === selected) - Number(String(x.id) === selected))
        .map((r) => (
          <Line key={r.id} title={r.title} detail={'截止 ' + stamp(r.due_at) + ' · #' + r.id}>
            <State value={r.state} label={r.state === 'active' ? '待完成' : '已完成'} />
            {r.state === 'active' && (
              <>
                <button onClick={() => setEdit(r)}>编辑</button>
                <button disabled={a.disabled} onClick={() => change(r, 'complete')}>
                  标记完成
                </button>
              </>
            )}
            <button className="danger" disabled={a.disabled} onClick={() => change(r, 'delete')}>
              删除
            </button>
          </Line>
        ))}
      {edit !== undefined && (
        <ReminderEditor key={edit?.id || 'new'} item={edit || undefined} onClose={() => setEdit(undefined)} />
      )}
    </div>
  )
}

const kinds: Record<string, string> = {
  research: '汇总检索结果，生成研究报告',
  read: '阅读公开网页或 PDF，最多五份',
  schedule: '按时检索并生成报告',
  watch: '跟踪单一来源的变化',
  github: '关注发行版、标签或指定文件',
  patrol: '多来源巡查、定时报告或提醒',
  goal: '持续跟进目标，核对证据与截止时间',
  ddl: '设置截止时间与提前提醒',
}

export function NewTask({ onClose }: { onClose: () => void }) {
  const [kind, setKind] = useState('')
  if (kind === 'goal') return <GoalEditor onClose={onClose} />
  if (kind === 'patrol') return <PatrolEditor onClose={onClose} />
  if (kind === 'ddl') return <ReminderEditor onClose={onClose} />
  if (kind) return <JobEditor kind={kind} onClose={onClose} back={() => setKind('')} />
  return (
    <Modal title="新建任务 · 选择类型" onClose={onClose} wide>
      <div className={css.grid}>
        {Object.entries(kinds).map(([key, hint]) => (
          <button key={key} className={css.choice} onClick={() => setKind(key)}>
            <strong>{names[key]}</strong>
            <span className="small muted">{hint}</span>
          </button>
        ))}
      </div>
    </Modal>
  )
}

function JobEditor({
  kind,
  item,
  onClose,
  back,
}: {
  kind: string
  item?: Row
  onClose: () => void
  back?: () => void
}) {
  const info = useQueryPath(root + 'overview')
  const nav = useNavigate()
  const fromList = useLocation().state?.fromList
  const def = item?.definition || {}
  const repeated = ['github', 'watch', 'schedule'].includes(kind)
  const [source, setSource] = useState(def.url || kind === 'read' ? 'url' : 'query')
  const [event, setEvent] = useState(def.event || 'release')
  const [mode, setMode] = useState(
    def.weekdays?.length ? 'weekly' : def.daily || (!item && kind === 'schedule') ? 'daily' : 'interval',
  )
  const [review, setReview] = useState<Row>()
  const [error, setError] = useState('')
  const nonce = useNonce()
  const a = useAction()
  const save = async () => {
    if (!review) return
    const payload = { spec: { ...review.changes, kind }, project: review.project }
    const result = item
      ? await a.send('jobs/' + id(item.id), {
          version: item.version,
          action: 'edit',
          changes: review.changes,
        })
      : await a.send(
          'jobs',
          { ...payload, request_id: nonce(payload) },
          { ask: !repeated ? '提交后将立即排队并允许联网查询，确认执行？' : undefined },
        )
    if (result) {
      onClose()
      if (item) nav('/agent/tasks/job/' + id(item.id), { replace: true, state: { fromList } })
    }
  }
  return (
    <Modal
      title={(item ? '修改' : '新建') + names[kind] + ' · ' + (review ? '核对规则' : '填写要求')}
      onClose={onClose}
      wide
    >
      {info.isError ? (
        <ErrorState error={info.error} />
      ) : !info.data ? (
        <Loading />
      ) : (
        <>
          <div hidden={!!review}>
            <form
              className="stack"
              onSubmit={(e) => {
                e.preventDefault()
                const fd = new FormData(e.currentTarget)
                const field = (k: string) => String(fd.get(k) || '').trim()
                const changes: Row = {
                  title: field('title'),
                  url: field('url'),
                  query: field('query'),
                  // Existing imports can carry a keyword even when this task type
                  // does not expose a keyword field. Preserve it until the event changes.
                  ...(fd.has('keyword') || (kind === 'github' && event !== def.event)
                    ? { keyword: field('keyword') }
                    : {}),
                }
                if (!changes.title) return setError('请填写任务目标。')
                if (kind === 'read') {
                  changes.additional = words(field('additional'))
                  if (changes.additional.length > 4) return setError('最多附加四条原文。')
                }
                if (kind === 'github')
                  Object.assign(changes, {
                    event,
                    repo: field('repo'),
                    ...(fd.has('path') || event !== def.event ? { path: field('path') } : {}),
                  })
                if (repeated) {
                  const weekdays = mode === 'work' ? [0, 1, 2, 3, 4] : fd.getAll('day').map(Number)
                  if (mode === 'weekly' && !weekdays.length) return setError('请至少选择一天。')
                  Object.assign(changes, {
                    weekdays,
                    daily: field('daily'),
                    minutes: Number(field('minutes')),
                  })
                }
                setError('')
                setReview({ changes, project: Number(item?.project_id || field('project')) })
              }}
            >
              <Field title="任务目标">
                <textarea required name="title" maxLength={800} defaultValue={item?.title} />
              </Field>
              {!item && (
                <Field title="归属项目">
                  <select name="project">
                    <Projects projects={info.data.projects} />
                  </select>
                </Field>
              )}
              <p className="muted small">仅填写可公开检索的词或公开网址，请勿包含登录凭据和私人信息。</p>
              {kind === 'github' ? (
                <>
                  <Field title="公开仓库">
                    <input name="repo" required placeholder="组织名/仓库名" defaultValue={def.repo} />
                  </Field>
                  <Field title="监控事件">
                    <select value={event} onChange={(e) => setEvent(e.target.value)}>
                      <Choices
                        choices={{
                          release: '发行版',
                          tag: '标签',
                          major: '主版本',
                          breaking: '不兼容更新',
                          file: '指定文件',
                          keyword: '关键词',
                        }}
                      />
                    </select>
                  </Field>
                  {event === 'file' && (
                    <Field key="file" title="仓库内路径">
                      <input name="path" defaultValue={def.path} required />
                    </Field>
                  )}
                  {event === 'keyword' && (
                    <Field key="keyword" title="匹配关键词">
                      <input name="keyword" required maxLength={80} defaultValue={def.keyword} />
                    </Field>
                  )}
                </>
              ) : (
                <>
                  {kind !== 'read' && (
                    <Field title="来源方式">
                      <select value={source} onChange={(e) => setSource(e.target.value)}>
                        <option value="query">检索关键词</option>
                        <option value="url">指定网址</option>
                      </select>
                    </Field>
                  )}
                  <Field title={source === 'url' ? '公开网址' : '公开搜索词'}>
                    <input
                      key={source}
                      required
                      name={source}
                      type={source === 'url' ? 'url' : 'text'}
                      maxLength={source === 'url' ? 2048 : 300}
                      defaultValue={def[source]}
                    />
                  </Field>
                  {kind === 'read' && (
                    <Field title="其他原文（可选，每行一条，最多四条）">
                      <textarea name="additional" defaultValue={def.additional?.join('\n')} />
                    </Field>
                  )}
                  {kind === 'watch' && (
                    <Field title="关注关键词（可选）">
                      <input name="keyword" defaultValue={def.keyword} />
                    </Field>
                  )}
                </>
              )}
              {repeated && (
                <>
                  <div className={css.grid}>
                    <Field title="执行方式">
                      <select value={mode} onChange={(e) => setMode(e.target.value)}>
                        <Choices
                          choices={{
                            interval: '固定间隔',
                            daily: '每天',
                            work: '周一至周五',
                            weekly: '每周指定日',
                          }}
                        />
                      </select>
                    </Field>
                    {mode === 'interval' ? (
                      <Field key="interval" title="间隔（分钟）">
                        <input
                          required
                          type="number"
                          min={5}
                          max={43200}
                          name="minutes"
                          defaultValue={def.minutes || 30}
                        />
                      </Field>
                    ) : (
                      <Field key="clock" title="北京时间">
                        <input type="time" required name="daily" defaultValue={def.daily || '08:00'} />
                      </Field>
                    )}
                  </div>
                  {mode === 'weekly' && (
                    <div className={css.checks}>
                      {[...'一二三四五六日'].map((d, i) => (
                        <label key={d}>
                          <input
                            type="checkbox"
                            name="day"
                            value={i}
                            defaultChecked={def.weekdays?.length ? def.weekdays.includes(i) : i === 0}
                          />
                          周{d}
                        </label>
                      ))}
                    </div>
                  )}
                </>
              )}
              {error && (
                <p role="alert" className="danger-text">
                  {error}
                </p>
              )}
              <div className="row">
                {back && (
                  <button type="button" onClick={back}>
                    重选类型
                  </button>
                )}
                <button className="primary">核对规则</button>
              </div>
            </form>
          </div>
          {review && (
            <div className="stack">
              <h2>{review.changes.title}</h2>
              <Text>
                {[
                  review.changes.url || review.changes.query || review.changes.repo,
                  ...(review.changes.additional || []),
                  review.changes.event,
                  review.changes.keyword,
                  review.changes.path,
                ]
                  .filter(Boolean)
                  .join('\n')}
              </Text>
              <div>
                {info.data.projects.find((p: Row) => p.id === review.project)?.name || '通用'} ·{' '}
                {repeated
                  ? review.changes.minutes
                    ? '每 ' + review.changes.minutes + ' 分钟'
                    : (review.changes.weekdays.length
                        ? '每周' + review.changes.weekdays.map((n: number) => '一二三四五六日'[n]).join('、')
                        : '每天') +
                      ' ' +
                      review.changes.daily
                  : '单次执行'}
              </div>
              <div className="notice">
                {!info.data.enabled
                  ? '后台任务已暂停。'
                  : item
                    ? '修改后将停止旧版本，需要重新确认。'
                    : repeated
                      ? '保存后仍需确认启动。'
                      : '提交后立即排队，任务会使用后台请求额度。'}
              </div>
              <div className="row">
                <button disabled={a.busy} onClick={() => setReview(undefined)}>
                  返回修改
                </button>
                <button className="primary" disabled={a.disabled || !info.data.enabled} onClick={save}>
                  {item ? '保存新版本' : repeated ? '保存并待确认' : '创建并执行'}
                </button>
              </div>
            </div>
          )}
        </>
      )}
    </Modal>
  )
}

const buttons: Record<string, string[]> = {
  awaiting: ['approve', 'edit', 'cancel'],
  queued: ['pause', 'edit', 'cancel'],
  running: ['pause', 'edit', 'cancel'],
  paused: ['resume', 'edit', 'cancel'],
  failed: ['retry', 'edit', 'cancel'],
}
const stepLabels: Record<string, string> = {
  analyse: '技术分析',
  counter: '反方核查',
  draft: '分析并起草',
  review: '独立反证核验',
  document: '读取公开原文',
  github: '核对仓库更新',
  evaluate: '判断变化',
  report: '核验并生成报告',
  search: '检索来源',
  source: '核验原文',
  notes: '整理材料',
}
function Job({ data: d }: { data: Row }) {
  const location = useLocation()
  const nav = useNavigate()
  const from: Task | undefined = location.state?.task
  const stale = from && (from.version !== d.version || from.state !== d.state || from.id !== d.id)
  const a = useAction()
  // Keep the version that the owner saw. A query refresh must never rebase an open edit.
  const [editing, setEditing] = useState<Row>()
  const plan = d.workflow
  const change = async (action: string) => {
    if (action === 'edit') {
      setEditing(d)
      return
    }
    const unknown = ['resume', 'retry'].includes(action) && ['uncertain', 'interrupted'].includes(d.recovery)
    const ask = unknown
      ? '上一次 GPT 请求可能已经完成。已核对步骤并确认允许再次请求 GPT？'
      : action === 'approve'
        ? '确认按规则执行「' + d.title + '」？\n' + d.schedule
        : action === 'cancel'
          ? '取消任务并停止待发送的结果？'
          : '确认' + actions[action] + '「' + d.title + '」？'
    if (
      await a.send(
        'jobs/' + id(d.id),
        { action, version: d.version, ...(unknown ? { confirmed_unknown: true } : {}) },
        { ask },
      )
    )
      nav(location.pathname, { replace: true, state: { fromList: location.state?.fromList } })
  }
  if (d.kind === 'patrol') return <Navigate replace to={'/agent/patrol/job/' + id(d.id)} />
  return (
    <>
      <section className="panel stack">
        <div className="between">
          <h2>{d.title}</h2>
          <State value={d.state} label={d.label} />
        </div>
        <div className="muted small">
          #{d.id} · v{d.version} · {names[d.kind]} · {d.schedule} · 更新于 {stamp(d.updated)}
        </div>
        {d.error && <div className="danger-text">{d.error}</div>}
        {stale ? (
          <div className="notice">任务状态已变化，请返回列表核对最新版本。</div>
        ) : (
          <div className="row">
            {buttons[d.state]
              ?.filter(
                (op) => (!from || from.actions.includes(op)) && !(d.kind === 'workflow' && op === 'edit'),
              )
              .map((op) => (
                <button
                  key={op}
                  disabled={a.disabled}
                  className={op === 'cancel' ? 'danger' : op === 'approve' ? 'primary' : ''}
                  onClick={() => change(op)}
                >
                  {actions[op]}
                </button>
              ))}
          </div>
        )}
      </section>
      {plan && (
        <section className="panel stack">
          <h2>{plan.outcome === 'needs_input' ? '需要补充信息' : '委托目标'}</h2>
          <Text>{plan.objective}</Text>
          <div>
            授权工具 · {plan.tools.join('、')} {plan.due ? ' · 预约执行 ' + stamp(plan.due) : ''}
          </div>
          <div>验收要求 · {plan.checks.join('、')}</div>
          {!!plan.expected_files?.length && <div>预期文件 · {plan.expected_files.join('、')}</div>}
          {plan.goals?.map((g: Row, i: number) => (
            <Line
              key={i}
              title={g.title}
              detail={g.evidence?.map((s: Row, n: number) => (
                <div key={n}>
                  <External url={s.url}>
                    {s.title || '核验来源'} {s.date} {s.version}
                  </External>
                </div>
              ))}
            >
              <State value={g.status} label={g.status === 'missing' ? '缺少证据' : undefined} />
            </Line>
          ))}
          {plan.reading && (
            <>
              <div>关联资料 · {plan.reading.files.join('、')}</div>
              <div className="row">
                阶段通知
                <State value={plan.reading.delivery.progress} />
                最终结果
                <State value={plan.reading.delivery.final} />
              </div>
            </>
          )}
          {plan.result && <Text>{plan.result}</Text>}
          <Feedback kind="workflow" reference={d.id} />
        </section>
      )}
      <section className="panel">
        <h2>执行步骤</h2>
        <p className="muted">
          本轮耗时 {Math.ceil(d.work)} 秒 · 工具 {d.tools} 次 · 重试 {d.attempts} 次 · GPT {d.requests}
          {plan ? ' / ' + plan.budget : ''} 次
        </p>
        {plan?.steps.map((s: Row, i: number) => (
          <Line key={i} title={s.name} detail={s.ms + ' ms'}>
            <State value={s.status} />
          </Line>
        ))}
        {!plan &&
          [...d.branches, ...d.steps].map((s: Row, i: number) => (
            <Line
              key={i}
              title={stepLabels[s.step.split('-')[0]] || s.step}
              detail={'第 ' + s.run + ' 轮 · ' + stamp(s.at || s.updated)}
            >
              {s.state && <State value={s.state} />}
            </Line>
          ))}
        {!(plan ? plan.steps.length : d.steps.length + d.branches.length) && <Empty title="暂无执行步骤" />}
      </section>
      {editing && (
        <JobEditor
          key={editing.id}
          kind={editing.kind}
          item={editing}
          onClose={() => setEditing(undefined)}
        />
      )}
    </>
  )
}

export default function Tasks({ part, item }: { part: string; item: string }) {
  const location = useLocation()
  const nav = useNavigate()
  if (part === 'job' && /^g[0-9a-f]{12}$/.test(item))
    return <Navigate replace to={'/agent/goals/' + id(item)} />
  if (part === 'job' && item)
    return (
      <>
        <div>
          <button onClick={() => nav(location.state?.fromList || '/agent/tasks')}>返回任务列表</button>
        </div>
        <View key={item} path={'jobs/' + id(item)}>
          {(data) => <Job data={data} />}
        </View>
      </>
    )
  return (
    <>
      <Nav
        base="tasks"
        current={part || 'list'}
        items={{
          list: '统一列表',
          work: '私聊进度',
          reminders: '日程与 DDL',
          recovery: '接续与恢复',
          exports: 'PDF 核验',
          tools: '工具与权限',
        }}
      />
      {part === 'work' ? (
        <Work />
      ) : part === 'reminders' ? (
        <Reminders key={item} selected={item} />
      ) : part === 'recovery' ? (
        <Recovery />
      ) : part === 'exports' ? (
        <Exports />
      ) : part === 'tools' ? (
        <Tools />
      ) : (
        <Inventory />
      )}
    </>
  )
}
