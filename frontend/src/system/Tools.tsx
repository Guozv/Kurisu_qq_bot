import { lazy, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { ArrowUpRight, ChevronRight, Search, Send, SquareArrowOutUpRight } from 'lucide-react'
import { ApiError, acknowledge, apiUrl, pendingJobs, useQueryPath, useWritable } from '../api'
import { Badge, Detail, Empty, ErrorState, Loading, Modal, Split } from '../ui'
import {
  defaults,
  type Data,
  type Group,
  GroupSelect,
  jobs,
  Line,
  Links,
  Load,
  stamp,
  useAction,
  workspace,
} from './common'
import Poster from './Posters'
import css from './system.module.css'

const Downloads = lazy(() => import('../groups/Services').then((m) => ({ default: m.PersonalDownloads })))
type Input = {
  type: string
  name: string
  label: string
  required: boolean
  default?: string | number
  minimum?: number
  maximum?: number
  options: [string, string][]
}
type Spec = { kind: string; label: string; fields: Input[]; private: boolean; enabled: boolean }
type Reply = { text?: string; artifact_id?: string; has_image?: boolean }
const actionLabels: Record<string, string> = {
  'ui.top20.send': '补发海报',
  'ui.top20.broadcast': '广播海报',
  feature: '全局开关',
  'ui.refresh': '刷新目录',
  'ui.group.access': '群授权',
  'ui.group.backend': '群聊天后端',
  'ui.group.hybrid': '群分流',
  'ui.hybrid.enabled': '混合模式',
  'ui.hybrid.resume': '恢复分流',
  'ui.hybrid.check': '辅助模型测试',
  'ui.group.autoreply': '自动接话',
  'ui.group.stickers': '聊天配图',
  'ui.group.profiles': '群友画像',
  'ui.group.learning': '画像学习',
  'ui.group.subscription': '群订阅',
  'ui.group.backfill': 'Tibo 当日补发',
  'ui.group.reset': '清空群记忆',
  'ui.group.clear_profiles': '清空群画像',
  'ui.group.url_auto_summary': '链接自动概括',
  'ui.member.setting': '成员设置',
  'ui.cs.subscribe': '赛事关注',
  'ui.cs.defaults': '默认赛事订阅',
  'ui.task.create': '新建下载',
  'ui.task.cancel': '取消下载',
  'ui.task.resend': '重发下载',
  'ui.reminder.save': '保存提醒',
  'ui.reminder.complete': '完成提醒',
  'ui.reminder.delete': '删除提醒',
  'ui.model.backend': '聊天后端',
  'ui.model.select': '选择 GPT 模型',
  'ui.model.reasoning': '推理设置',
  'ui.query': '网页查询',
  'ui.artifact.send': '发送结果',
  'ui.sticker.upload': '上传表情',
  'ui.sticker.collection': '表情采集',
  'ui.sticker.delete': '删除表情',
  'ui.sticker.send': '发送表情',
  'ui.daily.resend': '补发日报',
  'ui.tibo.check': '检查 Tibo 公告',
  'ui.blacklist.remove': '解除回复限制',
  'ui.blacklist.add': '添加回复限制',
  'ui.private.reset': '清空私聊记忆',
}
const states: Record<string, string> = {
  queued: '等待处理',
  running: '执行中',
  done: '已完成',
  failed: '未完成',
  expired: '已过期',
  uncertain: '结果待核对',
}

function QueryInput({ field: f, groups }: { field: Input; groups: Group[] }) {
  if (f.type === 'group')
    return (
      <label className="field">
        {f.label}
        <select required name={f.name} defaultValue="">
          <option value="">选择已授权群</option>
          {groups
            .filter((g) => g.allowed)
            .map((g) => (
              <option key={g.id} value={g.id}>
                {g.name} · {g.id}
              </option>
            ))}
        </select>
      </label>
    )
  if (f.type === 'select' || f.type === 'year') {
    const year = Number(
      new Intl.DateTimeFormat('en', { timeZone: 'Asia/Shanghai', year: 'numeric' }).format(new Date()),
    )
    const options =
      f.type === 'year'
        ? Array.from({ length: 12 }, (_, i) => [String(year - i), String(year - i)])
        : f.options
    return (
      <label className="field">
        {f.label}
        <select name={f.name} defaultValue={f.default || options[0]?.[0]} required={f.required}>
          {options.map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
      </label>
    )
  }
  return (
    <label className="field">
      {f.label}
      {f.type === 'integer' ? (
        <input
          type="number"
          name={f.name}
          defaultValue={f.default}
          min={f.minimum}
          max={f.maximum}
          step={1}
          required={f.required}
        />
      ) : (
        <input name={f.name} maxLength={f.maximum || 2000} defaultValue={f.default} required={f.required} />
      )}
    </label>
  )
}

function Result({ value }: { value: Reply }) {
  const [target, select] = useState<string>()
  const canSendGroup = useWritable('groups')
  const a = useAction()
  return (
    <div className="stack">
      {value.text && <pre className={css.result}>{value.text}</pre>}
      {value.has_image && value.artifact_id && (
        <img
          className={css.image}
          alt="查询结果"
          src={apiUrl(workspace + 'artifacts/' + encodeURIComponent(value.artifact_id) + '/image')}
        />
      )}
      {value.artifact_id && (
        <button disabled={a.disabled} onClick={() => select('')}>
          <Send size={15} />
          选择接收目标
        </button>
      )}
      {target !== undefined && (
        <Modal title="发送查询结果" onClose={() => select(undefined)}>
          <Load path={workspace + 'groups'}>
            {({ items }) => {
              const to =
                target === '0'
                  ? '主人私聊'
                  : (items as Group[]).find((g) => g.id === target && g.allowed)?.name
              return (
                <div className="stack">
                  <GroupSelect
                    value={target}
                    onChange={select}
                    groups={canSendGroup ? items : []}
                    owner
                    title="选择接收目标"
                  />
                  <button
                    className="primary"
                    disabled={a.disabled || !to}
                    onClick={async () => {
                      if (
                        await a.execute(
                          'ui.artifact.send',
                          { artifact: value.artifact_id, group: target },
                          '将这条结果发送到「' + to + '」？',
                          '发送操作已完成',
                        )
                      )
                        select(undefined)
                    }}
                  >
                    确认发送
                  </button>
                </div>
              )
            }}
          </Load>
        </Modal>
      )}
    </div>
  )
}

function QueryTools({ items, groups }: { items: Spec[]; groups: Group[] }) {
  const [selected, set] = useState(items.find((x) => x.enabled)?.kind || items[0]?.kind)
  const [query, filter] = useState('')
  const [result, update] = useState<Reply>()
  const a = useAction()
  const spec = items.find((x) => x.kind === selected)
  const groupAccess = useWritable('groups')
  const groupRequired = spec?.fields.some((f) => f.type === 'group')
  const filtered = items.filter((x) =>
    (x.label + ' ' + x.kind).toLowerCase().includes(query.trim().toLowerCase()),
  )
  if (!items.length) return <Empty title="没有可用的查询工具" />
  return (
    <div className={css.columns}>
      <section className="panel stack">
        <div className="between">
          <h2>选择工具</h2>
          <label className={css.search}>
            <Search size={14} />
            <input
              type="search"
              aria-label="搜索查询工具"
              value={query}
              placeholder="按名称筛选"
              onChange={(e) => filter(e.target.value)}
            />
          </label>
        </div>
        <div className={css.channels}>
          {filtered.map((item) => (
            <button
              key={item.kind}
              aria-pressed={selected === item.kind}
              disabled={a.busy}
              onClick={() => {
                set(item.kind)
                update(undefined)
              }}
            >
              {item.label}
              {!item.enabled && <Badge>关</Badge>}
            </button>
          ))}
        </div>
        {!filtered.length && <Empty title="没有匹配的工具" />}
      </section>
      {spec && (
        <div className="stack">
          <form
            key={selected}
            className="panel stack"
            onChange={() => update(undefined)}
            onSubmit={async (e) => {
              e.preventDefault()
              const form = new FormData(e.currentTarget)
              const params: Data = { kind: spec.kind }
              for (const f of spec.fields) {
                const value = String(form.get(f.name) ?? '').trim()
                if (value || f.required) params[f.name] = f.type === 'integer' ? Number(value) : value
              }
              update(undefined)
              const r = await a.execute('ui.query', params, undefined, '')
              if (r?.data) update(r.data)
            }}
          >
            <h2>{spec.label}</h2>
            <p className="muted">
              {spec.private ? '结果仅供主人查看，无法转发。' : '结果仅在管理页显示，发送到 QQ 需要另行确认。'}
            </p>
            <fieldset className={css.inputs} disabled={a.busy}>
              {spec.fields.map((f) => (
                <QueryInput field={f} groups={groups} key={f.name} />
              ))}
            </fieldset>
            {!spec.enabled ? (
              <Link to="/system/features">此工具已关闭，前往全局开关</Link>
            ) : groupRequired && !groupAccess ? (
              <p className="notice">当前群管理仍为只读，暂时不能发起群范围查询。</p>
            ) : (
              <button className="primary" disabled={a.disabled}>
                {a.busy ? '查询中…' : '在网页查询'}
              </button>
            )}
          </form>
          {result && (
            <section className="panel stack">
              <h2>查询结果</h2>
              <Result value={result} />
            </section>
          )}
        </div>
      )}
    </div>
  )
}

function Daily({ data: d }: { data: Data }) {
  const a = useAction()
  const rows = d.daily.forward?.nodes || d.daily.forward?.messages || []
  return (
    <div className="stack">
      <div className={css.columns}>
        <section className="stack panel">
          <header className="between">
            <h2>AI 日报</h2>
            <span className="small muted">{d.daily.day}</span>
          </header>
          {d.daily.brief ? (
            <pre className={css.result}>{d.daily.brief}</pre>
          ) : (
            <Empty title="还没有生成日报" />
          )}
          {rows.length > 0 && (
            <details>
              <summary>查看详细日报</summary>
              {rows.map((row: Data | string, i: number) => {
                const text = typeof row === 'string' ? row : row.content || row.text
                return typeof text === 'string' ? (
                  <p key={i} className={css.result}>
                    {text}
                  </p>
                ) : null
              })}
            </details>
          )}
          <button
            disabled={a.disabled || !d.daily.brief}
            onClick={() => a.execute('ui.daily.resend', {}, '将完整日报补发到主人私聊？', '已请求补发')}
          >
            补发给主人
          </button>
        </section>
        <section className="stack panel">
          <header className="between">
            <h2>Tibo 公告</h2>
            <button
              disabled={a.disabled}
              onClick={() =>
                a.execute(
                  'ui.tibo.check',
                  {},
                  '立即检查新公告？符合条件的公告会发至所有已订阅群。',
                  '已请求检查',
                )
              }
            >
              立即检查
            </button>
          </header>
          <small className="muted">最近成功检查 · {stamp(d.tibo.last_success_at)}（北京时间）</small>
          {d.tibo.announcements?.length ? (
            d.tibo.announcements.map((r: Data) => (
              <article key={r.post_id} className="stack">
                <p className={css.result}>{r.body}</p>
                <div className="between">
                  <small className="subtle">入队 · {stamp(r.queued_at)}</small>
                  <a
                    target="_blank"
                    rel="noopener noreferrer"
                    href={'https://x.com/thsottiaux/status/' + encodeURIComponent(r.post_id)}
                  >
                    查看原帖 <ArrowUpRight size={14} />
                  </a>
                </div>
              </article>
            ))
          ) : (
            <Empty title="暂无公告" />
          )}
        </section>
      </div>
    </div>
  )
}
export function Tools({ part }: { part: string }) {
  return (
    <>
      <Links
        label="工具与订阅管理"
        links={{
          '/system/tools': '查询工具',
          '/system/tools/daily': '日报与公告',
          '/system/tools/posters': 'HLTV 海报',
          '/system/tools/downloads': '主人下载',
        }}
      />
      {part === 'posters' ||
      (part === 'daily' && new URLSearchParams(location.hash.split('?')[1]).has('group')) ? (
        <Poster />
      ) : part === 'daily' ? (
        <Load path={defaults}>{(d) => <Daily data={d} />}</Load>
      ) : part === 'downloads' ? (
        <Downloads />
      ) : (
        <Load path={workspace + 'queries'}>
          {(q) => (
            <Load path={workspace + 'groups'}>{(g) => <QueryTools items={q.items} groups={g.items} />}</Load>
          )}
        </Load>
      )}
    </>
  )
}

function Pending({ id }: { id: string }) {
  const reply = useQueryPath(jobs + '/' + encodeURIComponent(id), { refetchInterval: 5000 })
  const missing = reply.error instanceof ApiError && reply.error.status === 404
  const terminal = reply.data && !['running', 'queued'].includes(reply.data.state)
  return (
    <Line
      title={'操作 ' + id.slice(0, 8) + ' · ' + (states[reply.data?.state] || '待核对')}
      detail={
        missing
          ? '尚未找到回执。可点击原操作，确认后使用相同编号再次提交。'
          : reply.error?.message || reply.data?.result || '正在核对，请勿重复操作。'
      }
    >
      <button onClick={() => reply.refetch()}>重新核对</button>
      {terminal && (
        <button
          onClick={() => {
            if (
              reply.data.state !== 'uncertain' ||
              window.confirm('已向接收方核对过这笔操作？清除标记后，下一次提交会使用新编号。')
            )
              acknowledge(id)
          }}
        >
          已核对
        </button>
      )}
    </Line>
  )
}

export function Activity() {
  const [selected, open] = useState('')
  const [filter, set] = useState('')
  const [ids, save] = useState(pendingJobs)
  useEffect(() => {
    const sync = () => save(pendingJobs())
    window.addEventListener('kurisu-pending', sync)
    return () => window.removeEventListener('kurisu-pending', sync)
  }, [])
  const list = useQueryPath(jobs, { refetchInterval: ids.length ? 6000 : false })
  const rows: Data[] = list.data?.items || []
  const match = rows.find((x) => x.id === selected)
  const filtered = rows.filter((r) => !filter || r.state === filter)
  return (
    <div className="stack">
      {ids.length > 0 && (
        <section className="panel">
          <h2>本机待核对</h2>
          {ids.map((x) => (
            <Pending key={x} id={x} />
          ))}
        </section>
      )}
      <div className="between">
        <h2>
          最近操作 <Badge>{rows.length}</Badge>
        </h2>
        <select
          aria-label="筛选操作状态"
          value={filter}
          onChange={(e) => {
            set(e.target.value)
            open('')
          }}
        >
          <option value="">所有状态</option>
          {Object.entries(states).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
      </div>
      <Split
        detail={
          match && (
            <Detail onClose={() => open('')} title={actionLabels[match.action] || '管理操作'}>
              <div className="stack">
                <span className="mono small">{match.id}</span>
                <div>
                  {states[match.state]} · {stamp(match.created_at)}
                </div>
                {match.data?.group_id && match.data.group_id !== '0' && (
                  <Link to={'/groups/' + match.data.group_id + '/chat'}>
                    群 {match.data.group_id} <SquareArrowOutUpRight size={14} />
                  </Link>
                )}
                <pre className={css.result}>{match.result || '处理尚未结束'}</pre>
                {match.data?.artifact_id && <Result value={match.data} />}
              </div>
            </Detail>
          )
        }
      >
        {list.isError ? (
          <ErrorState error={list.error} retry={list.refetch} />
        ) : list.isPending ? (
          <Loading />
        ) : !filtered.length ? (
          <Empty title="没有匹配的操作" />
        ) : (
          <div className="panel flush table-wrap">
            <table>
              <thead>
                <tr>
                  <th>操作</th>
                  <th>状态</th>
                  <th className={css.hideMobile}>提交时间</th>
                  <th>详情</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map((row) => (
                  <tr
                    key={row.id}
                    className={css.clickable}
                    aria-selected={selected === row.id}
                    onClick={() => open(row.id)}
                  >
                    <td>
                      <button className={css.labelButton}>{actionLabels[row.action] || '管理操作'}</button>
                      <span className="small subtle">#{row.id.slice(0, 8)}</span>
                    </td>
                    <td>
                      <Badge
                        tone={
                          row.state === 'done'
                            ? 'ok'
                            : ['failed', 'uncertain'].includes(row.state)
                              ? 'warn'
                              : 'muted'
                        }
                      >
                        {states[row.state] || '待核对'}
                      </Badge>
                    </td>
                    <td className={css.hideMobile}>{stamp(row.created_at)}</td>
                    <td>
                      <ChevronRight size={15} />
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </Split>
    </div>
  )
}
