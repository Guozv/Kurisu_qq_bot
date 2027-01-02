import { EffectiveModels } from '../system/modelCenter/EffectiveModels'
import { useState } from 'react'
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom'
import { CheckCircle2, ChevronDown, UsersRound, Search, SlidersHorizontal, X } from 'lucide-react'
import { useQueryPath } from '../api'
import { Badge, Empty, Modal, PageHeader, Tabs } from '../ui'
import {
  Choices,
  GROUPS,
  Grid,
  Status,
  stamp,
  useAction,
  validId,
  type Data,
  type Directory,
  type Group,
} from './common'
import Chat from './Chat'
import { Members, Memories } from './People'
import { Subscriptions, Tasks } from './Services'
import Quiz from './Quiz'
import Advanced from './Advanced'
import Batch from './Batch'
import s from './groups.module.css'

const tabs: Record<string, string> = {
  chat: '聊天与配图',
  members: '成员与记忆',
  subscriptions: '订阅与推送',
  quiz: '竞猜中心',
  tasks: '本群任务',
  advanced: '高级',
}

function Picker({
  data,
  choose,
  full = false,
}: {
  data: Directory
  choose: (id: string) => void
  full?: boolean
}) {
  const [scope, filter] = useState('all')
  const [term, setTerm] = useState('')
  const action = useAction()
  const [selected, select] = useState<string[]>([])
  const [editing, edit] = useState<Group[]>()
  const [receipt, showReceipt] = useState('')
  const allowed = data.items.filter((g) => g.allowed)
  const count = allowed.length
  const checked = new Set(selected)
  const targets = allowed.filter((g) => checked.has(g.id))
  const filtered = data.items
    .filter(
      (g) =>
        (scope === 'all' || g.allowed === (scope === 'allowed')) &&
        (g.name + ' ' + g.id).toLowerCase().includes(term.trim().toLowerCase()),
    )
    .sort((a, b) => Number(b.allowed) - Number(a.allowed))
  const visible = filtered.filter((g) => g.allowed)
  const visibleCount = visible.filter((g) => checked.has(g.id)).length
  const hidden = targets.length - visibleCount
  function toggle(ids: string[], on: boolean) {
    const next = new Set(targets.map((g) => g.id))
    for (const id of ids) {
      if (on) next.add(id)
      else next.delete(id)
    }
    select([...next])
  }
  const columns = [
    {
      header: '聊天后端',
      cell: ({ row }: { row: { original: Group } }) =>
        !row.original.allowed ? '—' : row.original.backend === 'gpt' ? 'GPT' : 'DeepSeek',
    },
    {
      header: '快捷入口',
      cell: ({ row: { original: g } }: { row: { original: Group } }) =>
        g.allowed ? (
          <div className={s.quick}>
            {Object.entries({
              chat: '聊天',
              members: '成员',
              memories: '记忆',
              subscriptions: '订阅',
              quiz: '竞猜',
            }).map(([key, label]) => (
              <Link key={key} to={'/groups/' + g.id + '/' + key}>
                {label}
              </Link>
            ))}
          </div>
        ) : (
          <Link to={'/groups/' + g.id + '/chat'}>查看授权</Link>
        ),
    },
  ]
  return (
    <div className={'stack ' + (full ? 'panel ' + s.directory : '')}>
      <div className="between">
        <div className="toolbar">
          <label className="row">
            <Search size={15} />
            <input
              autoFocus={!full}
              type="search"
              aria-label="搜索群名或群号"
              placeholder="搜索群名或群号"
              value={term}
              onChange={(e) => setTerm(e.target.value)}
            />
          </label>
          {full && (
            <Choices
              label="授权筛选"
              items={{
                all: '全部 ' + data.items.length,
                allowed: '已授权 ' + count,
                other: '未授权 ' + (data.items.length - count),
              }}
              value={scope}
              onChange={filter}
            />
          )}
        </div>
        <button
          disabled={action.disabled}
          onClick={() => action.submit('ui.refresh', { kind: 'groups', force: true })}
        >
          刷新群目录
        </button>
      </div>
      {full && (
        <div className={'between ' + s.batchBar}>
          <div className="row">
            <label className={s.check}>
              <input
                type="checkbox"
                aria-label="全选已授权群"
                disabled={!count}
                checked={count > 0 && targets.length === count}
                ref={(el) => {
                  if (el) el.indeterminate = targets.length > 0 && targets.length < count
                }}
                onChange={(e) => select(e.target.checked ? allowed.map((g) => g.id) : [])}
              />
              全选已授权群
            </label>
            {visible.length > 0 && visible.length < count && (
              <button
                onClick={() =>
                  toggle(
                    visible.map((g) => g.id),
                    visibleCount < visible.length,
                  )
                }
              >
                {visibleCount < visible.length ? '选中当前结果' : '取消当前结果'} · {visible.length}
              </button>
            )}
            {targets.length > 0 && (
              <button className="quiet" onClick={() => select([])}>
                清空选择
              </button>
            )}
          </div>
          <div className="row">
            <span className="small muted" aria-live="polite">
              已选 {targets.length} / {count} 个群{hidden > 0 && '，其中 ' + hidden + ' 个未显示'}
            </span>
            <button
              className="primary"
              disabled={!targets.length || action.busy}
              onClick={() => {
                showReceipt('')
                edit(targets)
              }}
            >
              <SlidersHorizontal size={15} />
              批量设置
            </button>
          </div>
          {receipt && (
            <div className={'between ' + s.receipt}>
              <span role="status">
                <CheckCircle2 size={16} /> {receipt}
              </span>
              <button className="quiet icon-btn" aria-label="关闭保存结果" onClick={() => showReceipt('')}>
                <X size={15} />
              </button>
            </div>
          )}
        </div>
      )}
      <span className="small muted">
        {data.error || (data.stale ? '已缓存的群目录' : '群目录')} · {stamp(data.at)} · 共 {data.items.length}{' '}
        个群
      </span>
      <Grid<Group>
        rows={filtered}
        empty={data.items.length ? '没有匹配的群' : '暂无群目录'}
        columns={[
          {
            header: '群聊',
            cell: ({ row: { original: g } }) => (
              <div className={s.choiceRow}>
                {full && (
                  <label className={s.check} title={g.allowed ? '加入批量设置' : '仅可选择已授权群'}>
                    <input
                      type="checkbox"
                      aria-label={'选择 ' + g.name + ' · ' + g.id}
                      disabled={!g.allowed}
                      checked={g.allowed && checked.has(g.id)}
                      onChange={(e) => toggle([g.id], e.target.checked)}
                    />
                  </label>
                )}
                <button className={s.groupChoice} onClick={() => choose(g.id)}>
                  {g.name} · {g.id}
                </button>
              </div>
            ),
          },
          { header: '成员', cell: ({ row }) => row.original.member_count ?? '—' },
          {
            header: '授权',
            cell: ({ row }) =>
              row.original.allowed ? <Badge tone="ok">已授权</Badge> : <Badge>未授权</Badge>,
          },
          {
            header: '接话设置',
            cell: ({ row }) => (!row.original.allowed ? '—' : row.original.autoreply ? '开' : '关'),
          },
          ...(full ? columns : []),
        ]}
      />
      {full && editing && (
        <Batch
          groups={editing}
          close={(message) => {
            edit(undefined)
            showReceipt(message || '')
          }}
        />
      )}
    </div>
  )
}

