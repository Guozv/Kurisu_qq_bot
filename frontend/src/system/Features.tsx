import { useState } from 'react'
import { Link } from 'react-router-dom'
import {
  ArrowUpRight,
  Bot,
  Boxes,
  FileDown,
  Image,
  MessagesSquare,
  RadioTower,
  Search,
  Shield,
} from 'lucide-react'
import { Badge, Empty, Modal, Switch } from '../ui'
import {
  type Data,
  type Group,
  defaults,
  useAction,
  Load,
  workspace,
  Line,
  GroupSelect,
  useSearch,
} from './common'
import css from './system.module.css'

const families = [
  {
    id: 'chat',
    title: '聊天与理解',
    icon: MessagesSquare,
    ids: 'chat gpt autoreply refine websearch linkreader url_auto_summary imagesearch multimodal',
  },
  {
    id: 'memory',
    title: '画像与表情',
    icon: Image,
    ids: 'group_profiles group_profile_learning sticker blacklist',
  },
  { id: 'push', title: '订阅与公告', icon: RadioTower, ids: 'aidaily tibo steam cs hltv' },
  { id: 'agent', title: '私人助手', icon: Bot, ids: 'gmail ddl' },
  { id: 'files', title: '下载与工具', icon: FileDown, ids: 'bili pixiv hustrun gptlang quiz' },
]
type Feature = { id: string; name: string; enabled: boolean }
const links: Record<string, [string, string]> = {
  chat: ['管理群聊', '/groups'],
  gpt: ['模型设置', '/system/models'],
  sticker: ['管理表情', '/stickers'],
  blacklist: ['查看限制', '/system/permissions'],
  aidaily: ['查看日报', '/system/tools/daily'],
  tibo: ['查看公告', '/system/tools/daily'],
  gmail: ['邮件中心', '/agent/inbox/mail'],
  ddl: ['私人提醒', '/agent/tasks/reminders'],
  multimodal: ['读取诊断', '/system/analytics/vision'],
}
function Switches({ data }: { data: Data }) {
  const a = useAction()
  const [q, filter] = useState('')
  const [off, disable] = useState(false)
  const all: Feature[] = data.features.filter((f: Feature) => f.id !== 'example')
  const groups = [
    ...families,
    {
      id: 'other',
      title: '其他功能',
      icon: Boxes,
      ids: all
        .filter((f) => !families.some((g) => g.ids.split(' ').includes(f.id)))
        .map((f) => f.id)
        .join(' '),
    },
  ]
  const matches = groups
    .map(({ ids, ...family }) => ({
      ...family,
      rows: all.filter(
        (f) =>
          ids.split(' ').includes(f.id) &&
          (!off || !f.enabled) &&
          (f.name + ' ' + f.id + ' ' + family.title).toLowerCase().includes(q.trim().toLowerCase()),
      ),
    }))
    .filter((group) => group.rows.length)
  return (
    <div className="stack">
      <div className="between">
        <div className="row">
          <label className={css.search}>
            <Search size={15} />
            <input
              type="search"
              placeholder="筛选功能…"
              aria-label="筛选全局功能"
              value={q}
              onChange={(e) => filter(e.target.value)}
            />
          </label>
          <button aria-pressed={off} onClick={() => disable((v) => !v)}>
            仅看已关闭
          </button>
        </div>
        <Link to="/groups">
          按群设置 <ArrowUpRight size={14} />
        </Link>
      </div>
      <p className="muted small">总开关影响全部群。关闭后保留各群的独立设置。</p>
      <div className={css.features}>
        {matches.map(({ id, title, icon: Icon, rows }) => (
          <section className="panel" key={id}>
            <h2 className="row">
              <Icon size={17} />
              {title}
              <span className="small subtle">
                {rows.filter((f) => f.enabled).length} / {rows.length}
              </span>
            </h2>
            {rows.map((f) => (
              <Line key={f.id} title={f.name}>
                {links[f.id] && (
                  <Link className="small" to={links[f.id][1]}>
                    {links[f.id][0]}
                  </Link>
                )}
                {f.id === 'hustrun' ? (
                  <Link to="/accounts/sports">管理账户与开关</Link>
                ) : (
                  <Switch
                    label={f.name}
                    checked={f.enabled}
                    disabled={a.disabled}
                    onChange={(enabled) =>
                      a.execute(
                        'feature',
                        { feature: f.id, enabled },
                        (enabled ? '开启' : '关闭') +
                          '全局「' +
                          f.name +
                          '」？' +
                          (enabled ? '原本已启用的范围会重新生效。' : '影响所有已启用的会话。'),
                      )
                    }
                  />
                )}
              </Line>
            ))}
          </section>
        ))}
      </div>
      {!matches.length && (
        <Empty
          title="没有匹配的功能"
          action={
            <button
              onClick={() => {
                disable(false)
                filter('')
              }}
            >
              清除筛选
            </button>
          }
        />
      )}
    </div>
  )
}
export function Features() {
  return <Load path={defaults}>{(data) => <Switches data={data} />}</Load>
}

