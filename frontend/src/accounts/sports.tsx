import { useEffect, useRef, useState } from 'react'
import { ExternalLink } from 'lucide-react'
import { get, job, post, request, useQueryPath, useWritable } from '../api'
import { Badge, Empty, ErrorState, Loading, Modal, Switch, useNotify } from '../ui'
import { Line, message, png, type Row, sports, stamp, useOnLeave, useOperation } from './shared'
import css from './accounts.module.css'

type User = { qq: number; label: string; active: boolean; has_password: boolean; is_owner: boolean }
type Invitation = { qq: number; url: string; expires_at: number }

function RouteMap({ qq, close }: { qq: number; close: () => void }) {
  const [page, setPage] = useState(1)
  const [history, set] = useState<Row>()
  const [error, fail] = useState('')
  const [task, select] = useState<number>()
  const [image, show] = useState('')
  const [issue, warn] = useState('')
  const prefix = sports + '/' + qq
  useOnLeave(close)
  useEffect(() => {
    const controller = new AbortController()
    set(undefined)
    fail('')
    get(prefix + '/routes?page=' + page, controller.signal)
      .then((data) => {
        if (!controller.signal.aborted) set(data)
      })
      .catch((e) => {
        if (!controller.signal.aborted) fail(message(e))
      })
    return () => controller.abort()
  }, [prefix, page])
  useEffect(() => {
    const controller = new AbortController()
    show('')
    warn('')
    request(prefix + (task ? '/jobs/' + task : '') + '/route/image', { signal: controller.signal })
      .then(png)
      .then((src) => {
        if (!controller.signal.aborted) show(src)
      })
      .catch((e) => {
        if (!controller.signal.aborted) warn(message(e))
      })
    return () => controller.abort()
  }, [prefix, task])
  const view = (n?: number) => {
    if (n !== task) {
      show('')
      select(n)
    }
  }
  return (
    <Modal title={'QQ ' + qq + ' · 路线与历史轨迹'} onClose={close} wide>
      <div className="stack">
        <div className="notice">
          {task
            ? '任务 #' + task + ' · 历史图使用原始留存坐标，不代表学校已审核有效。'
            : '当前配置路线，尚不能作为已完成运动的凭证。'}
        </div>
        {issue ? (
          <p role="alert" className="warn-text">
            {issue}
          </p>
        ) : image ? (
          <img className={css.route} alt="校园跑路线地图" src={image} />
        ) : (
          <Loading />
        )}
        <div className="row">
          <button aria-pressed={!task} onClick={() => view()}>
            当前配置路线
          </button>
          {history?.jobs.map((r: Row) => (
            <button key={r.id} aria-pressed={task === r.id} onClick={() => view(r.id)}>
              #{r.id} · {r.day} · 查看轨迹
            </button>
          ))}
        </div>
        {error ? (
          <p className="danger-text">{error}</p>
        ) : (
          history &&
          history.pages > 1 && (
            <div className="row">
              <button disabled={page === 1} onClick={() => setPage(page - 1)}>
                上一页
              </button>
              第 {page} / {history?.pages} 页
              <button disabled={page === history?.pages} onClick={() => setPage(page + 1)}>
                下一页
              </button>
            </div>
          )
        )}
      </div>
    </Modal>
  )
}

function Invite({ entry, close }: { entry: Invitation; close: () => void }) {
  const ref = useRef<HTMLInputElement>(null)
  const [note, set] = useState('')
  useOnLeave(close)
  useEffect(() => {
    const timer = window.setTimeout(close, Math.max(0, entry.expires_at * 1000 - Date.now()))
    return () => clearTimeout(timer)
  }, [entry.expires_at, close])
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(entry.url)
      set('已复制，请仅发给对应本人。')
    } catch {
      ref.current?.select()
      set('请手动复制选中的链接。')
    }
  }
  return (
    <Modal title={'QQ ' + entry.qq + ' 的一次性设置链接'} onClose={close}>
      <div className="stack">
        <div className="notice">
          链接 24 小时内单次有效，截止 {stamp(entry.expires_at)}
          。请仅发给对应本人，由本人设置密码。关闭后不再显示。
        </div>
        <label className="field">
          一次性设置链接
          <input className={css.secret} ref={ref} value={entry.url} readOnly autoComplete="off" />
        </label>
        <div className="row">
          <button onClick={copy}>复制链接</button>
          <span role="status">{note}</span>
        </div>
      </div>
    </Modal>
  )
}

