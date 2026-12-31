import { useEffect, useRef } from 'react'
import { Link, useLocation } from 'react-router-dom'
import { RefreshCw } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import { clearSession, post, useQueryPath, useWritable } from '../api'
import { Badge, Empty, ErrorState, LegacyLink, Loading, PageHeader, Tabs, useNotify } from '../ui'
import {
  connections,
  devices,
  hub,
  Line,
  type Row,
  sports,
  stamp,
  status,
  useOnLeave,
  useOperation,
} from './shared'
import QQ from './qq'
import Sites from './sites'
import Sports from './sports'
import css from './accounts.module.css'

const tabs = [
  ['connections', '账号连接', '#global/connections'],
  ['qq', 'QQ 状态与扫码', '#global/status'],
  ['sites', '华科 HUB', '#global/agent/sites'],
  ['devices', '登录设备', '#global/devices'],
  ['sports', '校园跑', '#global/accounts'],
].map(([key, label, legacy]) => ({
  key,
  label,
  legacy,
  to: key === 'connections' ? '/accounts' : '/accounts/' + key,
}))

const providers: Record<string, string> = { gmail: 'Gmail', chatgpt: 'ChatGPT', pixiv: 'Pixiv' }
const help: Record<string, string> = {
  gmail: '在本机浏览器完成 Google 只读授权。此连接用于邮件查询、巡查和转发，转发开关保持不变。',
  chatgpt: '在本机浏览器登录并授权给机器人的连接服务，用于聊天和研究。',
  pixiv:
    '在专用窗口登录后，选择仅含 Pixiv 的 Netscape 格式文件。只传递必要的登录数据，验证成功后更新下载服务。',
}
const labels: Record<string, string> = {
  waiting: '等待本机助手',
  opening: '正在建立连接',
  browser: '等待本人授权',
  checking: '正在核验',
  expired: '登录已超时',
  success: '最近验证成功',
  failed: '验证失败，请检查授权与网络',
  cancelled: '已取消',
  uncertain: '结果不明，请先核对连接',
  disconnected: '已断开',
  local_only: '已移除本地授权，请在原站核对服务商授权',
}
type Service = {
  provider: string
  revision: string
  last: number
  status: string
  configured: boolean
  own: boolean
  expires: number
  stamp: number
}
function Connections() {
  const a = useOperation()
  const notify = useNotify()
  const q = useQueryPath<{ services: Service[] }>(connections, { staleTime: 0 })
  const qq = useQueryPath(status),
    sites = useQueryPath(hub)
  const links = useRef(new Map<string, string>())
  const canWrite = useWritable('accounts')
  useEffect(() => {
    if (!canWrite) links.current.clear()
  }, [canWrite])
  useOnLeave(() => links.current.clear())
  useEffect(() => {
    const records = q.data?.services
    if (q.isError || !records) {
      links.current.clear()
      return
    }
    for (const s of records)
      if (!s.own || s.status !== 'waiting' || !s.expires) links.current.delete(s.provider)
    if (!records.some((s) => s.expires)) return
    const timer = window.setTimeout(() => void q.refetch(), 2500)
    return () => clearTimeout(timer)
  }, [q.data, q.isError, q.dataUpdatedAt, q.refetch])
  const invoke = (service: Service, initial = false) => {
    if (!initial && (!service.own || service.status !== 'waiting' || service.expires <= Date.now() / 1000)) {
      links.current.delete(service.provider)
      void q.refetch()
      return
    }
    const link = links.current.get(service.provider)
    if (!a.disabled && link) {
      try {
        window.location.assign(link)
      } catch {
        notify('未能打开本机登录助手，请检查浏览器的外部应用权限。', 'error')
      }
    }
  }
  const change = async (s: Service, action: 'login' | 'cancel' | 'check' | 'disconnect') => {
    const provider = s.provider
    if (!Object.hasOwn(providers, provider)) return
    const args =
      action === 'cancel'
        ? { stamp: s.stamp }
        : action === 'login'
          ? {}
          : { revision: s.revision, confirmed: true }
    const response = await a.perform(
      () => post(connections, { provider, action, ...args }, { timeout: 65000 }),
      action === 'disconnect'
        ? '断开 ' + providers[provider] + ' 授权？依赖该账号的功能将无法继续。'
        : undefined,
    )
    if (response?.link) {
      if (
        action !== 'login' ||
        typeof response.link !== 'string' ||
        !new RegExp('^kurisu-auth://connect/' + provider + '/[a-f0-9]{48}$').test(response.link)
      ) {
        notify('未能核对本机助手链接。', 'error')
      } else {
        links.current.set(provider, response.link)
        invoke(s, true)
      }
    }
    if (response?.ok && action === 'cancel') links.current.delete(provider)
    await q.refetch()
  }
  const count = new Set(
    sites.data?.accounts.filter((s: Row) => s.status === 'active').flatMap((s: Row) => s.targets),
  ).size
  return (
    <div className="stack">
      <section className="panel">
        <h2>扫码连接</h2>
        <Line title="QQ" detail={qq.data?.bot_qq ? '机器人账号 ' + qq.data.bot_qq : '机器人消息连接'}>
          <Badge tone={qq.data?.ready ? 'ok' : 'warn'}>{qq.data?.ready ? '在线' : '待检查'}</Badge>
          <Link to="/accounts/qq">状态与扫码</Link>
        </Line>
        <Line title="华科 HUB" detail="企业微信扫码，分别授权教务通知、课表、考试、成绩和学分。">
          <Badge tone={sites.data?.available ? 'ok' : 'warn'}>
            {sites.isError
              ? '状态待核对'
              : sites.data?.available
                ? '已授权 ' + count + ' / 5'
                : '读取服务离线'}
          </Badge>
          <Link to="/accounts/sites">登录与检查</Link>
        </Line>
      </section>
      <section className="panel">
        <h2>本机登录助手</h2>
        {q.isError ? (
          <ErrorState error={q.error} retry={() => void q.refetch()} />
        ) : !q.data ? (
          <Loading />
        ) : (
          q.data.services.map((s) => {
            const name = providers[s.provider]
            return (
              <Line
                key={s.provider}
                title={
                  <>
                    {name}　
                    <Badge tone={s.configured ? 'ok' : 'muted'}>
                      {s.configured ? '已保存授权' : '未连接'}
                    </Badge>
                  </>
                }
                detail={
                  <>
                    <p>{help[s.provider]}</p>
                    <p>
                      {s.last ? '上次验证 ' + stamp(s.last) : '暂无成功验证记录'}
                      {labels[s.status] && (
                        <span className={['failed', 'uncertain'].includes(s.status) ? 'warn-text' : ''}>
                          {' '}
                          · {labels[s.status]}
                        </span>
                      )}
                      {s.expires ? ' · 有效至 ' + stamp(s.expires) : ''}
                    </p>
                  </>
                }
              >
                {s.expires ? (
                  <>
                    {s.own && s.status === 'waiting' && links.current.has(s.provider) && (
                      <button disabled={a.disabled} onClick={() => invoke(s)}>
                        再次唤起助手
                      </button>
                    )}
                    {s.own && s.status !== 'checking' && (
                      <button disabled={a.disabled} onClick={() => change(s, 'cancel')}>
                        取消
                      </button>
                    )}
                  </>
                ) : (
                  <>
                    <button disabled={a.disabled} onClick={() => change(s, 'login')}>
                      在本机登录
                    </button>
                    {s.configured && (
                      <>
                        <button disabled={a.disabled} onClick={() => change(s, 'check')}>
                          检查连接
                        </button>
                        <button
                          disabled={a.disabled}
                          className="danger"
                          onClick={() => change(s, 'disconnect')}
                        >
                          断开授权
                        </button>
                      </>
                    )}
                  </>
                )}
              </Line>
            )
          })
        )}
        <div className="notice">
          首次使用需在 Windows 与 WSL 安装本机登录助手。点击「在本机登录」后，允许浏览器打开 Kurisu
          并核对服务与目标服务器。若没有弹窗，请检查外部应用权限或运行 <code>KurisuLogin.exe --doctor</code>
          。请求最长有效 10 分钟，关掉登录窗口后可在这里取消。
        </div>
      </section>
    </div>
  )
}