function ChooseMember({ groups, close }: { groups: Group[]; close: () => void }) {
  const [gid, setGid] = useState('')
  const [offset, page] = useState(0)
  const { text, query, set } = useSearch()
  const action = useAction()
  const directory = useAction('groups')
  return (
    <Modal title="添加全局回复限制" onClose={close}>
      <div className="stack">
        <GroupSelect
          groups={groups}
          value={gid}
          onChange={(v) => {
            setGid(v)
            page(0)
            set('')
          }}
        />
        {gid && (
          <>
            <div className="toolbar">
              <input
                type="search"
                value={text}
                placeholder="搜索昵称或 QQ 号"
                aria-label="搜索成员"
                onChange={(e) => {
                  set(e.target.value)
                  page(0)
                }}
              />
              <button
                disabled={directory.disabled}
                onClick={() =>
                  directory.execute('ui.refresh', { kind: 'members', group: gid }, undefined, '已刷新目录')
                }
              >
                刷新成员
              </button>
            </div>
            <Load
              path={
                workspace +
                'groups/' +
                gid +
                '/members?' +
                new URLSearchParams({ query, offset: String(offset) })
              }
            >
              {(d) => (
                <div>
                  {d.items.map((m: Data) => (
                    <Line key={m.id} title={m.name} detail={m.id}>
                      <button
                        className="danger"
                        disabled={m.blocked_global || action.disabled}
                        onClick={async () => {
                          if (
                            await action.execute(
                              'ui.blacklist.add',
                              { group: gid, user: m.id },
                              '禁止机器人在所有群中回复「' + m.name + '」？',
                            )
                          )
                            close()
                        }}
                      >
                        {m.blocked_global ? '已限制' : '限制回复'}
                      </button>
                    </Line>
                  ))}
                  {!d.items.length && <Empty title="没有匹配成员" />}
                  {d.total > 50 && (
                    <div className="row">
                      <button disabled={!offset} onClick={() => page(offset - 50)}>
                        上一页
                      </button>
                      <button disabled={offset + 50 >= d.total} onClick={() => page(offset + 50)}>
                        下一页
                      </button>
                    </div>
                  )}
                </div>
              )}
            </Load>
          </>
        )}
      </div>
    </Modal>
  )
}
export function Permissions() {
  const [adding, setAdding] = useState(false)
  const a = useAction()
  return (
    <Load path={defaults}>
      {(d) => (
        <Load path={workspace + 'groups'}>
          {({ items: groups }) => (
            <div className="stack">
              <section className="panel">
                <h2 className="row">
                  <Shield size={17} />
                  主人权限
                </h2>
                {d.bot_management && (
                  <Line
                    title="自然语言管理"
                    detail="仅主人私聊或群内明确 @。群内只能调整当前群，关闭后仍可使用原命令。"
                  >
                    <Switch
                      label="自然语言管理"
                      checked={d.bot_management.enabled}
                      disabled={a.disabled}
                      onChange={(enabled) =>
                        a.send(
                          workspace + 'bot-management',
                          { enabled, revision: d.bot_management.revision },
                          enabled ? '允许主人通过 QQ 自然语言管理机器人？' : undefined,
                        )
                      }
                    />
                  </Line>
                )}
                <Line title="个人助手工具" detail="查看授权范围及任务执行权限">
                  <Link to="/agent/tasks/tools">管理工具</Link>
                </Line>
                <Line title="管理页登录" detail="查看记住登录的设备，撤销不再使用的设备">
                  <Link to="/accounts/devices">管理设备</Link>
                </Line>
              </section>
              <section className="panel">
                <header className="between">
                  <h2>
                    回复限制 <Badge>{d.blacklist.length}</Badge>
                  </h2>
                  <button disabled={a.disabled} onClick={() => setAdding(true)}>
                    添加全局限制
                  </button>
                </header>
                {d.blacklist.map((x: Data) => {
                  const target =
                    x.group_id === '0'
                      ? '所有群'
                      : groups.find((g: Group) => g.id === x.group_id)?.name || x.group_id
                  return (
                    <Line
                      key={x.group_id + '/' + x.user_id}
                      title={x.name || x.user_id}
                      detail={target + ' · ' + x.user_id}
                    >
                      <button
                        disabled={a.disabled}
                        onClick={() =>
                          a.execute(
                            'ui.blacklist.remove',
                            { group: x.group_id, user: x.user_id },
                            '解除「' + (x.name || x.user_id) + '」的回复限制？生效范围为' + target + '。',
                          )
                        }
                      >
                        解除限制
                      </button>
                    </Line>
                  )
                })}
                {!d.blacklist.length && <Empty title="没有被限制的成员" />}
              </section>
              {adding && <ChooseMember groups={groups} close={() => setAdding(false)} />}
            </div>
          )}
        </Load>
      )}
    </Load>
  )
}
