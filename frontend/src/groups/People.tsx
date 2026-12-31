import { useState } from 'react'
import { Link } from 'react-router-dom'
import { useQueryPath } from '../api'
import { Badge, Empty, Modal } from '../ui'
import {
  GROUPS,
  Grid,
  Pager,
  Status,
  Toggle,
  params,
  stamp,
  useAction,
  useSearch,
  type Group,
  type Data,
} from './common'
import s from './groups.module.css'

export { default as Memories } from './Memories'
const kinds: Record<string, string> = {
  fact: '事实',
  observation: '互动观察',
  joke: '群梗',
  recent: '近期状态',
  preference: '稳定偏好',
  temporary: '临时状态',
}
const sources: Record<string, string> = { owner: '主人编辑', self: '本人纠正', auto: '自动学习' }

export function Members({ g, uid }: { g: Group; uid?: string }) {
  const { query, offset, page, search } = useSearch()
  const result = useQueryPath<Data>(
    GROUPS + '/' + g.id + '/members?' + params({ query: uid || query, offset }),
  )
  const { disabled, submit } = useAction()
  const d = result.data
  const base = '/groups/' + g.id + '/'
  if (uid) {
    if (!d) return <Status query={result} />
    const m = d.items.find((item: Data) => item.id === uid)
    if (!m)
      return <Empty title="此成员不在当前群目录中" action={<Link to={base + 'members'}>返回成员列表</Link>} />
    return <Profile g={g} m={m} />
  }
  return (
    <section className="panel stack">
      <div className="between">
        {search('搜索昵称、名片、别名或 QQ 号')}
        <button disabled={disabled} onClick={() => submit('ui.refresh', { kind: 'members', group: g.id })}>
          刷新成员目录
        </button>
      </div>
      {!d ? (
        <Status query={result} />
      ) : (
        <>
          <div className="between muted small">
            {d.error || (d.stale ? '已缓存资料' : '目录已更新')} · {stamp(d.at)}
            <Pager total={d.total} offset={offset} page={page} size={50} />
          </div>
          <Grid
            rows={d.items as Data[]}
            empty="暂无匹配的成员"
            columns={[
              {
                header: '群成员',
                cell: ({ row: { original: m } }) => (
                  <div>
                    <Link to={base + 'members/' + m.id}>{m.name}</Link>{' '}
                    {m.kind === 'bot' && <Badge>机器人</Badge>} {m.cached_profile && <Badge>缓存</Badge>}
                    <div className="small muted mono">{m.id}</div>
                  </div>
                ),
              },
              {
                header: '画像',
                cell: ({ row }) => (row.original.has_profile ? <Badge tone="ok">已建立</Badge> : '未建立'),
              },
              { header: '学习设置', cell: ({ row }) => (row.original.learning ? '允许' : '已暂停') },
              {
                header: '回复限制',
                cell: ({ row: { original: m } }) =>
                  m.blocked_global ? '全局限制' : m.blocked_here ? '本群限制' : '无',
              },
              {
                header: '查看',
                cell: ({ row: { original: m } }) => (
                  <div className="row">
                    <Link to={base + 'members/' + m.id}>成员详情</Link>
                    <Link to={base + 'memories/' + m.id}>三层记忆</Link>
                  </div>
                ),
              },
            ]}
          />
        </>
      )}
    </section>
  )
}

