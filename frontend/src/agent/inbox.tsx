import { useEffect, useState } from 'react'
import { Notifications } from './patrol'
import { Link } from 'react-router-dom'
import { apiUrl, operationId, post, useQueryPath } from '../api'
import { Empty, ErrorState, Loading, Modal, Switch } from '../ui'
import {
  Delivery,
  External,
  Field,
  id,
  Line,
  Nav,
  Pager,
  root,
  type Row,
  stamp,
  State,
  Text,
  useAction,
  useNonce,
  View,
} from './common'

function Original({ mid, close }: { mid: string; close: () => void }) {
  const path = 'mail/' + id(mid)
  return (
    <Modal title="邮件全文" onClose={close} wide>
      <View path={path}>
        {(d) => (
          <div className="stack">
            <h2>{d.subject || '无主题'}</h2>
            <span className="muted">
              {d.sender} · {stamp(d.stamp)}
            </span>
            <Text>{d.body}</Text>
            {Array.from({ length: d.images }, (_, i) => (
              <img
                key={i}
                loading="lazy"
                width={240}
                alt={'邮件图片 ' + (i + 1)}
                src={apiUrl(root + path + '/image/' + i)}
              />
            ))}
            {d.notes.map((s: string, i: number) => (
              <p key={i} className="warn-text">
                {s}
              </p>
            ))}
          </div>
        )}
      </View>
    </Modal>
  )
}

export function Draft({ draft: d }: { draft: Row }) {
  const a = useAction()
  const [open, set] = useState(false)
  const when = (d.old_due ? stamp(d.old_due) + ' → ' : '') + stamp(d.due)
  const change = (action: string, label: string) =>
    a.send(
      'mail/drafts/' + id(d.id),
      { action },
      { ask: label + '「' + d.title + '」 · 截止 ' + when + '？' },
    )
  const label = d.reminder ? '修改提醒 #' + d.reminder : '创建提醒'
  return (
    <Line
      title={d.title}
      detail={
        <>
          {when} · {d.subject}
          <div>{d.evidence ? '原文依据 · ' + d.evidence : '请核实原邮件后再确认。'}</div>
        </>
      }
    >
      <button onClick={() => set(true)}>查看原邮件</button>
      <button disabled={a.disabled} onClick={() => change('approve', label)}>
        {label}
      </button>
      {!!d.reminder && (
        <button disabled={a.disabled} onClick={() => change('create', '保留原提醒并另建')}>
          另建提醒
        </button>
      )}
      <button disabled={a.disabled} onClick={() => change('reject', '忽略草稿')}>
        忽略
      </button>
      {open && <Original mid={d.mail} close={() => set(false)} />}
    </Line>
  )
}

function Receipts({ items }: { items: Row[] }) {
  if (!items.length) return null
  return (
    <section className="panel">
      <h2>投递待核对</h2>
      {items.map((r) => (
        <Line
          key={r.id}
          title={r.title}
          detail={[
            stamp(r.created_at),
            r.phase === 'detail' ? '详情' : r.phase.endsWith('brief') ? '摘要' : '全文入口',
            r.status === 'failed' ? '发送失败' : '回执不明',
          ].join(' · ')}
        >
          <Delivery item={r} />
        </Line>
      ))}
    </section>
  )
}

function Preference({
  setting,
  label,
  value,
  hint,
}: {
  setting: string
  label: string
  value: boolean
  hint?: string
}) {
  const a = useAction()
  return (
    <Line title={label} detail={hint}>
      <Switch
        label={label}
        checked={value}
        disabled={a.disabled}
        onChange={(next) =>
          a.send(
            'digest/settings',
            { [setting]: next },
            {
              ask:
                setting === 'mail_read' && !next
                  ? '关闭后会删除近期 Gmail 查询记录，确认关闭？'
                  : '确认' + (next ? '启用' : '关闭') + label + '？' + (next && hint ? '\n' + hint : ''),
            },
          )
        }
      />
    </Line>
  )
}

