import { useEffect, useRef, useState } from 'react'
import { ApiError, request, useQueryPath, useWritable } from '../api'
import { Badge, Empty, ErrorState, Loading, useNotify } from '../ui'
import { Line, png, type Row, stamp, status, useOnLeave, useOperation } from './shared'
import css from './accounts.module.css'

const states: Record<string, string> = {
  online: '在线',
  reauth_required: '需要扫码',
  session_invalidated: '需要扫码',
  reconnecting: '重连中',
  transport_down: '消息连接中断',
  transport_stale: '消息连接异常',
  onebot_unreachable: '消息连接中断',
  core_unhealthy: 'QQ 服务异常',
  wrong_account: '登录账号不匹配',
  suspect: '正在确认状态',
  recovering: '恢复中',
  maintenance: '维护中',
  unknown: '状态待确认',
}
const reasons: Record<string, string> = {
  session_invalidated: 'QQ 登录已失效，请扫码恢复',
  quick_login_rejected: '快捷登录未成功，请扫码恢复',
  kicked_offline: 'QQ 服务端通知账号离线',
  onebot_connection_failed: '机器人消息连接暂不可用',
  onebot_unreachable: '机器人消息连接暂不可用',
  transport_stale: '消息心跳已超时',
  heartbeat_stale: '机器人心跳已超时',
  qq_network_timeout: 'QQ 实际网络请求无响应，收发可能异常',
  qq_network_unverified: '暂时无法验证 QQ 实际收发连接',
  qq_network_check_pending: '正在验证 QQ 实际收发连接',
  webui_unreachable: '正在确认 QQ 服务状态',
  webui_unauthorized: '管理服务连接需要检查',
  wrong_account: '请使用页面显示的机器人账号登录',
  account_mismatch: '请使用页面显示的机器人账号登录',
  online: 'QQ 与机器人消息连接正常',
  ready: 'QQ 与机器人消息连接正常',
  not_configured: '服务配置待完成',
}

function heartbeat(value?: number) {
  if (value == null || !Number.isFinite(value)) return '等待心跳'
  return value < 60
    ? Math.max(0, Math.floor(value)) + ' 秒前'
    : value < 3600
      ? Math.floor(value / 60) + ' 分钟前'
      : Math.floor(value / 3600) + ' 小时前'
}
function Login({ info, refresh }: { info: Row; refresh: () => void }) {
  const a = useOperation()
  const notify = useNotify()
  const [qr, show] = useState<{ src: string; at: number; expires: number }>()
  const [expired, setExpired] = useState(false)
  const nero = info.protocol_backend === 'neronet'
  const recovering = info.manual_recovery?.status === 'running'
  const online = !!info.ready || info.status === 'online'
  const canRead = !online && !recovering && (nero ? info.qr_available === true : info.qr_available !== false)
  const reading = useRef<AbortController | null>(null)
  useOnLeave(() => {
    reading.current?.abort()
    show(undefined)
  })
  useEffect(() => () => reading.current?.abort(), [])
  useEffect(() => {
    if (!canRead || !qr) return
    const timer = window.setTimeout(
      () => {
        show(undefined)
        setExpired(true)
        refresh()
      },
      Math.max(0, qr.expires * 1000 - Date.now()),
    )
    return () => clearTimeout(timer)
  }, [qr, canRead, refresh])
  const load = async () => {
    if (!canRead || a.disabled) return
    const manualRefresh = !!qr || expired
    show(undefined)
    setExpired(false)
    const controller = new AbortController()
    reading.current = controller
    const signal = controller.signal
    const result = await a.perform(async () => {
      const generate = () => request('/api/login-qr', { method: 'POST', timeout: 30000, signal })
      let at: number, expires: number, image: Response
      if (nero) {
        if (manualRefresh) image = await generate()
        else {
          try {
            image = await request('/api/login-qr.png', { signal })
          } catch (e) {
            if (signal.aborted || !(e instanceof ApiError) || e.status !== 404 || document.hidden) throw e
            image = await generate()
          }
        }
        at = Date.now() / 1000
        expires = at + 25
      } else {
        const meta = await (await generate()).json()
        at = meta.generated_at
        expires = meta.expires_at
        image = await request('/api/login-qr.png', { signal })
      }
      const src = await png(image)
      if (!Number.isFinite(expires) || expires * 1000 <= Date.now()) throw Error('二维码已过期，请重新获取。')
      return { src, at, expires }
    })
    if (result && !document.hidden && !signal.aborted) show(result)
    if (!signal.aborted) refresh()
  }
  const recover = async () => {
    if (nero || recovering || info.recovery_available !== true) return
    const ok = await a.perform(async () => {
      show(undefined)
      return request('/api/recover-qq', { method: 'POST' })
    }, '恢复会重启本项目的 QQ 连接，保留登录缓存，可能需要重新扫码。确认继续？')
    if (ok) notify('已提交恢复请求，请等待状态更新。')
    refresh()
  }
  const note = info.ready
    ? '聊天与后台通知可继续收发。'
    : online
      ? 'QQ 已登录，正在等待消息连接恢复。'
      : nero && !canRead
        ? '尚未确认 QQ 正在等待扫码，请检查 NeroNet 与 OneBot 连接。如需人工处理，可通过 SSH 隧道检查。'
        : info.reason === 'qq_network_timeout'
          ? '登录标记仍在，但网络请求无响应。请先恢复连接端。'
          : info.login_phase === 'generating_qrcode'
            ? '正在生成二维码，重复点击不会加快生成。'
            : canRead
              ? '请用机器人 QQ ' + (info.bot_qq || '') + ' 扫码，并在手机确认登录。'
              : '当前不能获取二维码，请等待连接状态更新。'
  return (
    <section className="panel stack">
      <h2>{nero ? 'NeroNet 连接' : 'QQ 登录与重连'}</h2>
      <p>{note}</p>
      {canRead && qr && (
        <>
          <img className={css.qr} src={qr.src} alt="机器人 QQ 登录二维码" />
          <p className={css.note}>
            {nero ? '当前登录二维码' : '生成于 ' + stamp(qr.at)} · 请及时扫码，登录成功后页面自动更新。
          </p>
        </>
      )}
      {canRead && expired && (
        <p role="status" className="warn-text">
          二维码已过期，请重新获取。
        </p>
      )}
      <div className="row">
        {(!nero || canRead) && (
          <button className="primary" disabled={!canRead || a.disabled} onClick={load}>
            {online ? 'QQ 已登录' : a.busy ? '正在处理…' : '获取 / 刷新登录二维码'}
          </button>
        )}
        {!nero && (
          <button disabled={a.disabled || recovering || info.recovery_available !== true} onClick={recover}>
            {recovering ? '正在恢复连接…' : '恢复 QQ 连接端'}
          </button>
        )}
      </div>
      {!nero && (
        <p className={css.note}>
          仅在连接异常时恢复。会重启 QQ 连接，保留登录缓存，可能需要重新扫码。每分钟最多操作一次。
        </p>
      )}
      {!nero && info.manual_recovery?.status && (
        <p role="status">
          {recovering
            ? '正在重启连接端，请勿重复操作。'
            : info.manual_recovery.status === 'completed'
              ? '上次恢复完成于 ' + stamp(info.manual_recovery.finished_at) + '，请核对当前连接状态。'
              : '上次恢复未确认成功，请核对当前状态。系统不会自动重试。'}
        </p>
      )}
    </section>
  )
}