function Profile({ g, m }: { g: Group; m: Data }) {
  const path = '/api/profiles/groups/' + g.id + '/members/' + m.id
  const result = useQueryPath<Data>(path)
  const [versions, show] = useState(false)
  const history = useQueryPath<{ items: Data[] }>(path + '/history', { enabled: versions })
  const [fact, editFact] = useState<Data>()
  const [edit, open] = useState<Data>()
  const { disabled, submit, run, versioned } = useAction()
  const base = '/groups/' + g.id + '/'
  const d = result.data
  if (!d) return <Status query={result} />
  if (d.group_id !== g.id || d.user_id !== m.id) return <Empty title="请重新选择成员" />
  const doc = d.document
  const change = (setting: string, enabled: boolean, confirmation?: string) =>
    submit('ui.member.setting', { group: g.id, user: m.id, setting, enabled }, confirmation)
  const mutate = (operation: string, payload: Data, confirmation: string) => {
    if (confirm(confirmation))
      void run(() =>
        versioned('/api/profiles/mutate', {
          group_id: g.id,
          user_id: m.id,
          operation,
          payload,
          revision: doc.revision,
        }),
      )
  }
  return (
    <>
      <div className="between">
        <Link to={base + 'members'}>← 返回成员列表</Link>
        <Link to={base + 'memories/' + m.id}>查看此成员的三层记忆 ↗</Link>
      </div>
      <div className={s.cards}>
        <section className="panel stack">
          <h2>
            {m.name} · QQ {m.id}
          </h2>
          <div className="small muted">
            版本 {doc.revision} · {stamp(doc.updated_at)} · {d.learning_active ? '学习中' : '学习未生效'}
          </div>
          <h3>当前生效画像</h3>
          {d.effective.aliases.length > 0 && <span>常见称呼 · {d.effective.aliases.join('、')}</span>}
          <p className={s.prose}>{d.effective.bio || '暂无画像内容'}</p>
          <div className="between">
            <h3>人工底稿</h3>
            <button disabled={disabled} onClick={() => open(d)}>
              编辑底稿
            </button>
          </div>
          <p className="muted">
            {d.base.nickname || '无昵称'} · {d.base.card || '无群名片'} ·{' '}
            {d.base.kind === 'bot' ? '机器人' : '真人'}
          </p>
          <p className={s.prose}>{d.base.bio || '暂无底稿'}</p>
        </section>
        <section className="panel">
          <h2>本群权限</h2>
          <Toggle
            label="允许学习此成员"
            checked={m.learning}
            disabled={disabled}
            onChange={(v) => change('profile_learning', v)}
          />
          <Toggle
            label="禁止回复此成员"
            checked={m.blocked_here}
            disabled={disabled}
            onChange={(v) => change('blacklist', v)}
            hint={m.blocked_global && '该成员同时受全局黑名单限制'}
          />
          <Toggle
            label="允许清空整群记忆"
            checked={m.reset_admin}
            disabled={disabled || m.owner}
            hint={m.owner && '主人始终拥有该权限'}
            onChange={(v) =>
              change(
                'reset_admin',
                v,
                (v ? '授予' : '撤销') + '「' + m.name + '」清空整个「' + g.name + '」记忆的权限？',
              )
            }
          />
        </section>
      </div>
      <section className="panel">
        <div className="between">
          <h2>
            动态信息 · {d.active_facts_count} / {d.max_facts}
          </h2>
          <button disabled={disabled} onClick={() => editFact({ data: d, value: {} })}>
            新增信息
          </button>
        </div>
        {!d.active_facts_count && <p className="muted">还没有动态信息。</p>}
        {doc.facts
          .filter((f: Data) => f.status !== 'deleted')
          .map((f: Data) => (
            <article className={s.record} key={f.id}>
              <div className="between">
                <span className="muted small">
                  {kinds[f.kind]} · {sources[f.source]} {f.pinned && '· 已固定'}{' '}
                  {f.status === 'candidate' && '· 待更多证据'}
                </span>
                <div className="row">
                  <button disabled={disabled} onClick={() => editFact({ data: d, value: f })}>
                    编辑
                  </button>
                  <button
                    className="danger"
                    disabled={disabled}
                    onClick={() =>
                      mutate('delete_fact', { id: f.id }, '删除「' + m.name + '」的这条动态信息？')
                    }
                  >
                    删除
                  </button>
                </div>
              </div>
              <p>{f.text}</p>
              {!!f.replaces?.length && <p className="small muted">替换旧内容 · {f.replaces.join('、')}</p>}
              {f.expires_at && <p className="small muted">到期时间 · {stamp(f.expires_at)}</p>}
              {!!f.evidence?.length && (
                <details>
                  <summary>学习依据 · {f.evidence.length} 条</summary>
                  {f.evidence.map((e: Data, i: number) => (
                    <p key={i}>
                      {stamp(e.at)} · {e.quote}
                    </p>
                  ))}
                </details>
              )}
            </article>
          ))}
        <details>
          <summary>历史画像 · 累计归档 {doc.history?.archived_total || 0} 条</summary>
          <p>{doc.history?.summary || '暂无历史摘要'}</p>
          {doc.history?.items?.map((item: Data) => (
            <div className="field-row" key={item.id}>
              <p>
                {stamp(item.archived_at)} · {item.text}
              </p>
              <button
                disabled={disabled}
                onClick={() =>
                  mutate('restore_history_item', { id: item.id }, '恢复「' + m.name + '」的这条历史信息？')
                }
              >
                恢复到活跃动态
              </button>
            </div>
          ))}
        </details>
        <details onToggle={(e) => show(e.currentTarget.open)}>
          <summary>修改记录与恢复</summary>
          {versions &&
            (!history.data ? (
              <Status query={history} />
            ) : (
              history.data.items.map((item, index, list) => (
                <div className="field-row" key={item.revision}>
                  <div>
                    版本 {item.revision} · {stamp(item.at)} ·{' '}
                    {item.actor === 'learner'
                      ? '自动学习'
                      : item.actor.startsWith('owner:')
                        ? '主人修改'
                        : item.actor.startsWith('member:')
                          ? '本人更正'
                          : '系统记录'}
                    <details>
                      <summary>查看前后内容</summary>
                      <h3>修改前</h3>
                      <p className={s.prose}>{snapshot(list[index + 1]?.snapshot)}</p>
                      <h3>修改后</h3>
                      <p className={s.prose}>{snapshot(item.snapshot)}</p>
                    </details>
                  </div>
                  <button
                    disabled={disabled || item.revision === doc.revision}
                    onClick={() =>
                      mutate(
                        'restore_version',
                        { revision: item.revision },
                        '将「' + m.name + '」人工与动态画像恢复到版本 ' + item.revision + '？',
                      )
                    }
                  >
                    恢复此版本
                  </button>
                </div>
              ))
            ))}
        </details>
        <details>
          <summary className="danger-text">清除画像数据</summary>
          <div className="row">
            <button
              className="danger"
              disabled={disabled}
              onClick={() =>
                mutate(
                  'clear_history',
                  {},
                  '仅清空「' + m.name + '」的历史画像摘要和归档？动态与人工底稿保留。',
                )
              }
            >
              仅清空历史画像
            </button>
            <button
              className="danger"
              disabled={disabled}
              onClick={() =>
                mutate(
                  'clear_dynamic',
                  {},
                  '清空「' + m.name + '」全部动态与历史画像及版本记录？人工底稿保留。',
                )
              }
            >
              清空动态画像
            </button>
          </div>
        </details>
      </section>
      {fact && <FactEditor data={fact.data} value={fact.value} close={() => editFact(undefined)} />}
      {edit && <BaseEditor data={edit} close={() => open(undefined)} />}
    </>
  )
}

