import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import { Empty, ErrorState, Loading, Modal, Switch } from '../ui'
import { apiUrl, get, operationId, post } from '../api'
import {
  Choices,
  External,
  Field,
  id,
  Line,
  Nav,
  Pager,
  Projects,
  root,
  type Row,
  stamp,
  Text,
  useAction,
  View,
} from './common'
import Documents from './documents'
import { Draft } from './inbox'

const projectLabels: Record<string, string> = { active: '可用', pending: '待确认', archived: '已归档' }
const statuses: Record<string, string> = {
  active: '生效中',
  candidate: '待补充证据',
  pending: '待确认归属',
  invalid: '已失效',
}

function Candidate({ r, choices }: { r: Row; choices: Row[] }) {
  const a = useAction()
  const [project, pick] = useState(r.project)
  const change = (action: string) =>
    a.send(
      'memory/records',
      { action, project, item: r.id, version: r.version },
      { ask: action === 'confirm' ? '采用此记忆？有冲突的旧记录会失效。' : '删除此候选及历史版本？' },
    )
  return (
    <Line title={r.text} detail={r.previous ? '原记录 · ' + r.previous : statuses[r.status]}>
      <select aria-label="归入项目" value={project} onChange={(e) => pick(Number(e.target.value))}>
        <Projects projects={choices as { id: number; name: string }[]} />
      </select>
      <button disabled={a.disabled} onClick={() => change('confirm')}>
        采用记忆
      </button>
      <button disabled={a.disabled} onClick={() => change('forget')}>
        移除候选
      </button>
    </Line>
  )
}

export function Pending() {
  const [offset, move] = useState(0)
  const a = useAction()
  return (
    <>
      <View path={'projects/attention?offset=' + offset}>
        {(d) => (
          <section className="panel stack">
            <h2>任务与资料 · {d.total}</h2>
            {!d.total && <Empty title="没有待审批的任务、邮件或资料" />}
            {d.approvals.items.map((t: Row) => (
              <Line key={t.id} title={t.title} detail={t.schedule}>
                <Link to={'/agent/tasks/job/' + id(t.id)}>
                  {t.expired ? '已过期，重新核对' : '核对任务规则'}
                </Link>
              </Line>
            ))}
            {d.drafts.items.map((r: Row) => (
              <Draft key={r.id} draft={r} />
            ))}
            {d.records.items.map((r: Row) => (
              <Candidate key={r.id + ':' + r.version} r={r} choices={d.choices} />
            ))}
            {d.proposals.items.map((p: Row) => (
              <Line key={p.id} title={'项目草稿 · ' + p.name} detail={p.keywords.join('、')}>
                {['confirm', 'delete'].map((action, i) => (
                  <button
                    key={action}
                    disabled={a.disabled}
                    onClick={() =>
                      a.send(
                        'memory/projects',
                        { action, project: p.id, version: p.version, confirmed: true },
                        { ask: (i ? '丢弃' : '建立') + '项目「' + p.name + '」？' },
                      )
                    }
                  >
                    {i ? '丢弃草稿' : '采纳项目'}
                  </button>
                ))}
              </Line>
            ))}
            <Pager
              offset={offset}
              size={d.page_size}
              more={['approvals', 'drafts', 'records', 'proposals'].some(
                (k) => d[k].total > offset + d.page_size,
              )}
              move={move}
            />
          </section>
        )}
      </View>
      <View path="goals">
        {(d) => {
          const goals = d.goals.filter((g: Row) => g.pending || g.state === 'awaiting')
          return (
            <section className="panel">
              <h2>长期目标 · {goals.length}</h2>
              {goals.map((g: Row) => (
                <Line key={g.id} title={g.spec.objective}>
                  <Link to={'/agent/goals/' + id(g.id) + (g.pending ? '/events' : '')}>
                    {g.pending ? '核对事件 · ' + g.pending : '确认执行范围'}
                  </Link>
                </Line>
              ))}
              {!goals.length && <Empty title="没有待确认的目标或事件" />}
            </section>
          )
        }}
      </View>
    </>
  )
}

