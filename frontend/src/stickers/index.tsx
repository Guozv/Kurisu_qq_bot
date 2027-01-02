import { EffectiveModels } from '../system/modelCenter/EffectiveModels'
import { useState } from 'react'
import { Link, useLocation, useSearchParams } from 'react-router-dom'
import { LayoutGrid, List, UploadCloud } from 'lucide-react'
import { apiUrl, post, useQueryPath } from '../api'
import { Badge, Empty, PageHeader, Tabs } from '../ui'
import {
  Choices,
  FREQUENCY,
  Grid,
  GROUPS,
  Pager,
  Status,
  Toggle,
  params,
  stamp,
  useAction,
  useSearch,
  type Data,
  type Directory,
  type Group,
} from '../groups/common'
import { Editor, Upload, STICKERS, owner, statuses } from './Editor'
import s from './stickers.module.css'

export default function Stickers() {
  const { pathname, search, hash } = useLocation()
  // A history change must discard the original dialog, file, asset ID and destination together.
  return (
    <StickerWorkspace
      key={pathname + search + hash}
      tab={pathname.split('/').filter(Boolean)[1] || 'library'}
    />
  )
}

function StickerWorkspace({ tab }: { tab: string }) {
  const [search, set] = useSearchParams()
  const group = search.get('group') || ''
  const directory = useQueryPath<Directory>(GROUPS)
  const [upload, showUpload] = useState(false)
  const groups = directory.data?.items.filter((g) => g.allowed) || []
  const selected = groups.find((g) => g.id === group)
  const query = group ? '?group=' + encodeURIComponent(group) : ''
  if (!directory.data) return <Status query={directory} />
  if (group && !selected)
    return <Empty title="此群不在已授权目录中" action={<Link to="/stickers">返回表情库</Link>} />
  return (
    <div className={'stack ' + s.workspace}>
      <PageHeader
        title="表情库"
        subtitle={
          selected ? (
            <Link to={'/groups/' + group + '/chat'}>{selected.name} · 返回群管理</Link>
          ) : (
            '共享图片可用于所有群，群内图片仅在所属群可用。'
          )
        }
        actions={
          <button className="primary" onClick={() => showUpload(true)}>
            <UploadCloud size={16} />
            上传图片
          </button>
        }
      />
      <Tabs
        active={tab}
        label="表情栏目"
        items={[
          { key: 'library', label: '图片与备注', to: '/stickers' + query },
          { key: 'policy', label: '自动配图', to: '/stickers/policy' + query },
          { key: 'diagnostics', label: '配图记录', to: '/stickers/diagnostics' + query },
        ]}
      />
      <div className="toolbar">
        <label className="row">
          查看范围
          <select value={group} onChange={(e) => set(e.target.value ? { group: e.target.value } : {})}>
            <option value="">{tab === 'policy' ? '全局默认（含主人私聊）' : '全部可管理范围'}</option>
            {groups.map((g) => (
              <option key={g.id} value={g.id}>
                {g.name} · {g.id}
              </option>
            ))}
          </select>
        </label>
        {selected && <span className="muted small">含共享图片</span>}
      </div>
      <EffectiveModels
        scope={group ? 'group:' + group : 'global'}
        tasks={tab === 'library' && !group ? ['sticker.classify', 'sticker.describe'] : ['sticker.choose']}
      />
      {tab === 'policy' ? (
        <Policy key={group} selected={selected} />
      ) : tab === 'diagnostics' ? (
        <Diagnostics group={group} />
      ) : (
        <Gallery key={group} groups={groups} group={group} />
      )}
      {upload && <Upload groups={groups} group={group} onClose={() => showUpload(false)} />}
    </div>
  )
}