function BaseEditor({ data, close }: { data: Data; close: () => void }) {
  const [base, change] = useState<Data>({ ...data.base, aliases: data.base.aliases.join('，') })
  const { run, versioned, disabled, failure } = useAction()
  async function save() {
    const { nickname, card, bio, kind, aliases } = base
    if (
      await run(() =>
        versioned('/api/profiles/mutate', {
          group_id: data.group_id,
          user_id: data.user_id,
          revision: data.document.revision,
          operation: 'upsert_base',
          payload: {
            nickname,
            card,
            bio,
            kind,
            aliases: aliases
              .split(/[,，]/)
              .map((s: string) => s.trim())
              .filter(Boolean),
          },
        }),
      )
    )
      close()
  }
  return (
    <Modal
      title={'编辑人工底稿 · QQ ' + data.user_id}
      onClose={() => {
        if (confirm('放弃底稿编辑？')) close()
      }}
      footer={
        <button className="primary" disabled={disabled} onClick={save}>
          保存人工底稿
        </button>
      }
    >
      <div className="stack">
        {Object.entries({ nickname: '昵称', card: '群名片', aliases: '别名（逗号分隔）', bio: '简介' }).map(
          ([key, label]) => (
            <label className="field" key={key}>
              {label}
              <textarea
                value={base[key]}
                rows={key === 'bio' ? 4 : 1}
                maxLength={key === 'bio' ? 400 : key === 'aliases' ? 1000 : 80}
                onChange={(e) => change({ ...base, [key]: e.target.value })}
              />
            </label>
          ),
        )}
        <label className="field">
          成员类型
          <select value={base.kind} onChange={(e) => change({ ...base, kind: e.target.value })}>
            <option value="human">真人</option>
            <option value="bot">机器人</option>
          </select>
        </label>
        {failure && (
          <p className="danger-text" role="alert">
            {failure.message} {failure.status === 409 && '草稿已保留，请复制后重新打开最新版本。'}
          </p>
        )}
      </div>
    </Modal>
  )
}