export default function Groups() {
  const nav = useNavigate()
  const [, gid, section = 'chat', part] = useLocation().pathname.split('/').filter(Boolean)
  const directory = useQueryPath<Directory>(GROUPS)
  const [picker, open] = useState(false)
  const data = directory.data
  if (!data) return <Status query={directory} />
  if (!gid) {
    return (
      <div className={'stack ' + s.workspace}>
        <PageHeader
          title="群管理"
          subtitle="勾选多个群或全选已授权群，统一修改设置和订阅。点击群名管理单个群。"
        />
        <Picker full data={data} choose={(id) => nav('/groups/' + id + '/chat')} />
      </div>
    )
  }
  if (!validId(gid)) return <Empty title="群号无效" action={<Link to="/groups">返回群管理</Link>} />
  const tab = section === 'memories' ? 'members' : section
  if (!Object.hasOwn(tabs, tab)) return <Navigate replace to={'/groups/' + gid + '/chat'} />
  const path = '/groups/' + gid + '/'
  const group = data.items.find((g) => g.id === gid)
  const target =
    section === 'advanced' && ['interaction', 'reasoning', 'runtime'].includes(part)
      ? section + '/' + part
      : section
  return (
    <div className={'stack ' + s.workspace}>
      <PageHeader
        title="群管理"
        subtitle={
          <span className="row">
            <button className={s.picker} aria-label="切换群聊" onClick={() => open(true)}>
              <UsersRound size={16} />
              {group?.name || '群 ' + gid}
              <ChevronDown size={14} />
            </button>
            <span className="mono">{gid}</span>
            {group?.member_count != null && <span>{group.member_count} 人</span>}
            {group && (
              <Badge tone={group.allowed ? 'ok' : 'warn'}>{group.allowed ? '已授权' : '未授权'}</Badge>
            )}
            {group?.joined === false && <Badge tone="warn">不在最新群目录</Badge>}
            {data.stale && <span className="small">目录缓存 · {stamp(data.at)}</span>}
          </span>
        }
        actions={
          <>
            <Link to="/groups">群目录</Link>
            {group?.allowed && <Link to={'/stickers?group=' + gid}>本群表情 ↗</Link>}
          </>
        }
      />
      {picker && (
        <Modal title="切换群聊" wide onClose={() => open(false)}>
          <Picker
            data={data}
            choose={(id) => {
              open(false)
              nav('/groups/' + id + '/' + target)
            }}
          />
        </Modal>
      )}
      <Tabs
        label="群管理栏目"
        active={tab}
        items={Object.entries(tabs).map(([key, label]) => ({ key, label, to: path + key }))}
      />
      <GroupView key={gid + '/' + section + '/' + part} gid={gid} section={section} part={part} />
    </div>
  )
}