export default function QQ() {
  const canWrite = useWritable('accounts')
  const q = useQueryPath(status, { staleTime: 0, refetchInterval: 5000 })
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!q.data) return <Loading />
  const info = q.data,
    supervisor = info.supervisor || {},
    state = info.ready ? 'online' : info.status || supervisor.status
  const incidents: Row[] = info.incidents?.slice(0, 8) || []
  return (
    <div className="stack">
      <div className={css.grid}>
        <section className="panel">
          <div className="between">
            <h2>机器人 QQ · {info.bot_qq || '—'}</h2>
            <Badge tone={info.ready ? 'ok' : 'warn'}>{states[state] || '状态待确认'}</Badge>
          </div>
          <Line title="消息连接" detail={info.ready ? '可收发消息' : '等待连接恢复'}>
            心跳 · {heartbeat(info.heartbeat_age_seconds)}
          </Line>
          <Line
            title={'监管服务 · ' + (states[supervisor.status] || '状态待确认')}
            detail={
              reasons[supervisor.reason || info.reason] || (info.ready ? reasons.ready : '正在检查连接')
            }
          />
          <Line title="最近恢复" detail={stamp(supervisor.last_recovered_at)} />
          <div className="small muted">更新于 {stamp(info.updated_at || q.dataUpdatedAt / 1000)}</div>
        </section>
        <Login
          key={[
            canWrite,
            info.bot_qq,
            info.protocol_backend,
            state,
            info.qr_available,
            info.manual_recovery?.status,
          ].join('/')}
          info={info}
          refresh={q.refetch}
        />
      </div>
      <section className="panel">
        <h2>功能状态</h2>
        {Object.entries({ vision: '图片理解', websearch: '联网搜索', speech: '语音服务' }).map(
          ([key, name]) => (
            <Line key={key} title={name}>
              <Badge tone={info.features?.[key] ? 'ok' : 'muted'}>
                {info.features?.[key] ? '已启用' : key === 'speech' ? '稍后启用' : '已关闭'}
              </Badge>
            </Line>
          ),
        )}
      </section>
      <section className="panel">
        <h2>近期连接事件</h2>
        {incidents.map((r, i) => {
          const recovered = r.status === 'recovered' || !!r.closed_at
          return (
            <Line
              key={i}
              title={recovered ? '连接已恢复' : states[r.status] || '连接异常'}
              detail={reasons[r.reason] || '监管服务已记录本次状态变化'}
            >
              <span className="small muted">
                {stamp(r.started_at)}
                {recovered ? ' → ' + stamp(r.closed_at) : ''}
              </span>
            </Line>
          )
        })}
        {!incidents.length && <Empty title="暂无连接异常记录" />}
      </section>
    </div>
  )
}