function Mail() {
  const [offset, move] = useState(0)
  const [mid, set] = useState('')
  return (
    <View path={'mail?offset=' + offset}>
      {(d) => (
        <>
          <section className="panel">
            <Preference
              label="整理邮件并提取待确认事项"
              setting="mail_analysis"
              value={d.mail_analysis}
              hint="启用后短邮件也可能请求 GPT，长邮件可能补查。关闭时保留原文投递。"
            />
            <div className="row">
              <Link to="/system/features">普通 Gmail · {d.ordinary ? '已开启' : '已关闭'}</Link>
              <Link to="/agent/inbox/gemini">Gemini 转发 · {d.gemini ? '已开启' : '已关闭'}</Link>
            </div>
          </section>
          <Receipts items={d.attention} />
          {!!d.drafts.length && (
            <section className="panel">
              <h2>提醒草稿 · {d.drafts.length}</h2>
              {d.drafts.map((draft: Row) => (
                <Draft key={draft.id} draft={draft} />
              ))}
            </section>
          )}
          <section className="panel">
            <h2>最近的邮件</h2>
            {d.items.map((m: Row) => (
              <Line
                key={m.id}
                title={m.subject || '无主题'}
                detail={
                  <>
                    {m.gemini ? 'Gemini' : 'Gmail'} · {stamp(m.stamp)} · {m.sender}
                    {m.summary && <Text>{m.summary}</Text>}
                  </>
                }
              >
                <button onClick={() => set(m.id)}>查看全文</button>
              </Line>
            ))}
            {!d.items.length && <Empty title="暂无收录的邮件" />}
            <Pager size={30} offset={offset} move={move} more={d.more} />
          </section>
          {mid && <Original mid={mid} close={() => set('')} />}
        </>
      )}
    </View>
  )
}

const readNames: Record<string, string> = { search: '搜索', open: '邮件', thread: '会话', attachment: '附件' }
function Result({ mid, show }: { mid: string; show: (value: string) => void }) {
  const q = useQueryPath(root + 'inbox/' + id(mid), { staleTime: 0 })
  const a = useAction()
  const nonce = useNonce()
  const m = q.data
  useEffect(() => {
    if (q.isError || !m || !['queued', 'running'].includes(m.status)) return
    const timer = window.setTimeout(() => void q.refetch(), 2500)
    return () => clearTimeout(timer)
  }, [q.dataUpdatedAt, q.isError, m, q.refetch])
  const follow = async (kind: string, index: number) => {
    const payload = { parent: mid, kind, index }
    const data = await a.send(
      'inbox',
      { ...payload, nonce: nonce(payload) },
      {
        message: '已提交请求。',
        ask:
          kind === 'attachment'
            ? '临时导入所选附件到知识库并保存 24 小时？'
            : '确认从 Gmail 读取所选' + readNames[kind] + '？',
      },
    )
    if (data) show(data.id)
  }
  return (
    <Modal title="Gmail 查询结果" onClose={() => show('')} wide>
      {q.isError ? (
        <ErrorState error={q.error} />
      ) : !m ? (
        <Loading />
      ) : (
        <>
          <div className="row">
            <State value={m.status} />
            有效至 {stamp(m.expires)}
          </div>
          {m.status === 'failed' ? (
            <div className="danger-text">{m.error}</div>
          ) : (
            m.status === 'ready' && (
              <>
                {m.items ? (
                  m.items.length ? (
                    m.items.map((s: Row, i: number) => (
                      <Line key={i} title={s.subject} detail={s.sender + ' · ' + stamp(s.stamp)}>
                        <button disabled={a.disabled} onClick={() => follow('open', i)}>
                          阅读邮件
                        </button>
                        {m.kind === 'search' && (
                          <button disabled={a.disabled} onClick={() => follow('thread', i)}>
                            查看会话
                          </button>
                        )}
                      </Line>
                    ))
                  ) : (
                    <Empty title="没有匹配邮件" />
                  )
                ) : m.kind === 'open' ? (
                  <>
                    <h3>{m.subject}</h3>
                    <p>
                      {m.sender} · {stamp(m.stamp)}
                    </p>
                    <Text>{m.text}</Text>
                    <External url={m.url}>在 Gmail 打开原文{m.truncated ? '（此处为节选）' : ''}</External>
                    {m.files.map((f: Row, i: number) => (
                      <Line key={i} title={f.name} detail={Math.ceil(f.size / 1024) + ' KiB'}>
                        <button
                          disabled={a.disabled || !f.size || f.size > 20 * 1024 * 1024}
                          onClick={() => follow('attachment', i)}
                        >
                          临时导入附件
                        </button>
                      </Line>
                    ))}
                  </>
                ) : (
                  <p>已临时导入「{m.name}」，请在私人文件查看。</p>
                )}
              </>
            )
          )}
        </>
      )}
    </Modal>
  )
}