function GroupView({ gid, section, part }: { gid: string; section: string; part?: string }) {
  const result = useQueryPath<Data>(GROUPS + '/' + gid)
  const action = useAction()
  if (!result.data) return <Status query={result} />
  const data = result.data
  const g: Group = data.group
  if (g.id !== gid) return <Empty title="群资料不匹配，请重新选择群聊" />
  if (!g.allowed)
    return (
      <Empty
        title="此群尚未授权"
        detail="授权后可管理聊天、成员、记忆和订阅。"
        action={
          <button
            disabled={action.disabled}
            onClick={() =>
              action.submit(
                'ui.group.access',
                { group: gid, enabled: true },
                '允许机器人使用「' + g.name + '」？',
              )
            }
          >
            授权此群
          </button>
        }
      />
    )
  const base = '/groups/' + gid + '/'
  if (section === 'members' || section === 'memories') {
    if (part && !validId(part)) return <Empty title="成员编号无效" />
    return (
      <>
        <div className="between">
          <div className={s.links}>
            <Link aria-current={section === 'members' ? 'page' : undefined} to={base + 'members'}>
              成员与画像
            </Link>
            <Link aria-current={section === 'memories' ? 'page' : undefined} to={base + 'memories'}>
              三层记忆
            </Link>
          </div>
          <span className="small muted">仅显示当前群的资料</span>
        </div>
        <EffectiveModels
          scope={'group:' + gid}
          tasks={
            section === 'members'
              ? ['memory.profile', 'memory.learning']
              : ['memory.member_summary', 'memory.compaction']
          }
        />
        {section === 'members' ? <Members g={g} uid={part} /> : <Memories g={g} uid={part} />}
      </>
    )
  }
  if (section === 'subscriptions') return <Subscriptions data={data} />
  if (section === 'tasks') return <Tasks g={g} />
  if (section === 'quiz') return <Quiz g={g} />
  if (section === 'advanced') return <Advanced data={data} part={part} />
  return (
    <>
      <EffectiveModels scope={'group:' + gid} tasks={['chat.direct', 'chat.automatic', 'chat.vision']} />
      <Chat data={data} />
    </>
  )
}