function Members({ close, pick }: { close: () => void; pick: (qq: string, name: string) => void }) {
  const g = useQueryPath('/api/workspace/groups')
  const groups: Row[] = g.data?.items.filter((r: Row) => r.allowed) || []
  const [choice, choose] = useState('')
  const group = choice || groups[0]?.id || ''
  const writable = useWritable('groups')
  const a = useOperation()
  const [offset, move] = useState(0)
  const [query, set] = useState('')
  const q = useQueryPath(
    '/api/workspace/groups/' + group + '/members?' + new URLSearchParams({ query, offset: String(offset) }),
    { enabled: !!group },
  )
  return (
    <Modal title="选择校园跑邀请对象" onClose={close}>
      {g.isError ? (
        <ErrorState error={g.error} />
      ) : !g.data ? (
        <Loading />
      ) : !group ? (
        <Empty title="请先授权一个群" />
      ) : (
        <div className="stack">
          <label className="field">
            所在群
            <select
              value={group}
              onChange={(e) => {
                choose(e.target.value)
                move(0)
              }}
            >
              {groups.map((r) => (
                <option key={r.id} value={r.id}>
                  {r.name} · {r.id}
                </option>
              ))}
            </select>
          </label>
          <form
            className="toolbar"
            onSubmit={(e) => {
              e.preventDefault()
              move(0)
              set(String(new FormData(e.currentTarget).get('q')).trim())
            }}
          >
            <input name="q" type="search" aria-label="搜索成员昵称" placeholder="搜索成员昵称" />
            <button>搜索</button>
            <button
              type="button"
              disabled={a.disabled || !writable}
              onClick={async () => {
                if (
                  await a.perform(
                    () => job('ui.refresh', { kind: 'members', group }),
                    '从 QQ 刷新当前群的成员目录？',
                  )
                )
                  void q.refetch()
              }}
            >
              刷新群成员
            </button>
          </form>
          {q.isError ? (
            <ErrorState error={q.error} />
          ) : !q.data ? (
            <Loading />
          ) : (
            <>
              {q.data.items.map((r: Row) => (
                <Line key={r.id} title={r.name} detail={'QQ ' + r.id}>
                  <button onClick={() => pick(String(r.id), r.name)}>选择此成员</button>
                </Line>
              ))}
              {!q.data.items.length && <Empty title={q.data.stale ? '请刷新群成员目录' : '没有匹配成员'} />}
              {(offset > 0 || q.data.total > 50) && (
                <div className="row">
                  <button disabled={offset === 0} onClick={() => move(offset - 50)}>
                    上一页
                  </button>
                  <button disabled={offset + 50 >= q.data.total} onClick={() => move(offset + 50)}>
                    下一页
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </Modal>
  )
}

export default function Sports() {
  const q = useQueryPath<{ users: User[]; enabled: boolean; maintenance: boolean }>(sports, { staleTime: 0 })
  const a = useOperation()
  const notify = useNotify()
  const [qq, setQQ] = useState(''),
    [label, setLabel] = useState('')
  const [invite, show] = useState<Invitation>()
  const [viewer, view] = useState<number>()
  const [selecting, picker] = useState(false)
  const choose = (v: string, n: string) => {
    setQQ(v)
    setLabel(n.slice(0, 40))
    picker(false)
  }
  const d = q.data
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!d) return <Loading />
  const disabled = a.disabled || d.maintenance
  const mutate = async (action: string, body: Row, question: string) => {
    if (disabled) return
    const result = await a.perform(() => post('/api/sports/' + action, body), question)
    if (result?.url) show(result)
    else if (result) notify('校园跑授权已更新。')
    await q.refetch()
  }
  const setup = (account: string, label: string) =>
    mutate(
      'users/setup',
      { qq: account, label },
      '为 QQ ' + account + ' 生成一次性设置链接？之前的设置链接将失效。',
    )
  const owner = async () => {
    const data = await a.perform(() => get('/api/workspace/global'))
    if (data?.owner_id) choose(String(data.owner_id), '主人本人')
  }
  return (
    <div className="stack">
      <section className="panel stack">
        <div className="between">
          <div className="row">
            <h2>校园跑总开关</h2>
            <Switch
              label="校园跑总开关"
              checked={d.enabled}
              disabled={disabled}
              onChange={(enabled) =>
                mutate(
                  'feature',
                  { enabled },
                  enabled
                    ? '开启校园跑总开关？'
                    : '关闭后将停止执行并取消排队任务，已提交记录不能撤回。确定关闭？',
                )
              }
            />
          </div>
          <a href="/sports/" target="_blank" rel="noopener noreferrer">
            校园跑个人管理 <ExternalLink size={13} />
          </a>
        </div>
        {d.maintenance && <p className="warn-text">校园跑正在更新，请稍后管理账户。</p>}
        <p className={css.note}>校园登录、个人路线和定时配置均在个人管理页完成。管理页不接收校园密码。</p>
      </section>
      <section className="panel stack">
        <div className="between">
          <h2>邀请本人或好友</h2>
          <div className="row">
            <button disabled={disabled} onClick={() => picker(true)}>
              从群成员选择
            </button>
            <button disabled={disabled} onClick={owner}>
              使用主人账号
            </button>
          </div>
        </div>
        <form
          className={css.prompt}
          onSubmit={(e) => {
            e.preventDefault()
            void setup(qq.trim(), label.trim())
          }}
        >
          <label className="field">
            QQ 号
            <input
              inputMode="numeric"
              pattern="[0-9]+"
              value={qq}
              onChange={(e) => setQQ(e.target.value)}
              required
              maxLength={20}
              autoComplete="off"
            />
          </label>
          <label className="field">
            备注（可选）
            <input
              value={label}
              onChange={(e) => setLabel(e.target.value)}
              maxLength={40}
              autoComplete="off"
            />
          </label>
          <button disabled={disabled} className="primary">
            生成设置链接
          </button>
        </form>
      </section>
      <section className="panel">
        <h2>授权账户 · {d.users.length}</h2>
        {d.users.map((u) => (
          <Line
            key={u.qq}
            title={'QQ ' + u.qq + (u.label ? ' · ' + u.label : '') + (u.is_owner ? '（本人）' : '')}
            detail={
              <Badge tone={!u.active ? 'muted' : u.has_password ? 'ok' : 'warn'}>
                {!u.active ? '已撤销授权' : u.has_password ? '已设置网页密码' : '等待设置网页密码'}
              </Badge>
            }
          >
            {u.active && <button onClick={() => view(u.qq)}>路线与历史轨迹</button>}
            {!u.has_password && (
              <button disabled={disabled} onClick={() => setup(String(u.qq), u.label || '')}>
                {u.active ? '生成首次设置链接' : '重新邀请'}
              </button>
            )}
            {u.active && u.has_password && (
              <button
                disabled={disabled}
                onClick={() =>
                  mutate(
                    'users/reset',
                    { qq: u.qq },
                    '重置 QQ ' + u.qq + ' 的网页密码？旧网页会话立即失效，保留校园登录与定时设置。',
                  )
                }
              >
                重置网页密码
              </button>
            )}
            {u.active && !u.is_owner && (
              <button
                className="danger"
                disabled={disabled}
                onClick={() =>
                  mutate(
                    'users/revoke',
                    { qq: u.qq },
                    '撤销 QQ ' +
                      u.qq +
                      ' 的校园跑授权？定时将关闭，未提交任务会取消，校园凭据将清理。已提交记录无法撤回。',
                  )
                }
              >
                撤销校园跑授权
              </button>
            )}
          </Line>
        ))}
        {!d.users.length && <Empty title="暂无校园跑账户" />}
      </section>
      {viewer && d.users.some((u) => u.active && u.qq === viewer) && (
        <RouteMap qq={viewer} close={() => view(undefined)} />
      )}
      {invite && <Invite entry={invite} close={() => show(undefined)} />}
      {selecting && <Members close={() => picker(false)} pick={choose} />}
    </div>
  )
}
