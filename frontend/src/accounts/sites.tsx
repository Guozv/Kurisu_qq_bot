import { useCallback, useEffect, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { post, useQueryPath, useWritable } from '../api'
import { Badge, Empty, ErrorState, Loading, Modal } from '../ui'
import { hub, Line, message, type Row, stamp, useOnLeave, useOperation } from './shared'
import css from './accounts.module.css'

const targets: Record<string, string> = {
  notice: '教务通知',
  timetable: '个人课表',
  exam: '考试安排',
  grade: '成绩',
  credit: '学分',
}
const grantStatus: Record<string, string> = {
  active: '已授权',
  expired: '需要重新扫码',
  revoked: '已停止读取，待删除会话',
}
const retention =
  '只在本地留档已核验范围内的个人课表、考试安排和学分，课表只能查看已保存的日期。成绩与通知不留档。'
const archiveNote = (r: Row) =>
  r.archived === true ? '已更新本地留档。' : r.archived === false ? '本次未更新留档，已有留档不受影响。' : ''
type Grant = {
  account: string
  targets: string[]
  status: string
  last_read: number
  archive?: { at: number; day: string; count: number }[]
}
const title = (grant: Grant) => targets[grant.targets[0]] + ' · ' + grant.account.slice(-5)
const send = (body: Row, signal?: AbortSignal) => post<Row>(hub, body, { signal, timeout: 50000 })
type Detail = { grant: Grant; archive: boolean; result: Row }

function Content({ entry, close }: { entry: Detail; close: () => void }) {
  const { grant, archive } = entry
  const [result, set] = useState<Row | undefined>(entry.result)
  const [day, pick] = useState(entry.result.day)
  const [error, fail] = useState('')
  const request = useRef<AbortController | null>(null)
  useEffect(() => {
    const timer = window.setTimeout(close, 60000)
    return () => {
      clearTimeout(timer)
      request.current?.abort()
    }
  }, [close])
  useOnLeave(close)
  const load = async (next: string) => {
    pick(next)
    set(undefined)
    fail('')
    request.current?.abort()
    const controller = new AbortController()
    request.current = controller
    try {
      const r = await send({ action: 'archive', account: grant.account, day: next }, controller.signal)
      if (!controller.signal.aborted) set(r)
    } catch (e) {
      if (!controller.signal.aborted) fail(message(e))
    }
  }
  return (
    <Modal title={title(grant) + (archive ? ' · 本地留档' : ' · 只读检查')} onClose={close}>
      <div className="stack">
        <div className="notice">
          {archive &&
            (grant.status === 'expired'
              ? 'HUB 登录已过期，留档可能已过时，请重新扫码核对。'
              : '留档反映读取时的内容。')}
          详情将在 60 秒后关闭，关闭后清除当前显示。
        </div>
        {archive && grant.targets[0] === 'timetable' && (
          <label className="field">
            课表日期
            <select value={day} onChange={(e) => load(e.target.value)}>
              {grant.archive?.map((r) => (
                <option key={r.day}>{r.day}</option>
              ))}
            </select>
          </label>
        )}
        {error ? (
          <p role="alert" className="danger-text">
            {error}
          </p>
        ) : !result ? (
          <Loading />
        ) : (
          <div role="status">
            <p className={css.note}>
              {archive
                ? '留档时间 ' + stamp(result.at)
                : '本次读取 ' + result.count + ' 条。' + archiveNote(result)}
            </p>
            {result.rows?.map((line: string, i: number) => (
              <div className={css.readout} key={i}>
                {line}
              </div>
            ))}
          </div>
        )}
      </div>
    </Modal>
  )
}

type Scope = { prior: string | null; columns: string[] }
type Mode = 'new' | 'request' | 'waiting' | 'verified' | 'error' | 'partial' | 'done' | 'timeout'
function Login({ scope, close }: { scope: Scope; close: () => void }) {
  const allowed = useWritable('accounts')
  const flow = useRef(''),
    generation = useRef(0),
    busy = useRef(false)
  const timer = useRef<number | undefined>(undefined),
    deadline = useRef<number | undefined>(undefined)
  const ready = useRef(new Set<string>())
  const [mode, setMode] = useState<Mode>('new')
  const [info, setInfo] = useState('请确认授权范围。')
  const [src, image] = useState('')
  const [lines, setLines] = useState<Record<string, string>>({})
  const columns = scope.columns
  function release(key: string) {
    if (key) void send({ action: 'close', flow: key }).catch(() => {})
  }
  function stop() {
    generation.current++
    clearTimeout(timer.current)
    clearTimeout(deadline.current)
    release(flow.current)
    flow.current = ''
  }
  useEffect(() => () => stop(), [])
  useOnLeave(() => {
    stop()
    close()
  })

  const mark = (column: string, text: string) => setLines((current) => ({ ...current, [column]: text }))
  async function verify(only?: string) {
    if (busy.current || !allowed || !flow.current) return
    busy.current = true
    const seq = generation.current
    setMode('verified')
    try {
      for (const target of columns) {
        if (ready.current.has(target) || (only && target !== only)) continue
        if (generation.current !== seq) return
        mark(target, '验证中')
        setInfo('扫码成功，正在检查' + targets[target] + '…')
        try {
          const r = await send({ action: 'verify', flow: flow.current, target, prior: scope.prior })
          if (generation.current !== seq) return
          ready.current.add(target)
          mark(
            target,
            [
              (r.renewed ? '已续期' : '已授权') + ' · ' + r.count + ' 条',
              r.resumed ? '已恢复 ' + r.resumed + ' 条巡查' : '',
              archiveNote(r),
              r.needs_review ? '账号或范围与旧授权不匹配，原巡查需人工核对。' : '',
            ]
              .filter(Boolean)
              .join(' '),
          )
        } catch (e) {
          if (generation.current !== seq) return
          mark(target, message(e))
        }
      }
      const count = ready.current.size
      setInfo(
        '已验证 ' +
          count +
          ' / ' +
          columns.length +
          ' 个栏目。' +
          (count ? '已通过的栏目可直接使用。' : '本次尚未保存可用栏目。'),
      )
      if (count === columns.length) {
        setMode('done')
        stop()
      } else setMode('partial')
    } finally {
      busy.current = false
    }
  }
  function failed(text: string) {
    clearTimeout(timer.current)
    image('')
    setMode('error')
    setInfo(text)
  }
  function paint(r: Row, seq: number) {
    image('')
    if (r.phase === 'verified') {
      void verify()
      return
    }
    if (r.phase === 'challenge') return failed('学校要求额外验证。请在学校官方页面处理后重试。')
    if (r.phase === 'expired') return failed('二维码已过期，请刷新后重新扫码。')
    if (r.phase === 'confirm') setInfo('等待手机确认或学校跳转。')
    else if (r.phase === 'waiting' && r.qr) {
      image('data:image/png;base64,' + r.qr)
      setInfo('请用企业微信扫码并在手机上确认登录 HUB。')
    } else return failed('扫码状态无效，请重新开始。')
    setMode('waiting')
    timer.current = window.setTimeout(async () => {
      if (generation.current !== seq) return
      try {
        const next = await send({ action: 'poll', flow: flow.current })
        if (generation.current === seq) paint(next, seq)
      } catch (e) {
        if (generation.current === seq) failed(message(e))
      }
    }, 2000)
  }
  async function open() {
    if (!allowed || busy.current) return
    const seq = ++generation.current
    clearTimeout(timer.current)
    clearTimeout(deadline.current)
    busy.current = true
    image('')
    setInfo('正在连接学校统一身份认证…')
    setMode('request')
    deadline.current = window.setTimeout(() => {
      stop()
      image('')
      setInfo('登录已超时，请关闭后重新扫码。')
      setMode('timeout')
    }, 600000)
    try {
      const r = await send({
        ...(flow.current ? { action: 'refresh', flow: flow.current } : { action: 'start' }),
        approved: true,
        targets: columns,
      })
      if (generation.current !== seq) {
        release(r.flow)
        return
      }
      flow.current = r.flow
      busy.current = false
      paint(r, seq)
    } catch (e) {
      busy.current = false
      if (generation.current === seq) failed(message(e))
    }
  }
  const finish = () => {
    stop()
    image('')
    close()
  }
  return (
    <Modal
      title="HUB · 企业微信扫码"
      onClose={finish}
      footer={
        <>
          {mode === 'new' && (
            <button className="primary" disabled={!allowed} onClick={open}>
              确认授权并获取二维码
            </button>
          )}
          {['error', 'waiting'].includes(mode) && (
            <button disabled={!allowed} onClick={open}>
              {flow.current ? '刷新二维码' : '重试'}
            </button>
          )}
          {mode === 'partial' && (
            <button disabled={!allowed} onClick={() => verify()}>
              重试未通过的栏目
            </button>
          )}
          <button onClick={finish}>{ready.current.size ? '完成' : '取消'}</button>
        </>
      }
    >
      <div className="stack">
        <p>
          {columns.length === 1
            ? '仅验证考试安排，学校统一认证后进入移动考试系统，不会替换其他栏目。'
            : '扫码后逐项检查五个栏目，只保存验证通过的只读授权。'}
        </p>
        <div className={css.note}>
          <p>{columns.length === 1 ? '本次只在本地留档已核验的考试安排。' : retention}</p>
          <p>
            仅使用学校统一认证（pass.hust.edu.cn），无需在管理页输入密码或验证码。主人私聊按需查询时，必要的脱敏内容（含成绩和学分明细）仅交给
            GPT。登录窗口最长开放 10 分钟。
          </p>
        </div>
        <div className="notice" role="status">
          {info}
        </div>
        {src && <img className={css.qr} alt="华中科技大学统一身份认证二维码" src={src} />}
        <div>
          {columns.map((k) => (
            <Line key={k} title={targets[k]} detail={lines[k] || '尚未验证'}>
              {ready.current.has(k) ? (
                <Badge tone="ok">已通过</Badge>
              ) : (
                mode === 'partial' && (
                  <button disabled={!allowed} onClick={() => verify(k)}>
                    仅重试{targets[k]}
                  </button>
                )
              )}
            </Line>
          ))}
        </div>
      </div>
    </Modal>
  )
}

export default function Sites() {
  const q = useQueryPath<{ accounts: Grant[]; available: boolean }>(hub, { staleTime: 0 })
  const a = useOperation()
  const [scope, start] = useState<Scope>()
  const [entry, show] = useState<Detail>()
  const [loading, setLoading] = useState(false)
  const [error, fail] = useState('')
  const pending = useRef<AbortController | null>(null)
  const canWrite = useWritable('accounts')
  useEffect(() => {
    if (!canWrite) start(undefined)
  }, [canWrite])
  const close = useCallback(() => {
    pending.current?.abort()
    show(undefined)
    setLoading(false)
  }, [])
  useOnLeave(close)
  useEffect(() => () => pending.current?.abort(), [])
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!q.data) return <Loading />
  const { accounts, available } = q.data
  const blocked = a.disabled || !available || loading
  const active = accounts.filter((r) => r.status === 'active')
  const read = async (grant: Grant, archive: boolean) => {
    if (loading || (!archive && blocked)) return
    const controller = new AbortController()
    pending.current = controller
    setLoading(true)
    fail('')
    try {
      const result = await send(
        {
          action: archive ? 'archive' : 'check',
          account: grant.account,
          ...(archive ? { day: grant.archive![0].day } : {}),
        },
        controller.signal,
      )
      if (!controller.signal.aborted) show({ grant, archive, result })
    } catch (e) {
      if (!controller.signal.aborted) fail(message(e))
    } finally {
      if (!controller.signal.aborted) {
        setLoading(false)
        if (!archive) void q.refetch()
      }
    }
  }
  return (
    <div className="stack">
      <section className="panel stack">
        <div className="between">
          <h2>华中科技大学 · HUB</h2>
          <div className="row">
            {active.length > 0 && !active.some((r) => r.targets.includes('exam')) && (
              <button disabled={blocked} onClick={() => start({ prior: null, columns: ['exam'] })}>
                仅补授权考试安排
              </button>
            )}
            <button
              className="primary"
              disabled={blocked}
              onClick={() => start({ prior: null, columns: Object.keys(targets) })}
            >
              扫码登录
            </button>
          </div>
        </div>
        {!available && <p className="warn-text">教务读取服务尚未连接，请稍后刷新。</p>}
        <div className={css.note}>
          <p>
            使用企业微信扫码，分别授权五个只读栏目。主人私聊按需查询时，GPT
            可读取已授权栏目的必要脱敏内容，包括成绩与学分明细。不会向模型提供登录凭据。
          </p>
          <p>{retention}登录过期后仍可查看留档，撤销授权时删除对应留档。</p>
        </div>
      </section>
      <section className="panel">
        <div className="between">
          <h2>已授权栏目 · {active.length}</h2>
          <Link to="/agent/patrol">查看关联巡查</Link>
        </div>
        <p className={css.note}>同一账号、栏目与范围验证通过后，恢复因登录过期暂停的周期巡查。</p>
        {loading && <p role="status">正在读取…</p>}
        {error && (
          <p role="alert" className="danger-text">
            {error}
          </p>
        )}
        {accounts.map((r) => {
          const saved = r.archive?.[0]
          return (
            <Line
              key={r.account}
              title={title(r)}
              detail={
                <>
                  <p>
                    {grantStatus[r.status]} · 最近读取 {stamp(r.last_read)}
                  </p>
                  {r.archive && (
                    <p>
                      {saved
                        ? '最新留档 ' +
                          stamp(saved.at) +
                          ' · ' +
                          saved.count +
                          ' 条' +
                          (saved.day ? ' · 课表日期 ' + saved.day : '')
                        : '暂无本地留档'}
                    </p>
                  )}
                </>
              }
            >
              {saved && (
                <button disabled={loading || a.busy} onClick={() => read(r, true)}>
                  查看留档
                </button>
              )}
              {r.status === 'active' && (
                <button disabled={blocked} onClick={() => read(r, false)}>
                  只读检查
                </button>
              )}
              {r.status !== 'revoked' && (
                <button
                  disabled={blocked}
                  onClick={() => start({ prior: r.account, columns: Object.keys(targets) })}
                >
                  重新扫码
                </button>
              )}
              <button
                className="danger"
                disabled={a.disabled || loading}
                onClick={async () => {
                  await a.perform(
                    () => send({ action: 'revoke', account: r.account }),
                    '停止「' + title(r) + '」的读取并删除对应会话与本地留档？关联任务将无法继续读取。',
                  )
                  await q.refetch()
                }}
              >
                撤销并删除
              </button>
            </Line>
          )
        })}
        {!accounts.length && <Empty title="暂无授权" detail="扫码授权后，可在巡查中心创建规则。" />}
      </section>
      {entry && <Content entry={entry} close={close} />}
      {scope && canWrite && (
        <Login
          scope={scope}
          close={() => {
            start(undefined)
            void q.refetch()
          }}
        />
      )}
    </div>
  )
}