function Report({ rid, close }: { rid: string; close: () => void }) {
  return (
    <Modal title="研究报告" onClose={close} wide>
      <View path={'reports/' + id(rid)}>
        {(r) => (
          <div className="stack">
            <h2>{r.title}</h2>
            <strong>{r.summary}</strong>
            <Text>{r.body}</Text>
            {!!r.sources.length && <h3>原文与核验时间</h3>}
            {r.sources.map((s: Row, i: number) => (
              <Line
                key={i}
                title={<External url={s.url}>{s.title || s.url}</External>}
                detail={'发布 ' + (s.published || '未标注') + ' · 核验 ' + s.checked}
              />
            ))}
          </div>
        )}
      </View>
    </Modal>
  )
}

function Reports() {
  const [offset, move] = useState(0)
  const [rid, read] = useState('')
  const a = useAction()
  return (
    <View path={'overview?view=reports&offset=' + offset}>
      {(d) => (
        <section className="panel">
          <h2>研究报告</h2>
          {d.reports.map((r: Row) => (
            <Line key={r.id} title={r.title} detail={stamp(r.created) + ' · #' + r.id}>
              <button onClick={() => read(r.id)}>阅读全文</button>
              <button
                className="danger"
                disabled={a.disabled}
                onClick={() =>
                  a.send(
                    'reports/' + id(r.id) + '/delete',
                    { confirm: true },
                    { ask: '删除报告「' + r.title + '」及关联私人记忆？' },
                  )
                }
              >
                删除
              </button>
            </Line>
          ))}
          {!d.reports.length && <Empty title="暂无研究报告" />}
          <Pager offset={offset} more={d.more_reports} move={move} />
          {rid && <Report key={rid} rid={rid} close={() => read('')} />}
        </section>
      )}
    </View>
  )
}

function ManageProjects() {
  const a = useAction()
  const [editing, set] = useState<Row>()
  const change = (p: Row, action: string, ask: string, extra: Row = {}) =>
    a.send(
      'memory/projects',
      { action, project: p.id || 0, version: p.version, confirmed: true, ...extra },
      { ask },
    )
  return (
    <View path="memory">
      {(d) => (
        <section className="panel">
          <div className="between">
            <h2>项目管理</h2>
            <div className="row">
              <button
                disabled={a.disabled || !d.settings.active}
                onClick={() => change({}, 'switch', '切回通用私聊范围？')}
              >
                切回通用
              </button>
              <button onClick={() => set({})}>新建项目</button>
            </div>
          </div>
          {d.projects.map((p: Row) => (
            <Line key={p.id} title={p.name} detail={[projectLabels[p.status], ...p.keywords].join(' · ')}>
              {p.status !== 'pending' && <Link to={'/agent/library/projects/' + p.id}>打开工作区</Link>}
              {p.status === 'active' ? (
                <>
                  <button
                    disabled={a.disabled || (d.settings.active === p.id && d.settings.pinned)}
                    onClick={() => change(p, 'switch', '切换到项目「' + p.name + '」？')}
                  >
                    设为当前
                  </button>
                  <button
                    disabled={a.disabled}
                    onClick={() => change(p, 'archive', '归档项目并停止召回其记忆？')}
                  >
                    归档
                  </button>
                </>
              ) : (
                <button
                  disabled={a.disabled}
                  onClick={() =>
                    change(
                      p,
                      p.status === 'pending' ? 'confirm' : 'restore',
                      '确认启用项目「' + p.name + '」？',
                    )
                  }
                >
                  {p.status === 'pending' ? '确认创建' : '恢复'}
                </button>
              )}
              <button onClick={() => set(p)}>编辑</button>
              <button
                disabled={a.disabled}
                className="danger"
                onClick={() =>
                  change(p, 'delete', '永久删除「' + p.name + '」及其私人记忆、文件、历史和索引？')
                }
              >
                删除
              </button>
            </Line>
          ))}
          {!d.projects.length && <Empty title="暂无项目" />}
          {editing && (
            <Modal
              key={editing.id || 'new'}
              title={editing.id ? '编辑项目' : '新建项目'}
              onClose={() => set(undefined)}
            >
              <form
                className="stack"
                onSubmit={async (e) => {
                  e.preventDefault()
                  const fd = new FormData(e.currentTarget)
                  const name = String(fd.get('name')).trim(),
                    keywords = String(fd.get('keywords'))
                      .split(/[,，]/)
                      .map((k) => k.trim())
                      .filter(Boolean)
                  if (
                    await change(editing, editing.id ? 'edit' : 'create', '确认保存项目「' + name + '」？', {
                      name,
                      keywords,
                    })
                  )
                    set(undefined)
                }}
              >
                <Field title="项目名称">
                  <input name="name" maxLength={64} required defaultValue={editing.name} />
                </Field>
                <Field title="匹配关键词（逗号分隔）">
                  <input name="keywords" defaultValue={editing.keywords?.join('，')} />
                </Field>
                <button className="primary" disabled={a.disabled}>
                  确认保存
                </button>
              </form>
              {editing.id && editing.status !== 'pending' && (
                <details>
                  <summary>合并至其他项目</summary>
                  {d.projects
                    .filter((p: Row) => p.id !== editing.id && p.status === 'active')
                    .map((p: Row) => (
                      <Line key={p.id} title={p.name}>
                        <button
                          disabled={a.disabled}
                          onClick={async () => {
                            if (
                              await change(
                                editing,
                                'merge',
                                '移动所有记忆和文件至「' + p.name + '」并删除原项目？',
                                { target: p.id },
                              )
                            )
                              set(undefined)
                          }}
                        >
                          合并到此项目
                        </button>
                      </Line>
                    ))}
                </details>
              )}
            </Modal>
          )}
        </section>
      )}
    </View>
  )
}

