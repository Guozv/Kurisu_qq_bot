import { useLayoutEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { apiUrl, job, queryClient, useQueryPath } from '../api'
import { Badge, Empty, Modal } from '../ui'
import {
  Choices,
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

export function Subscriptions({ data }: { data: Data }) {
  const { group: g, subscriptions: sub, flags } = data
  const group = g.id
  const { disabled, submit, run, busy, writable } = useAction()
  // Keep a completed subscription, but never start the next job after leaving its group.
  const active = useRef(false)
  useLayoutEffect(() => {
    active.current = writable
    return () => {
      active.current = false
    }
  }, [group, writable])
  const [schedule, show] = useState<Data>()
  const [kind, choose] = useState('')
  const [url, set] = useState('')
  const [selected, tick] = useState<string[]>([])
  const [partial, report] = useState('')
  const directory = useQueryPath<Data>(
    kind === 'event' ? '/api/workspace/events' : '/api/workspace/cs-directory',
    { enabled: !!kind },
  )
  const [query, search] = useState('')
  const subscribe = (source: string, type = kind, enabled = true) =>
    submit('ui.cs.subscribe', { group, kind: type, source, enabled })
  const list = directory.data && (kind === 'event' ? directory.data.items : directory.data.teams)
  return (
    <>
      <div className={s.cards}>
        <section className="panel">
          <h2>公告与优惠</h2>
          <strong>Tibo 额度与新功能公告</strong>
          <Choices
            label="本群 Tibo 公告板块"
            items={{ off: '不接收', reset: '重置相关', product: 'GPT / Codex 动态', all: '全部公告' }}
            value={sub.tibo ? sub.tibo_section || 'all' : 'off'}
            disabled={disabled}
            onChange={(section) =>
              submit('ui.group.subscription', {
                group,
                service: 'tibo',
                enabled: section !== 'off',
                ...(section !== 'off' && { section }),
              })
            }
          />
          <p className="muted small">
            {!flags.tibo && '全局开关已关闭，订阅设置保留。'}
            重置含自动重置和手动次数。其他额度调整、套餐和功能归入动态。闲聊不推送。
          </p>
          <button
            disabled={disabled || !sub.tibo || !flags.tibo}
            onClick={() =>
              submit(
                'ui.group.backfill',
                { group },
                '只给「' + g.name + '」按当前板块补发今天尚未接收的 Tibo 公告？',
              )
            }
          >
            补发今天公告
          </button>
          <Toggle
            label="Steam 优惠推送"
            checked={sub.steam}
            disabled={disabled}
            hint={!flags.steam ? '全局开关关闭，订阅设置保留' : '发送到「' + g.name + '」'}
            onChange={(enabled) => submit('ui.group.subscription', { group, service: 'steam', enabled })}
          />
        </section>
        <section className="panel">
          <h2>赛事推送</h2>
          <Toggle
            label="加入默认赛事订阅群"
            checked={sub.default_cs}
            disabled={disabled}
            onChange={(enabled) => submit('ui.cs.defaults', { group, enabled })}
          />
          <Toggle
            label="年度 Top 20 推送"
            checked={sub.top20}
            disabled={disabled}
            onChange={(v) => subscribe('top20', 'top20', v)}
          />
          <div className="between">
            <Link to={'/system/tools/posters?group=' + group}>Top 20 海报与偷谱榜 ↗</Link>
            <button
              disabled={disabled || !sub.cs.length}
              onClick={() =>
                run(async () => {
                  const result = await job('ui.query', { kind: 'hltv_schedule', group })
                  show(result.data)
                  return result
                })
              }
            >
              查看本群赛程
            </button>
          </div>
        </section>
      </div>
      <section className="panel stack">
        <div className="between">
          <h2>赛事与战队 · {sub.cs.length}</h2>
          <div className="row">
            <button onClick={() => choose('event')}>近期赛事</button>
            <button onClick={() => choose('team')}>战队目录</button>
          </div>
        </div>
        {!sub.cs.length && <Empty title="暂未关注赛事或战队" />}
        {sub.cs.map((i: Data) => (
          <div className="field-row" key={i.kind + i.source_id}>
            <span className="row">
              <Badge>{i.kind === 'team' ? '战队' : '赛事'}</Badge>
              {/^https:\/\/(www\.)?hltv\.org\//i.test(i.url) ? (
                <a href={i.url} target="_blank" rel="noopener noreferrer">
                  {i.name}
                </a>
              ) : (
                i.name
              )}
            </span>
            <button disabled={disabled} onClick={() => subscribe(i.source_id, i.kind, false)}>
              取消关注
            </button>
          </div>
        ))}
      </section>
      {schedule && (
        <Modal title={'本群赛程 · ' + g.name} onClose={() => show(undefined)}>
          <div className="stack">
            <p className={s.prose}>{schedule.text || '暂无文字结果'}</p>
            {schedule.has_image && schedule.artifact_id && (
              <img
                className={s.preview}
                alt="赛程图片"
                src={apiUrl(
                  '/api/workspace/artifacts/' + encodeURIComponent(schedule.artifact_id) + '/image',
                )}
              />
            )}
            {schedule.artifact_id && (
              <button
                disabled={disabled}
                onClick={async () => {
                  if (
                    await submit(
                      'ui.artifact.send',
                      { artifact: schedule.artifact_id, group },
                      '将赛程发送到「' + g.name + '」？',
                    )
                  )
                    show(undefined)
                }}
              >
                发送到本群
              </button>
            )}
          </div>
        </Modal>
      )}
      {kind && (
        <Modal
          title={kind === 'event' ? '近期赛事' : '战队目录'}
          onClose={() => {
            if (!busy) {
              choose('')
              search('')
              set('')
              tick([])
              report('')
            }
          }}
        >
          <div className="stack">
            <div className="toolbar">
              <input
                type="search"
                placeholder="搜索名称"
                value={query}
                onChange={(e) => search(e.target.value)}
              />
              {kind === 'event' && (
                <button
                  disabled={disabled}
                  onClick={() => submit('ui.refresh', { kind: 'events', force: true })}
                >
                  刷新赛事目录
                </button>
              )}
            </div>
            <div className="toolbar">
              <input
                type="url"
                aria-label="HLTV 公开链接"
                placeholder="HLTV 公开链接"
                value={url}
                onChange={(e) => set(e.target.value)}
              />
              <button
                disabled={disabled || !url.trim()}
                onClick={async () => {
                  if (await subscribe(url.trim())) set('')
                }}
              >
                添加关注
              </button>
            </div>
            {kind === 'event' && directory.data && (
              <div className="between">
                <span className="small muted">
                  {directory.data.error || '赛事缓存 · ' + stamp(directory.data.at)}
                </span>
                <button
                  className="primary"
                  disabled={disabled || !selected.length}
                  onClick={async () => {
                    report('')
                    const remaining = [...selected]
                    const route = window.location.hash
                    const ok = await run(async () => {
                      for (const source of selected) {
                        if (!active.current || route !== window.location.hash) {
                          throw new Error('群聊或权限已变化，已停止提交剩余赛事。')
                        }
                        await job('ui.cs.subscribe', { group, kind: 'event', source, enabled: true })
                        remaining.shift()
                        tick([...remaining])
                      }
                    }, '已关注所选赛事')
                    if (!ok) {
                      // A partial batch can have successful jobs even though the overall action failed.
                      if (remaining.length < selected.length)
                        void queryClient.invalidateQueries({ queryKey: [GROUPS + '/' + group] })
                      report(
                        '已完成 ' +
                          (selected.length - remaining.length) +
                          ' 项，未确认 ' +
                          remaining.length +
                          ' 项，请核对后继续。',
                      )
                    }
                  }}
                >
                  关注所选赛事（{selected.length}）
                </button>
              </div>
            )}
            {partial && (
              <p role="alert" className="warn-text">
                {partial}
              </p>
            )}
            {!list ? (
              <Status query={directory} />
            ) : list.length === 0 ? (
              <Empty title="暂无缓存目录" />
            ) : (
              list
                .filter((i: Data) => i.name.toLowerCase().includes(query.toLowerCase()))
                .map((i: Data) => {
                  const active = sub.cs.some(
                    (c: Data) => c.kind === kind && String(c.source_id) === String(i.id),
                  )
                  return (
                    <div key={i.id} className="field-row">
                      <span>
                        {i.name} {i.start_at ? stamp(i.start_at) : ''}
                      </span>
                      {kind === 'event' && !active ? (
                        <label className="row">
                          <input
                            type="checkbox"
                            aria-label={'选择' + i.name}
                            disabled={disabled}
                            checked={selected.includes(i.id)}
                            onChange={(e) =>
                              tick(
                                e.target.checked ? [...selected, i.id] : selected.filter((id) => id !== i.id),
                              )
                            }
                          />
                          选择
                        </label>
                      ) : (
                        <button disabled={disabled || active} onClick={() => subscribe(i.id)}>
                          {active ? '已关注' : '关注'}
                        </button>
                      )}
                    </div>
                  )
                })
            )}
          </div>
        </Modal>
      )}
    </>
  )
}

export function PersonalDownloads() {
  return <Tasks g={{ id: '0', name: '主人私聊' }} />
}

export function Tasks({ g }: { g: Pick<Group, 'id' | 'name'> }) {
  const personal = g.id === '0'
  const [provider, select] = useState('')
  const [state, filter] = useState('')
  const { query, offset, page, search } = useSearch()
  const result = useQueryPath<{ items: Data[]; total: number }>(
    '/api/workspace/tasks?' + params({ group: g.id, provider, state, query, offset }),
  )
  const { disabled, submit } = useAction(personal ? 'system' : 'groups')
  const [create, open] = useState(false)
  const [kind, choose] = useState('bili')
  const [source, set] = useState('')
  const [index, number] = useState('0')
  const [original, check] = useState(false)
  const d = result.data
  return (
    <section className="panel stack">
      <div className="between">
        <h2>下载任务 · {g.name}</h2>
        <button className="primary" disabled={disabled} onClick={() => open(true)}>
          新建下载任务
        </button>
      </div>
      <div className="toolbar">
        {search('搜索任务标题')}
        <Choices
          label="来源"
          value={provider}
          items={{ '': '全部来源', bili: 'B 站', pixiv: 'Pixiv' }}
          onChange={(v) => {
            select(v)
            page(0)
          }}
        />
        <select
          aria-label="任务状态"
          value={state}
          onChange={(e) => {
            filter(e.target.value)
            page(0)
          }}
        >
          {Object.entries({
            '': '全部状态',
            active: '进行中',
            failed: '失败',
            sent: '已完成',
            cancelled: '已取消',
            uncertain: '待确认',
          }).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        <button onClick={() => result.refetch()}>刷新任务</button>
      </div>
      {!d ? (
        <Status query={result} />
      ) : (
        <>
          <Grid
            rows={d.items}
            empty="暂无符合条件的下载任务"
            columns={[
              { header: '标题', accessorKey: 'title' },
              { header: '来源', cell: ({ row }) => (row.original.provider === 'bili' ? 'B 站' : 'Pixiv') },
              { header: '创建时间', cell: ({ row }) => stamp(row.original.created_at) },
              {
                header: '状态',
                cell: ({ row }) => (
                  <Badge tone={row.original.state === 'sent' ? 'ok' : row.original.error ? 'warn' : 'muted'}>
                    {row.original.label}
                  </Badge>
                ),
              },
              {
                header: '操作',
                cell: ({ row: { original: i } }) => {
                  const payload = { group: g.id, provider: i.provider, task: i.id }
                  return (
                    <div className="row">
                      {i.can_cancel && (
                        <button
                          disabled={disabled}
                          onClick={() => submit('ui.task.cancel', payload, '取消任务「' + i.title + '」？')}
                        >
                          取消任务
                        </button>
                      )}
                      {i.can_resend &&
                        ['重发', '以文件重发'].map((name, n) => (
                          <button
                            key={name}
                            disabled={disabled}
                            onClick={() =>
                              submit(
                                'ui.task.resend',
                                { ...payload, as_file: !!n },
                                '将「' + i.title + '」' + name + '到「' + g.name + '」？',
                              )
                            }
                          >
                            {name}
                          </button>
                        ))}
                    </div>
                  )
                },
              },
            ]}
          />
          <Pager total={d.total} offset={offset} page={page} size={50} />
        </>
      )}
      {create && (
        <Modal title={'新建下载 · ' + g.name} onClose={() => open(false)}>
          <form
            className="stack"
            onSubmit={async (e) => {
              e.preventDefault()
              const payload = {
                group: g.id,
                provider: kind === 'bili' ? 'bili' : 'pixiv',
                source: source.trim(),
                ...(kind === 'bili'
                  ? {}
                  : {
                      novel: kind === 'novel',
                      page: kind === 'novel' ? 0 : +index,
                      original: kind === 'pixiv' && original,
                    }),
              }
              if (
                await submit(
                  'ui.task.create',
                  payload,
                  '下载完成后发送至「' + g.name + '」' + (personal ? '' : '（' + g.id + '）') + '？',
                )
              ) {
                open(false)
                set('')
              }
            }}
          >
            <Choices
              label="下载来源"
              items={{ bili: 'B 站视频', pixiv: 'Pixiv 插画', novel: 'Pixiv 小说' }}
              value={kind}
              onChange={choose}
            />
            <label className="field">
              作品链接或编号
              <input value={source} required onChange={(e) => set(e.target.value)} />
            </label>
            {kind === 'pixiv' && (
              <>
                <label className="field">
                  页码（0 表示全部）
                  <input
                    type="number"
                    min="0"
                    max="1000"
                    value={index}
                    onChange={(e) => number(e.target.value)}
                  />
                </label>
                <label>
                  <input type="checkbox" checked={original} onChange={(e) => check(e.target.checked)} />
                  下载原图
                </label>
              </>
            )}
            <button className="primary" disabled={disabled || !source.trim()}>
              {personal ? '创建并发送到主人私聊' : '创建并发送到本群'}
            </button>
          </form>
        </Modal>
      )}
    </section>
  )
}
