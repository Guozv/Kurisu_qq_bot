import { useState } from 'react'
import { Link } from 'react-router-dom'
import { post, request, useQueryPath } from '../api'
import { Badge, Empty, Modal } from '../ui'
import {
  Choices,
  GROUPS,
  Metrics,
  Pager,
  Status,
  params,
  stamp,
  useAction,
  useSearch,
  type Group,
  type Data,
} from './common'
import s from './groups.module.css'

const categories = {
  event: '事件',
  fact: '事实',
  decision: '约定决定',
  meme: '群内老梗',
  discussion: '专题讨论',
  knowledge: '群内共识',
}
const statuses: Record<string, string> = {
  active: '生效中',
  pending: '待核对',
  invalid: '已失效',
  expired: '已过期',
  scheduled: '未生效',
}
const origins: Record<string, string> = {
  owner: '主人确认',
  self: '本人表述',
  observed: '互动观察',
  reported: '转述',
  evidenced: '来源已核对',
  uncertain: '尚未证实',
  meme: '玩笑和梗',
  suggestion: '建议',
  legacy: '旧记录',
}
export default function Memories({ g, uid }: { g: Group; uid?: string }) {
  const path = GROUPS + '/' + g.id + '/memories'
  const base = '/groups/' + g.id + '/'
  const members = useSearch(),
    long = useSearch()
  const [category, filter] = useState('')
  const result = useQueryPath<Data>(
    path +
      '?' +
      params({
        ...(uid ? { member: uid } : {}),
        member_query: members.query,
        member_offset: members.offset,
        query: long.query,
        category,
        offset: long.offset,
      }),
  )
  const [combine, pick] = useState<Data>()
  const [editing, edit] = useState<Data>()
  const [version, show] = useState<Data>()
  const [center, expand] = useState(false)
  const { disabled, run } = useAction()
  const d = result.data
  const review = (entry: Data, action: string) => {
    if (
      ['confirm', 'invalidate'].includes(action) &&
      !confirm((action === 'confirm' ? '确认' : '失效') + '记忆「' + entry.topic + '」？')
    )
      return
    void run(() => post(path + '/' + entry.id + '/review', { action, version: entry.version }))
  }
  if (d && (d.group_id !== g.id || (d.member?.id || '') !== (uid || '')))
    return <Empty title="记忆范围不一致，请重新选择" />
  return (
    <>
      {uid ? (
        <div className="between">
          <h2>
            {d?.member?.name} · QQ {uid}
          </h2>
          <Link to={base + 'memories'}>返回全群记忆</Link>
        </div>
      ) : (
        <details className="panel" onToggle={(e) => expand(e.currentTarget.open)}>
          <summary>记忆中心 · 质量、话题、事件、待核对与回复依据</summary>
          {center && <Center path={path} show={show} />}
        </details>
      )}
      <div className="small muted">
        {uid
          ? '画像仅属于这位成员。关联的群聊摘要与长期记忆也可能包含其他人的发言。'
          : '画像按成员保存。短期摘要和长期记忆由全群共享，点成员可查看关联记录。'}
      </div>
      <div className={s.cards}>
        <section className="panel stack">
          <h2>
            成员画像 {d && '· ' + (uid ? d.profile.active.length + ' 条' : d.members.profile_count + ' 人')}
          </h2>
          {!uid && members.search('搜索昵称、名片、别名或 QQ 号')}
          {!d ? (
            <Status query={result} />
          ) : uid ? (
            <div className={s.list}>
              {d.member.in_directory && <Link to={base + 'members/' + uid}>查看成员详情 ↗</Link>}
              <p>{d.profile.bio || '暂无人工底稿'}</p>
              {d.profile.active.map((i: Data, n: number) => (
                <article key={n}>
                  <Badge>{i.kind}</Badge> {i.text}
                </article>
              ))}
              <details>
                <summary>历史画像 · {d.profile.history.length} 条</summary>
                <p>{d.profile.history_summary}</p>
                {d.profile.history.map((i: Data, n: number) => (
                  <p key={n}>{i.text}</p>
                ))}
              </details>
            </div>
          ) : (
            <div>
              {d.members.items.map((m: Data) => (
                <div key={m.id} className="field-row">
                  <Link to={base + 'memories/' + m.id}>
                    {m.name} · {m.id}
                  </Link>
                  <span className="muted small">
                    动态 {m.facts} · 短期 {m.short_count} · 长期 {m.long_count}
                  </span>
                </div>
              ))}
              <Pager size={12} total={d.members.total} offset={members.offset} page={members.page} />
            </div>
          )}
        </section>
        <section className="panel stack">
          <h2>短期摘要 {d && '· ' + d.short.segments.length + ' 段'}</h2>
          {d && (
            <>
              <span className="muted small">
                最近 {d.short.ttl_hours} 小时 · 两小时内到期 {d.short.expiring} 段
              </span>
              {d.short.backlog && (
                <span className="muted small">
                  待压缩 {d.short.backlog.pending} 条 · 待重试 {d.short.backlog.retry_batches} 批
                </span>
              )}
              <p className={s.prose}>{d.short.summary || (!d.short.segments.length && '暂无有效摘要。')}</p>
              {!!d.short.segments.length && (
                <details open={!!uid}>
                  <summary>查看来源分段</summary>
                  {[...d.short.segments].reverse().map((seg: Data, i: number) => (
                    <div key={i} className={s.record}>
                      <small>
                        {stamp(seg.start_at)} 至 {stamp(seg.end_at)}
                      </small>
                      <p>{seg.text}</p>
                      <small className="muted">{seg.participants.join('、')}</small>
                    </div>
                  ))}
                </details>
              )}
            </>
          )}
        </section>
      </div>
      <section className="panel stack">
        <div className="between">
          <h2>长期记忆</h2>
          {d?.long.stats && (
            <span className="small muted">
              使用 {d.long.stats.total} / {d.long.max_items} 条 · 向量索引 {d.long.stats.indexed} /{' '}
              {d.long.stats.active}
            </span>
          )}
        </div>
        <div className="toolbar">
          {long.search('搜索长期记忆', 80)}
          <select
            value={category}
            aria-label="筛选记忆类别"
            onChange={(e) => {
              filter(e.target.value)
              long.page(0)
            }}
          >
            <option value="">全部类别</option>
            {Object.entries(categories).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
          {d && <Pager size={30} total={d.long.total} offset={long.offset} page={long.page} />}
        </div>
        {!uid && <Recall path={path} />}
        {combine && (
          <div className="notice between">
            保留「{combine.topic}」，请选择要并入的另一条记忆。
            <button onClick={() => pick(undefined)}>取消合并</button>
          </div>
        )}
        {d && (
          <div className={s.list}>
            {!d.long.items.length && <Empty title="暂无匹配的长期记忆" />}
            {d.long.items.map((i: Data) => (
              <article key={i.id}>
                <div className="between">
                  <strong>{i.topic}</strong>
                  <Badge tone={i.conflict ? 'warn' : 'muted'}>
                    {i.conflict ? '待核对' : statuses[i.status]} · {i.category_label}
                  </Badge>
                </div>
                <p className="small muted">
                  {i.time_range} · {origins[i.origin] || '旧记录'} · 版本 {i.version} · 支持证据{' '}
                  {i.support_count} 条 · 访问 {i.access_count} 次
                </p>
                <p>{i.summary}</p>
                {uid && (
                  <p className="small muted">该成员 · {i.member_roles?.join('、') || '仅出现在来源分段'}</p>
                )}
                <p className="small muted">
                  {Object.entries((i.roles as Record<string, Data>) || {})
                    .map(([key, r]) => key + ' ' + r.count + ' 人 ' + r.names.join('、'))
                    .join(' · ')}
                </p>
                <div className="row">
                  <button onClick={() => show(i)}>版本历史</button>
                  <button disabled={disabled} onClick={() => review(i, i.pinned ? 'unpin' : 'pin')}>
                    {i.pinned ? '取消置顶' : '置顶'}
                  </button>
                  <button disabled={disabled} onClick={() => review(i, 'confirm')}>
                    确认
                  </button>
                  {i.status !== 'invalid' && (
                    <button disabled={disabled} onClick={() => review(i, 'invalidate')}>
                      设为失效
                    </button>
                  )}
                  {!uid && i.status === 'active' && !i.conflict && !i.parent_id && (
                    <>
                      <button disabled={disabled} onClick={() => edit({ action: 'edit', item: i })}>
                        编辑
                      </button>
                      <button disabled={disabled} onClick={() => edit({ action: 'split', item: i })}>
                        拆分
                      </button>
                      {!combine ? (
                        <button disabled={disabled} onClick={() => pick(i)}>
                          合并
                        </button>
                      ) : (
                        combine.id !== i.id &&
                        !i.pinned && (
                          <button
                            className="primary"
                            disabled={disabled}
                            onClick={() => edit({ action: 'merge', item: combine, second: i })}
                          >
                            并入所选记忆
                          </button>
                        )
                      )}
                    </>
                  )}
                  {!uid && (
                    <button
                      className="danger"
                      disabled={disabled}
                      onClick={() => {
                        if (confirm('删除「' + g.name + '」的长期记忆「' + i.topic + '」？'))
                          void run(() =>
                            request(path + '/' + i.id + '?version=' + i.version, { method: 'DELETE' }),
                          )
                      }}
                    >
                      删除
                    </button>
                  )}
                </div>
              </article>
            ))}
          </div>
        )}
      </section>
      {editing && (
        <Curate
          path={path}
          action={editing.action}
          item={editing.item}
          second={editing.second}
          close={(saved) => {
            edit(undefined)
            if (saved) pick(undefined)
          }}
        />
      )}
      {version && <Versions path={path} item={version} close={() => show(undefined)} />}
    </>
  )
}

function Versions({ path, item, close }: { path: string; item: Data; close: () => void }) {
  const result = useQueryPath<{ versions: Data[] }>(path + '/' + item.id + '/history')
  return (
    <Modal title={'版本历史 · ' + item.topic} onClose={close}>
      {!result.data ? (
        <Status query={result} />
      ) : (
        result.data.versions.map((v) => (
          <div className={s.record} key={v.version}>
            <strong>
              版本 {v.version} · {statuses[v.status]} · {stamp(v.updated_at)}
            </strong>
            <p>
              {v.topic} · {v.summary}
            </p>
          </div>
        ))
      )}
    </Modal>
  )
}

function Center({ path, show }: { path: string; show: (item: Data) => void }) {
  const { run, disabled } = useAction()
  function decide(row: Data, approve: boolean) {
    if (approve && !confirm('采纳「' + row.reason + '」并更正「' + row.item.topic + '」？')) return
    void run(() => post(path + '/feedback', { id: row.record, approve }))
  }
  function review(item: Data, action: string) {
    if (confirm((action === 'confirm' ? '采用' : '排除') + '「' + item.topic + '」？'))
      void run(() => post(path + '/' + item.id + '/review', { action, version: item.version }))
  }
  const [days, set] = useState('7')
  const [panel, change] = useState('overview')
  const [offset, page] = useState(0)
  const result = useQueryPath<Data>(path + '/center?' + params({ days, panel, offset }))
  const d = result.data,
    q = d?.quality
  return (
    <div className="stack">
      <div className="between">
        <Choices
          label="记忆分析"
          items={{
            overview: '质量概览',
            topics: '近期话题',
            events: '事件时间线',
            conflicts: '待核对',
            traces: '回复依据',
          }}
          value={panel}
          onChange={(v) => {
            change(v)
            page(0)
          }}
        />
        {panel === 'overview' && (
          <Choices
            label="统计时段"
            items={{ 1: '今天', 7: '近 7 天', 30: '近 30 天' }}
            value={days}
            onChange={set}
          />
        )}
      </div>
      {!d ? (
        <Status query={result} />
      ) : q ? (
        <Metrics
          values={{
            处理消息: q.processed,
            新建: q.new,
            更新: q.updated,
            待核对: q.waiting,
            待补证: q.pending,
            纠错建议: q.reviews,
            召回命中率: q.hit_rate == null ? '—' : q.hit_rate + '%',
            模型调用: q.calls,
          }}
        />
      ) : (
        <div className={s.list}>
          {d.items.map((row: Data, i: number) => (
            <article key={i}>
              <strong>{row.title || row.topic || row.item?.topic || stamp(row.at)}</strong>
              <p>{row.summary || row.item?.summary || row.reason}</p>
              {panel === 'topics' && (
                <small>
                  {stamp(row.at)} · {row.people} 人 · {row.count} 条消息
                </small>
              )}
              {panel === 'traces' && (
                <p>
                  {row.profiles.map((m: Data) => m.name + ' · 版本 ' + m.revision).join('、')}{' '}
                  {row.short_at ? '短期摘要 ' + stamp(row.short_at) : ''}
                </p>
              )}
              {panel === 'events' && (
                <div className="between">
                  <span className="muted">
                    {[
                      row.event?.session,
                      row.event?.date,
                      row.event?.time,
                      row.event?.place,
                      statuses[row.status],
                      stamp(row.updated_at),
                    ]
                      .filter(Boolean)
                      .join(' · ')}
                  </span>
                  <button onClick={() => show(row)}>查看变更</button>
                </div>
              )}
              {row.refs?.map((ref: Data) => (
                <button key={ref.id} onClick={() => show(ref)}>
                  {ref.method} · {ref.topic} · 版本 {ref.version}
                </button>
              ))}
              {panel === 'conflicts' && (
                <>
                  {row.original && <p>当前记录 · {row.original.summary}</p>}
                  {row.reason && <p>{row.reason}</p>}
                  {row.stale && <p className="warn-text">原记录已有变化，请重新核对。</p>}
                  <div className="row">
                    <button onClick={() => show(row.original || row.item)}>核对历史</button>
                    {row.type === 'suggestion' ? (
                      <>
                        <button disabled={disabled || row.stale} onClick={() => decide(row, true)}>
                          采纳建议
                        </button>
                        <button disabled={disabled} onClick={() => decide(row, false)}>
                          忽略建议
                        </button>
                      </>
                    ) : (
                      <>
                        <button disabled={disabled} onClick={() => review(row.item, 'confirm')}>
                          采用这条
                        </button>
                        <button disabled={disabled} onClick={() => review(row.item, 'invalidate')}>
                          排除这条
                        </button>
                      </>
                    )}
                  </div>
                </>
              )}
            </article>
          ))}
          <Pager total={d.total} page={page} offset={offset} size={d.size} />
        </div>
      )}
    </div>
  )
}

function Recall({ path }: { path: string }) {
  const [query, set] = useState('')
  const [result, show] = useState<Data>()
  const { disabled, run } = useAction()
  return (
    <details>
      <summary>本群召回测试</summary>
      <div className="stack">
        <span className="small muted">仅查询本群记忆，不保存问题或增加访问次数。</span>
        <form
          className="toolbar"
          onSubmit={(e) => {
            e.preventDefault()
            void run(
              async () => show(await post(path + '/preview', { query: query.trim() })),
              '已完成本地检索',
            )
          }}
        >
          <input
            type="search"
            aria-label="输入测试问题"
            placeholder="输入测试问题"
            maxLength={256}
            disabled={disabled}
            value={query}
            onChange={(e) => {
              set(e.target.value)
              show(undefined)
            }}
          />
          <button disabled={disabled || !query.trim()}>测试召回</button>
        </form>
        {result && (
          <div>
            <p>
              {result.used_vectors ? '向量和关键词' : '关键词'} · 命中 {result.count} 条
            </p>
            <p className={s.prose}>{result.text}</p>
          </div>
        )}
      </div>
    </details>
  )
}

const edits: Record<string, string> = { edit: '编辑', merge: '合并', split: '拆分' }
function Curate({
  path,
  item,
  second,
  action,
  close,
}: {
  path: string
  item: Data
  second?: Data
  action: string
  close: (saved: boolean) => void
}) {
  const { run, disabled, busy, failure } = useAction()
  const [dirty, mark] = useState(false)
  const [summary, update] = useState(item.summary + (second ? '\n' + second.summary : ''))
  const ref = ({ id, version }: Data) => ({ id, version })
  return (
    <Modal
      title={edits[action] + '记忆 · ' + item.topic}
      onClose={() => {
        if (!busy && (!dirty || confirm('放弃未保存的记忆编辑？'))) close(false)
      }}
    >
      <form
        className="stack"
        onChange={() => mark(true)}
        onSubmit={async (e) => {
          e.preventDefault()
          const values = new FormData(e.currentTarget)
          const fields = (prefix: string) => ({
            topic: String(values.get(prefix + 'topic')).trim(),
            category: values.get(prefix + 'category'),
            summary: String(values.get(prefix + 'summary')).trim(),
          })
          const payload: Data = { action, item: ref(item), fields: fields('') }
          if (second) payload.other = ref(second)
          if (action === 'split') payload.other = fields('other')
          if (await run(() => post(path + '/curate', payload))) close(true)
        }}
      >
        <p className="muted">保留历史与清除关联。新内容标为主人确认，原自动证据不再作为新内容的依据。</p>
        {second && <p className="warn-text">「{second.topic}」会并入此条，第二条将标为失效。</p>}
        {(action === 'split' ? ['', 'other'] : ['']).map((prefix) => (
          <div key={prefix} className="stack">
            {action === 'split' && <h3>{prefix ? '新条目' : '保留条目'}</h3>}
            <label className="field">
              主题
              <input
                name={prefix + 'topic'}
                required
                maxLength={60}
                defaultValue={prefix ? '' : item.topic}
              />
            </label>
            <label className="field">
              分类
              <select name={prefix + 'category'} defaultValue={item.category}>
                {Object.entries(categories).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v}
                  </option>
                ))}
              </select>
            </label>
            <label className="field">
              正文
              <textarea
                name={prefix + 'summary'}
                rows={4}
                maxLength={360}
                required
                defaultValue={prefix ? '' : summary}
                onChange={(e) => {
                  if (!prefix) update(e.target.value)
                }}
              />
            </label>
          </div>
        ))}
        {summary.length > 360 && <p className="warn-text">合并后正文超出 360 字，请缩短。</p>}
        {failure && (
          <p role="alert" className="danger-text">
            {failure.message}
          </p>
        )}
        <button className="primary" disabled={disabled || summary.length > 360}>
          保存{edits[action]}
        </button>
      </form>
    </Modal>
  )
}