function Workspace({ item }: { item: string }) {
  const nav = useNavigate()
  const [offset, move] = useState(0)
  const [rid, read] = useState('')
  const [history, show] = useState<number>()
  const a = useAction()
  const sections = {
    jobs: '任务',
    reports: '报告',
    files: '文件',
    entities: '人物与设备',
    memories: '其他记忆',
  }
  return (
    <View path={'projects?offset=' + offset + (item ? '&project=' + id(item) : '')}>
      {(d) => (
        <>
          <div className="between">
            <div className="row">
              <select
                aria-label="工作区项目"
                value={d.selected}
                onChange={(e) => nav('/agent/library/projects/' + e.target.value)}
              >
                <Projects projects={d.projects} />
              </select>
              {d.selected !== d.current &&
                !d.projects.some((p: Row) => p.id === d.selected && p.status === 'archived') && (
                  <button
                    disabled={a.disabled}
                    onClick={() =>
                      a.send(
                        'memory/projects',
                        { action: 'switch', project: d.selected },
                        { ask: '将当前浏览项目设为私聊范围？' },
                      )
                    }
                  >
                    切换私聊项目
                  </button>
                )}
            </div>
            <div className="row">
              <Link to={'/agent/library/documents/' + d.selected}>项目文件</Link>
              <Link to={'/agent/library/memory/' + d.selected}>私人记忆</Link>
              <Link to="/agent/library/manage">管理项目</Link>
            </div>
          </div>
          <div className="panel stack">
            <p className="muted small">
              私聊当前项目 · {d.projects.find((p: Row) => p.id === d.current)?.name || '通用'}
              。浏览项目不会改变私聊范围。
            </p>
            {Object.entries(sections).map(([key, title]) => (
              <section key={key}>
                <h3>
                  {title} · {d[key].total}
                </h3>
                {!d[key].items.length && <p className="small muted">当前页暂无{title}</p>}
                {d[key].items.map((r: Row) => (
                  <Line
                    key={r.id}
                    title={r.title || r.name || r.text || [r.subject, r.attribute, r.value].join(' · ')}
                    detail={r.schedule || r.label || stamp(r.created || r.updated || r.since || r.expires)}
                  >
                    {key === 'reports' && <button onClick={() => read(r.id)}>阅读全文</button>}
                    {key === 'jobs' && (
                      <Link to={'/agent/' + (r.state === 'goal' ? 'goals/' : 'tasks/job/') + id(r.id)}>
                        任务详情
                      </Link>
                    )}
                    {key === 'files' &&
                      d.documents_enabled &&
                      !d.projects.some((p: Row) => p.id === d.selected && p.status === 'archived') && (
                        <a
                          href={apiUrl(root + 'documents/' + id(r.id) + '/download?version=' + r.version)}
                          download={r.name}
                        >
                          下载
                        </a>
                      )}
                    {['entities', 'memories'].includes(key) && (
                      <button onClick={() => show(r.id)}>查看历史</button>
                    )}
                    {key === 'files' && <Link to={'/agent/library/documents/' + d.selected}>查看文件</Link>}
                  </Line>
                ))}
              </section>
            ))}
            <Pager
              offset={offset}
              size={d.page_size}
              more={Object.keys(sections).some((k) => d[k].total > offset + d.page_size)}
              move={move}
            />
          </div>
          {rid && <Report key={rid} rid={rid} close={() => read('')} />}
          {history && <MemoryHistory key={history} item={history} close={() => show(undefined)} />}
        </>
      )}
    </View>
  )
}