function Devices() {
  const q = useQueryPath(devices, { staleTime: 0 })
  const a = useOperation()
  const revoke = async (device: string, label: string) => {
    const data = await a.perform(
      () => post(devices + '/revoke', { device, confirmed: true }),
      '确定' + label + '？需要重新输入管理密码才能再次登录。',
    )
    if (data?.signed_out) clearSession()
    else if (data) await q.refetch()
  }
  if (q.isError) return <ErrorState error={q.error} retry={() => void q.refetch()} />
  if (!q.data) return <Loading />
  return (
    <section className="panel stack">
      <div className="between">
        <h2>记住登录的设备 · {q.data.devices.length}</h2>
        <button
          className="danger"
          disabled={a.disabled}
          onClick={() => revoke('all', '退出全部设备并使所有临时会话失效')}
        >
          退出全部设备
        </button>
      </div>
      <p className={css.note}>
        {q.data.remembered
          ? '当前设备已记住登录，到期后需要重新输入密码。'
          : '当前使用 12 小时临时会话，登录时可勾选记住登录 30 天。'}
        这里只列出记住登录的设备。
      </p>
      {q.data.devices.map((d: Row) => (
        <Line
          key={d.id}
          title={d.agent + (d.current ? ' · 本机' : '')}
          detail={
            '首次登录 ' +
            stamp(d.created) +
            ' · 最近使用 ' +
            stamp(d.last_seen) +
            ' · 到期 ' +
            stamp(d.expires)
          }
        >
          <button className="danger" disabled={a.disabled} onClick={() => revoke(d.id, '退出 ' + d.agent)}>
            {d.current ? '退出本机' : '撤销设备'}
          </button>
        </Line>
      ))}
      {!q.data.devices.length && <Empty title="暂无记住登录的设备" />}
    </section>
  )
}

export default function Accounts() {
  const client = useQueryClient()
  const part = useLocation().pathname.split('/')[2]
  const tab = tabs.find((t) => t.key === part) || tabs[0]
  const refresh = () =>
    client.invalidateQueries({
      predicate: (q) => [status, connections, hub, devices, sports].includes(String(q.queryKey[0])),
    })
  return (
    <div className={css.account}>
      <PageHeader
        title="账号"
        subtitle="连接与授权 · 北京时间"
        actions={
          <>
            <LegacyLink hash={tab.legacy}>旧版对照</LegacyLink>
            <button onClick={() => refresh()}>
              <RefreshCw size={15} />
              刷新状态
            </button>
          </>
        }
      />
      <Tabs items={tabs} active={tab.key} label="账号栏目" />
      {part === 'qq' ? (
        <QQ />
      ) : part === 'sites' ? (
        <Sites />
      ) : part === 'devices' ? (
        <Devices />
      ) : part === 'sports' ? (
        <Sports />
      ) : (
        <Connections />
      )}
    </div>
  )
}