function Gallery({ group, groups }: { group: string; groups: Group[] }) {
  const { query, offset, page, search } = useSearch()
  const [scope, filter] = useState('')
  const [phase, setPhase] = useState('')
  const [layout, setLayout] = useState<'tiles' | 'list'>(() => {
    try {
      if (localStorage.getItem('kurisu.stickers.layout') === 'list') return 'list'
    } catch {
      /* local preferences are optional */
    }
    return 'tiles'
  })
  const setView = (value: 'tiles' | 'list') => {
    setLayout(value)
    try {
      localStorage.setItem('kurisu.stickers.layout', value)
    } catch {
      /* session only */
    }
  }
  const [auto, change] = useState('')
  const [id, select] = useState<number>()
  const action = useAction('stickers')
  const path = STICKERS + '?' + params({ query, offset, ...(group ? { group } : {}), scope, auto, phase })
  const result = useQueryPath<Data>(path)
  const d = result.data
  const options: Record<string, string> = group
    ? { '': '全部', group: '仅本群', shared: '仅共享' }
    : { '': '全部', shared: '仅共享', private: '主人私聊' }
  return (
    <>
      <div className="toolbar">
        {search('搜索画面、文字或使用场景')}
        <Choices
          label="图片归属"
          items={options}
          value={scope}
          onChange={(v) => {
            filter(v)
            page(0)
          }}
        />
        <select
          aria-label="自动配图筛选"
          value={auto}
          onChange={(e) => {
            change(e.target.value)
            page(0)
          }}
        >
          <option value="">全部配图设置</option>
          <option value="on">可参与自动配图</option>
          <option value="off">未参与自动配图</option>
          <option value="disabled">已手动停用</option>
        </select>
        <select
          aria-label="识别状态"
          value={phase}
          onChange={(e) => {
            setPhase(e.target.value)
            page(0)
          }}
        >
          <option value="">全部识别状态</option>
          <option value="pending">待识别</option>
          <option value="needs_review">需人工检查</option>
          <option value="failed">识别失败</option>
          <option value="ready">说明可用</option>
        </select>
        <div className={s.layout} role="group" aria-label="表情视图">
          <button
            aria-label="网格视图"
            title="网格视图"
            aria-pressed={layout === 'tiles'}
            onClick={() => setView('tiles')}
          >
            <LayoutGrid size={16} />
          </button>
          <button
            aria-label="列表视图"
            title="列表视图"
            aria-pressed={layout === 'list'}
            onClick={() => setView('list')}
          >
            <List size={17} />
          </button>
        </div>
      </div>
      {!d ? (
        <Status query={result} />
      ) : (
        <>
          <div className="between">
            <div className="row">
              {Object.entries(d.progress as Record<string, number>).map(([k, n]) => (
                <Badge key={k} tone={k === 'needs_review' ? 'warn' : k === 'ready' ? 'ok' : 'muted'}>
                  {statuses[k] || k} {n}
                </Badge>
              ))}
              {d.paused && <Badge tone="warn">识别暂停</Badge>}
            </div>
            <div className="row">
              <button onClick={() => result.refetch()}>刷新进度</button>
              {!group && (
                <>
                  <button
                    disabled={action.disabled}
                    onClick={() => {
                      if (confirm('为所有范围的缺失图片补全说明？将调用视觉模型，不会向 QQ 发消息。'))
                        void action.run(() => post(STICKERS + '/describe', {}), '已提交补全任务')
                    }}
                  >
                    补全缺失说明
                  </button>
                  <button
                    disabled={action.disabled}
                    onClick={() =>
                      action.run(() => post(STICKERS + '/describe/pause', { paused: !d.paused }))
                    }
                  >
                    {d.paused ? '继续识别' : '暂停识别'}
                  </button>
                </>
              )}
            </div>
          </div>
          {!d.items.length ? (
            <Empty title="没有匹配的图片" detail="可调整搜索内容或查看范围。" />
          ) : (
            <div
              className={layout === 'list' ? s.list : s.gallery}
              role="group"
              aria-label={layout === 'list' ? '表情列表' : '表情网格'}
            >
              {d.items.map((item: Data) => (
                <button key={item.id} className={s.tile} onClick={() => select(item.id)}>
                  <img
                    loading="lazy"
                    src={apiUrl(STICKERS + '/' + item.id + '/image')}
                    alt={item.effective.title || item.name || '表情'}
                  />
                  <span className={s.caption}>
                    <strong>{item.effective.title || item.name || '待命名图片'}</strong>
                    <span className="muted small">
                      #{item.id} · {owner(item, groups)}
                    </span>
                    <span className="row">
                      <Badge
                        tone={item.auto_eligible ? 'ok' : item.status === 'needs_review' ? 'warn' : 'muted'}
                      >
                        {statuses[item.status]}
                      </Badge>
                      {Object.keys(item.manual).length > 0 && <Badge tone="accent">人工备注</Badge>}
                      {!item.auto_enabled && <Badge>配图关闭</Badge>}
                    </span>
                    <span className={s.excerpt}>
                      {item.review_reason || item.effective.meaning || item.effective.use_cases?.[0]}
                    </span>
                  </span>
                </button>
              ))}
            </div>
          )}
          <Pager total={d.total} offset={offset} size={40} page={page} />
          {id !== undefined && (
            <Editor key={id} id={id} group={group} groups={groups} onClose={() => select(undefined)} />
          )}
        </>
      )}
    </>
  )
}