function MemoryHistory({ item, close }: { item: number; close: () => void }) {
  return (
    <Modal title="记忆历史" onClose={close}>
      <View path={'memory/' + item + '/history'}>
        {(data) =>
          data.items.length ? (
            data.items.map((r: Row) => (
              <Line key={r.version} title={r.text} detail={'版本 ' + r.version + ' · ' + stamp(r.at)} />
            ))
          ) : (
            <Empty title="暂无历史版本" />
          )
        }
      </View>
    </Modal>
  )
}

function Memories({ item }: { item: string }) {
  const [filter, set] = useState({ project: item, query: '', status: '', offset: 0, ref: '' })
  const [edit, open] = useState<Row>()
  const [history, show] = useState<number>()
  const a = useAction()
  const { query, project, status, offset, ref } = filter
  const q = useQuery<Row>({
    queryKey: [root + 'memory', project, status, offset, ref],
    gcTime: 0,
    retry: false,
    queryFn: ({ signal }) =>
      query
        ? post(
            root + 'memory/search',
            { query, project: project === '' ? null : Number(project), status, offset },
            { signal },
          )
        : get(
            root +
              'memory?' +
              new URLSearchParams({ ...(project ? { project } : {}), status, offset: String(offset) }),
            signal,
          ),
  })
  const d = q.data
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!d) return <Loading />
  const cfg = d.settings,
    active = d.projects.filter((p: Row) => p.status === 'active')
  const policies: Record<string, string> = {
    memory: '启用私人记忆',
    learning: '从主人发言中学习',
    private_qwen: '私人任务使用 Qwen',
  }
  for (const k of Object.keys(d.tasks)) policies['qwen_' + k] = d.tasks[k]
  return (
    <>
      <div className="panel">
        <div className="between">
          <h2>私人记忆 · {d.total}</h2>
          <button disabled={!cfg.memory} onClick={() => open({ action: 'create', project: Number(project) })}>
            新增记忆
          </button>
        </div>
        <details>
          <summary>学习与私人分流 · 待学习 {d.learning_queue} 条</summary>
          {d.batch && (
            <p className="muted small">
              近 7 天 · 完成 {d.batch.completed} / {d.batch.attempts} 批 · 共 {d.batch.items} 条 · 合并少发{' '}
              {d.batch.combined} 次 · 取消 {d.batch.cancelled} 批 · 跳过 {d.batch.skipped} 批
            </p>
          )}
          {Object.entries(policies).map(([k, label]) => (
            <Line key={k} title={label}>
              <Switch
                label={label}
                checked={!!cfg[k]}
                disabled={a.disabled}
                onChange={(value) =>
                  a.send(
                    'memory/policy',
                    { revision: cfg.revision, changes: { [k]: value } },
                    {
                      ask:
                        k === 'private_qwen' && value
                          ? '允许将已选任务所需的脱敏邮件正文、私聊和记忆等发送到第三方 Qwen 服务器？'
                          : k === 'learning' && !value
                            ? '关闭学习将丢弃待学习内容。继续？'
                            : '确认' + (value ? '开启' : '关闭') + label + '？',
                    },
                  )
                }
              />
            </Line>
          ))}
          <button
            className="danger"
            disabled={a.disabled}
            onClick={() =>
              a.send(
                'memory/records',
                { action: 'clear', confirmed: true, version: cfg.epoch },
                { ask: '永久清空全部项目的私人记忆、历史版本、待学习内容和索引？' },
              )
            }
          >
            清空全部私人记忆
          </button>
        </details>
      </div>
      <form
        className="toolbar"
        onSubmit={(e) => {
          e.preventDefault()
          const fd = new FormData(e.currentTarget)
          set({
            project: String(fd.get('project')),
            status: String(fd.get('status')),
            query: String(fd.get('query')).trim(),
            offset: 0,
            ref: operationId(),
          })
        }}
      >
        <select name="project" aria-label="记忆项目" defaultValue={project}>
          <option value="">全部项目</option>
          <Projects projects={d.projects.filter((p: Row) => p.status !== 'pending')} />
        </select>
        <select name="status" aria-label="记忆状态" defaultValue={status}>
          <option value="">全部状态</option>
          <Choices choices={statuses} />
        </select>
        <input
          name="query"
          type="search"
          aria-label="搜索私人记忆"
          placeholder="搜索私人记忆"
          maxLength={80}
          defaultValue={query}
        />
        <button>查询</button>
      </form>
      <section className="panel">
        {d.items.map((r: Row) => (
          <Line
            key={r.id}
            title={r.text}
            detail={[
              statuses[r.status],
              d.kinds[r.kind],
              d.projects.find((p: Row) => p.id === r.project)?.name || '通用',
              '召回 ' + r.hits + ' 次',
              stamp(r.updated),
            ].join(' · ')}
          >
            {['candidate', 'pending'].includes(r.status) && (
              <button onClick={() => open({ ...r, action: 'confirm' })}>确认</button>
            )}
            {!d.projects.some((p: Row) => p.id === r.project && p.status === 'archived') && (
              <button onClick={() => open({ ...r, action: 'edit' })}>更正</button>
            )}
            {r.status !== 'pending' && (
              <button onClick={() => open({ ...r, action: 'move' })}>调整归属</button>
            )}
            <button onClick={() => show(r.id)}>历史</button>
            <button
              className="danger"
              disabled={a.disabled}
              onClick={() =>
                a.send(
                  'memory/records',
                  { action: 'forget', item: r.id, version: r.version },
                  { ask: '删除这条记忆、历史版本和向量？' },
                )
              }
            >
              忘记
            </button>
          </Line>
        ))}
        {!d.items.length && <Empty title="没有符合条件的记忆" />}
        <Pager
          offset={offset}
          size={25}
          more={offset + 25 < d.total}
          move={(n) => set({ ...filter, offset: n })}
        />
      </section>
      {edit && (
        <Modal key={edit.id || 'new'} title="保存私人记忆" onClose={() => open(undefined)}>
          <form
            className="stack"
            onSubmit={async (e) => {
              e.preventDefault()
              const fd = new FormData(e.currentTarget)
              if (
                await a.send(
                  'memory/records',
                  {
                    action: edit.action,
                    item: edit.id || 0,
                    version: edit.version,
                    project: Number(fd.get('project')),
                    kind: edit.kind || fd.get('kind'),
                    text: String(fd.get('text') || '').trim(),
                  },
                  { ask: '确认保存到所选项目？如有冲突，原记录会失效。' },
                )
              )
                open(undefined)
            }}
          >
            <Field title="记忆归属">
              <select name="project" defaultValue={edit.project}>
                <Projects projects={active} />
              </select>
            </Field>
            {edit.action === 'create' && (
              <Field title="记忆类型">
                <select name="kind" defaultValue="semantic">
                  <Choices choices={d.kinds} />
                </select>
              </Field>
            )}
            {['edit', 'create'].includes(edit.action) ? (
              <Field title="记忆内容">
                <textarea maxLength={600} name="text" required defaultValue={edit.text} />
              </Field>
            ) : (
              <Text>{edit.text}</Text>
            )}
            <p className="small muted">工作记忆保存 24 小时，其他确认信息长期保留。请勿填写凭据或验证码。</p>
            <button className="primary" disabled={a.disabled}>
              确认保存
            </button>
          </form>
        </Modal>
      )}
      {history && <MemoryHistory key={history} item={history} close={() => show(undefined)} />}
    </>
  )
}

export default function Library({ part, item }: { part: string; item: string }) {
  return (
    <>
      <Nav
        base="library"
        current={part || 'projects'}
        items={{
          projects: '项目工作区',
          manage: '项目管理',
          documents: '私人文件',
          memory: '私人记忆',
          reports: '研究报告',
        }}
      />
      {part === 'reports' ? (
        <Reports />
      ) : part === 'documents' ? (
        <Documents key={item} item={item} />
      ) : part === 'memory' ? (
        <Memories key={item} item={item} />
      ) : part === 'manage' ? (
        <ManageProjects />
      ) : (
        <Workspace key={item} item={item} />
      )}
    </>
  )
}