function snapshot(d?: Data) {
  return (
    [
      d?.base?.bio,
      ...(d?.document?.facts || [])
        .filter((i: Data) => i.status === 'active')
        .map((i: Data) => (kinds[i.kind] || '信息') + ' · ' + i.text),
      d?.document?.history?.summary,
    ]
      .filter(Boolean)
      .join('\n') || '无'
  )
}

function FactEditor({ data, value, close }: { data: Data; value: Data; close: () => void }) {
  const { run, versioned, disabled, busy, failure } = useAction()
  const [dirty, mark] = useState(false)
  return (
    <Modal
      title={(value.id ? '修改' : '新增') + '动态信息 · QQ ' + data.user_id}
      onClose={() => {
        if (!busy && (!dirty || confirm('放弃未保存的画像更改？'))) close()
      }}
    >
      <form
        className="stack"
        onChange={() => mark(true)}
        onSubmit={async (e) => {
          e.preventDefault()
          const values = Object.fromEntries(new FormData(e.currentTarget))
          const payload = {
            ...values,
            pinned: !!values.pinned,
            replaces: String(values.replaces)
              .split('\n')
              .map((s) => s.trim())
              .filter(Boolean),
            ...(value.id ? { id: value.id } : {}),
          }
          if (
            await run(() =>
              versioned('/api/profiles/mutate', {
                group_id: data.group_id,
                user_id: data.user_id,
                operation: 'upsert_fact',
                payload,
                revision: data.document.revision,
              }),
            )
          )
            close()
        }}
      >
        <label className="field">
          主题
          <input name="topic" required maxLength={80} defaultValue={value.topic} />
        </label>
        <label className="field">
          内容
          <textarea name="text" rows={3} required maxLength={240} defaultValue={value.text} />
        </label>
        <label className="field">
          信息类型
          <select name="kind" defaultValue={value.kind || 'fact'}>
            {Object.entries(kinds).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
        </label>
        <label className="field">
          新增别名
          <input name="alias" maxLength={60} defaultValue={value.alias} />
        </label>
        <label className="field">
          替代的旧句或旧别名（每行一条）
          <textarea name="replaces" maxLength={2000} defaultValue={value.replaces?.join('\n')} />
        </label>
        <label className="row">
          <input type="checkbox" name="pinned" defaultChecked={value.pinned ?? true} />
          固定信息，避免自动学习改写
        </label>
        {failure && (
          <p role="alert" className="danger-text">
            {failure.message}
          </p>
        )}
        <button className="primary" disabled={disabled}>
          保存信息
        </button>
      </form>
    </Modal>
  )
}