function Policy({ selected }: { selected?: Group }) {
  const result = useQueryPath<Data>(STICKERS + '/policy')
  const global = useQueryPath<Data>('/api/workspace/global', { enabled: !selected })
  const { disabled, run, submit } = useAction('stickers')
  const d = result.data
  if (!d) return <Status query={result} />
  const local = d.groups.find((g: Data) => g.group_id === selected?.id)
  if (selected && !local) return <Empty title="此群暂无配图设置" />
  const cfg = local?.override || d.global,
    effective = local?.effective || d.global
  const enabled = cfg.enabled ?? true,
    level = cfg.level || 'default'
  const save = (changes: Data) =>
    run(() => post(STICKERS + '/policy', { group_id: selected?.id || '0', enabled, level, ...changes }))
  const { default: _, ...levels } = FREQUENCY
  return (
    <section className="panel">
      <div className="between">
        <h2>{selected?.name || '全局默认'} · 自动配图</h2>
        <Badge tone={d.library_enabled && effective.enabled ? 'ok' : 'warn'}>
          {!d.library_enabled
            ? '表情库已关闭'
            : !d.global.enabled
              ? '全局配图关闭'
              : effective.enabled
                ? '生效中 · ' + levels[effective.level as keyof typeof levels]
                : '已关闭'}
        </Badge>
      </div>
      <Toggle
        label="允许自动配图"
        checked={enabled}
        disabled={disabled}
        onChange={(enabled) => save({ enabled })}
        hint="只影响已发出的闲聊回复，不改变接话频率"
      />
      <div className="field-row">
        配图频率
        <Choices
          label="配图频率"
          items={selected ? FREQUENCY : levels}
          value={level}
          disabled={disabled}
          onChange={(level) => save({ level })}
        />
      </div>
      {!selected &&
        (global.data ? (
          <Toggle
            label="静默收集群内新表情"
            checked={global.data.sticker_collection}
            disabled={disabled}
            onChange={(enabled) => submit('ui.sticker.collection', { enabled })}
            hint="仅影响之后的新图片"
          />
        ) : (
          <Status query={global} />
        ))}
    </section>
  )
}

const reasons: Record<string, string> = {
  disabled: '自动配图已关闭',
  not_conversation: '不是简短闲聊',
  explicit_or_formal: '要求纯文字或固定格式',
  selector_unavailable: '选图模型不可用',
  sending: '上一张仍在发送',
  cooldown: '冷却中',
  frequency: '避免连续配图',
  no_candidates: '没有已说明图片',
  not_suitable: '语境不适合',
  no_match: '无匹配',
  not_selected: '使用纯文字',
  invalid_selection: '选图未通过校验',
  selector_timeout: '选图超时',
  selector_error: '选图失败',
  candidate_changed: '图片或备注变化',
  matched: '已选中',
  sent: '已确认发送',
  send_failed: '发送失败',
  send_uncertain: '结果未知，不会重发',
  send_skipped: '权限或资料变化',
}
function Diagnostics({ group }: { group: string }) {
  const result = useQueryPath<{ items: Data[] }>(STICKERS + '/diagnostics')
  return (
    <section className="panel stack">
      <div className="between">
        <h2>最近配图记录</h2>
        <button onClick={() => result.refetch()}>刷新记录</button>
      </div>
      <p className="muted small">从全部会话最近 30 条记录中筛选 · 北京时间</p>
      {!result.data ? (
        <Status query={result} />
      ) : (
        <Grid
          rows={result.data.items.filter((i) => !group || i.group_id === group)}
          empty="暂无配图记录"
          columns={[
            { header: '时间', cell: ({ row }) => stamp(row.original.at) },
            {
              header: '会话',
              cell: ({ row }) => (row.original.group_id ? '群 ' + row.original.group_id : '主人私聊'),
            },
            {
              header: '图片',
              cell: ({ row }) => (row.original.asset_id ? '#' + row.original.asset_id : '—'),
            },
            { header: '结果与原因', cell: ({ row }) => reasons[row.original.reason] || row.original.reason },
            { header: '耗时', cell: ({ row }) => row.original.elapsed_ms + ' ms' },
          ]}
        />
      )}
    </section>
  )
}