function Search() {
  const [mid, show] = useState('')
  const a = useAction()
  const [key, renew] = useState(operationId)
  return (
    <View path="inbox">
      {(d) => (
        <section className="panel stack">
          <Preference
            setting="mail_read"
            label="允许主动查询 Gmail"
            value={d.enabled}
            hint="仅按要求读取邮件，结果保留一小时，导入附件需另行确认。"
          />
          {d.active ? (
            <form
              className="toolbar"
              onSubmit={async (e) => {
                e.preventDefault()
                const query = String(new FormData(e.currentTarget).get('query')).trim()
                const data = await a.send(
                  'inbox',
                  { kind: 'search', query, nonce: key },
                  { ask: '将搜索条件发送至 Gmail 进行只读查询？', message: '已提交查询。' },
                )
                if (data) {
                  show(data.id)
                  renew(operationId())
                }
              }}
            >
              <input
                name="query"
                required
                maxLength={300}
                type="search"
                placeholder="关键词或 Gmail 搜索条件"
                aria-label="Gmail 搜索条件"
                onChange={() => renew(operationId())}
              />
              <button disabled={a.disabled}>搜索邮件</button>
            </form>
          ) : (
            <p className="muted">主动查询不可用，请核对私人助手和邮箱设置。</p>
          )}
          {d.recent.map((r: Row) => (
            <Line key={r.id} title={r.query || readNames[r.kind]} detail={stamp(r.created)}>
              <State value={r.status} />
              <button onClick={() => show(r.id)}>查看结果</button>
            </Line>
          ))}
          {mid && <Result key={mid} mid={mid} show={show} />}
        </section>
      )}
    </View>
  )
}

function Briefing() {
  const a = useAction()
  const links: Record<string, string> = {
    draft: '/agent/inbox/mail',
    mail: '/agent/inbox/mail',
    job: '/agent/tasks',
    report: '/agent/library/reports',
    service: '/system/analytics',
    ddl: '/agent/tasks/reminders',
  }
  return (
    <View path="briefing">
      {(d) => (
        <>
          <Receipts items={d.attention} />
          <section className="panel">
            <h2>个人动态</h2>
            {d.events.map((event: Row) => (
              <Line
                key={event.id}
                title={event.text}
                detail={['紧急', '重要', '汇总', '仅网页'][event.level] + ' · ' + stamp(event.at)}
              >
                {links[event.category] && <Link to={links[event.category]}>查看</Link>}
                <button
                  disabled={a.disabled}
                  onClick={() => a.send('digest/events/' + id(event.id) + '/dismiss', {})}
                >
                  忽略本次
                </button>
              </Line>
            ))}
            {!d.events.length && <Empty title={d.notices.proactive ? '暂无新动态' : '个人动态已关闭'} />}
          </section>
          <section className="panel">
            <h2>通知与早晚报</h2>
            <Preference
              setting="briefing"
              value={d.briefing}
              label="每日个人早报"
              hint={d.news_enabled ? '07:30 准备新闻，08:00 汇总待办。' : 'AI 日报已关闭，早报暂不发送。'}
            />
            {Object.entries({
              proactive: '个人动态',
              evening: '有进展时 21:00 发送晚报',
              urgent: '最后一小时提醒确认邮件待办',
              daytime: '白天及时通知重要变化',
            }).map(([key, label]) => (
              <Preference key={key} setting={key} value={d.notices[key]} label={label} />
            ))}
            <form
              className="toolbar"
              onSubmit={(e) => {
                e.preventDefault()
                void a.send('digest/settings', {
                  daily_limit: Number(new FormData(e.currentTarget).get('cap')),
                })
              }}
            >
              <Field title="每日主动消息上限（不含临近截止和早晚报）">
                <input
                  type="number"
                  name="cap"
                  required
                  min={0}
                  max={20}
                  defaultValue={d.notices.daily_limit}
                />
              </Field>
              <button disabled={a.disabled}>保存上限</button>
            </form>
          </section>
          {d.latest && (
            <section className="panel">
              <h2>{d.latest.title}</h2>
              <p>确认送达 {d.latest.receipts.length} / 2</p>
              <Text>{d.latest.brief}</Text>
              <Text>{d.latest.detail}</Text>
              {!!d.news.length && (
                <details>
                  <summary>完整新闻与参考来源</summary>
                  <Text>{d.news.join('\n\n')}</Text>
                </details>
              )}
            </section>
          )}
          {d.evening && (
            <section className="panel">
              <h2>{d.evening.title}</h2>
              <Text>{d.evening.text}</Text>
            </section>
          )}
        </>
      )}
    </View>
  )
}

const gemini = '/api/gemini-mail'
function Gemini() {
  const q = useQueryPath(gemini)
  const [mid, read] = useState('')
  const [sender, set] = useState<string>()
  const msg = useQueryPath(gemini + '/messages/' + id(mid), { enabled: !!mid })
  const a = useAction()
  const [nonce, renew] = useState(operationId)
  const d = q.data
  if (q.isError) return <ErrorState error={q.error} />
  if (!d) return <Loading />
  return (
    <>
      <section className="panel stack">
        <h2>Gemini 邮件转发</h2>
        <p className="muted">全文分段投递至主人 QQ，普通 Gmail 独立控制。新开启时仅转发之后的新邮件。</p>
        <form
          className="toolbar"
          onSubmit={async (e) => {
            e.preventDefault()
            const fd = new FormData(e.currentTarget)
            const body = {
              sender: String(fd.get('sender')).trim(),
              prefix: String(fd.get('prefix')).trim(),
              enabled: fd.get('enabled') === 'true',
            }
            if (await a.run(() => post(gemini + '/config', body), { ask: '确认保存 Gemini 邮件转发规则？' }))
              await q.refetch()
          }}
        >
          <Field title="发件邮箱">
            <input
              name="sender"
              type="email"
              value={sender ?? d.config.sender}
              onChange={(e) => set(e.target.value)}
            />
          </Field>
          <Field title="邮件主题前缀">
            <input name="prefix" defaultValue={d.config.prefix} />
          </Field>
          <Field title="转发开关">
            <select name="enabled" defaultValue={String(d.config.enabled)}>
              <option value="false">关闭</option>
              <option value="true">开启</option>
            </select>
          </Field>
          <button disabled={a.disabled}>保存规则</button>
        </form>
        <div className="row">
          {d.health.status === 'ok' ? '正常' : d.health.error || '等待检查'} · 最近检查 {stamp(d.health.at)}
          <button
            disabled={a.disabled || ['queued', 'running'].includes(d.requests[0]?.state)}
            onClick={async () => {
              if (
                await a.run(() => post(gemini + '/refresh', { id: nonce }), {
                  ask: '读取最近七天匹配主题的邮件样例？不会发送 QQ。',
                  message: '已安排读取邮件样例。',
                })
              ) {
                renew(operationId())
                await q.refetch()
              }
            }}
          >
            读取近七天样例
          </button>
          <button onClick={() => void q.refetch()}>刷新收信状态</button>
          {d.requests[0] && <State value={d.requests[0].state} />}
        </div>
        {d.messages.map((m: Row) => (
          <Line key={m.id} title={m.subject} detail={m.sender + ' · ' + stamp(m.stamp)}>
            <button onClick={() => set(m.sender)}>选用发件人</button>
            <button onClick={() => read(m.id)}>全文预览</button>
            <button
              disabled={a.disabled}
              onClick={async () => {
                const r = await a.run(
                  () => post(gemini + '/messages/' + id(m.id) + '/send', { confirmed: true }),
                  { ask: '将此邮件完整发送到主人 QQ？已发送分段不会重复发送。', message: '已提交补发请求。' },
                )
                if (r) await q.refetch()
              }}
            >
              补发到 QQ
            </button>
          </Line>
        ))}
        {!d.messages.length && <Empty title="暂无邮件样例" />}
      </section>
      <section className="panel">
        <h2>投递记录</h2>
        {d.deliveries.map((r: Row) => (
          <Line
            key={r.id}
            title={
              r.dedupe_key.includes(':image:')
                ? '图片'
                : r.dedupe_key.includes(':source')
                  ? '原邮件入口'
                  : '正文分段'
            }
            detail={stamp(r.created_at) + ' ' + (r.last_error || '')}
          >
            <State value={r.status} />
          </Line>
        ))}
        {!d.deliveries.length && <Empty title="暂无投递记录" />}
      </section>
      {mid && (
        <Modal title="Gemini 邮件全文" onClose={() => read('')}>
          {msg.isError ? (
            <ErrorState error={msg.error} />
          ) : msg.data ? (
            <Text>{msg.data.text || '无文字正文'}</Text>
          ) : (
            <Loading />
          )}
        </Modal>
      )}
    </>
  )
}
export default function Inbox({ part }: { part: string }) {
  return (
    <>
      <Nav
        base="inbox"
        current={part || 'mail'}
        items={{
          mail: '邮件中心',
          search: 'Gmail 查询',
          notifications: '通知中心',
          briefing: '通知与早晚报',
          gemini: 'Gemini 转发',
        }}
      />
      {part === 'notifications' ? (
        <Notifications />
      ) : part === 'briefing' ? (
        <Briefing />
      ) : part === 'search' ? (
        <Search />
      ) : part === 'gemini' ? (
        <Gemini />
      ) : (
        <Mail />
      )}
    </>
  )
}
