import { useLayoutEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ArrowRight, Check, RotateCw } from 'lucide-react'
import { get, job, queryClient, useQueryPath } from '../api'
import { Badge, Empty, Modal } from '../ui'
import { Choices, GROUPS, Status, useAction, type Group } from './common'
import {
  current,
  display,
  distribution,
  fieldFor,
  isSource,
  prepare,
  sections,
  sourceNames,
  type Catalog,
  type Draft,
  type Field,
  type Snapshot,
} from './batchSettings'
import s from './batch.module.css'

type EditorProps = {
  snapshot: Snapshot
  draft: Draft
  set: (key: string, value: string) => void
}

function Setting({ field, snapshot, draft, set, error }: EditorProps & { field: Field; error?: string }) {
  const { key, label, options, flags } = field
  const value = draft[key] ?? ''
  const range = snapshot.limits[key]
  return (
    <label className={s.setting} data-changed={!!value}>
      <span>
        <strong>{label}</strong>
        <span className={s.hint}>
          {distribution(snapshot.items, field)}
          {range && ' · 可填 ' + range.join('–') + ' 秒'}
          {flags?.some((name) => snapshot.flags[name] === false) && (
            <span className={s.warn}>全局已关闭</span>
          )}
        </span>
        {error && (
          <span className={s.error} role="alert">
            {error}
          </span>
        )}
      </span>
      {options ? (
        <select aria-label={label} value={value} onChange={(e) => set(key, e.target.value)}>
          <option value="">保持原设置</option>
          {Object.entries(options).map(([v, text]) => (
            <option key={v} value={v}>
              {text}
            </option>
          ))}
        </select>
      ) : (
        <span className={s.seconds}>
          <input
            inputMode="numeric"
            aria-label={label}
            aria-invalid={!!error}
            maxLength={8}
            placeholder="保持原设置"
            value={value}
            onChange={(e) => set(key, e.target.value.trim())}
          />
          秒
        </span>
      )}
    </label>
  )
}

function Sources({
  names,
  loading,
  retry,
  ...editor
}: EditorProps & {
  names: Map<string, string>
  loading: boolean
  retry?: () => void
}) {
  const [kind, choose] = useState('event')
  const [term, search] = useState('')
  const [limit, more] = useState(10)
  const query = term.trim().toLowerCase()
  const keys = new Set(editor.snapshot.items.flatMap((item) => Object.keys(item.values.cs)))
  names.forEach((_, k) => keys.add(k))
  Object.keys(editor.draft)
    .filter(isSource)
    .forEach((k) => keys.add(k))
  const url =
    /^https:\/\/(?:www\.)?hltv\.org\/(events|team)\/([1-9][0-9]{0,9})(?:\/[^/?#]*)?\/?(?:[?#].*)?$/i.exec(
      query,
    )
  const direct = url
    ? (url[1] === 'events' ? 'event:' : 'team:') + url[2]
    : /^[1-9][0-9]{0,9}$/.test(query)
      ? kind + ':' + query
      : ''
  const matches = [...keys].filter(
    (key) =>
      key.startsWith(kind + ':') &&
      key !== direct &&
      (!query || key.split(':')[1].includes(query) || names.get(key)?.toLowerCase().includes(query)),
  )
  if (direct) matches.unshift(direct)
  return (
    <div>
      <div className={'toolbar ' + s.find}>
        <Choices
          label="订阅类型"
          items={{ event: '赛事', team: '战队' }}
          value={kind}
          onChange={(v) => {
            choose(v)
            search('')
            more(10)
          }}
        />
        <input
          type="search"
          aria-label="搜索赛事与战队"
          placeholder="名称、HLTV 编号或链接"
          value={term}
          onChange={(e) => {
            const value = e.target.value
            search(value)
            more(10)
            if (/^https:\/\/(?:www\.)?hltv\.org\/team\//i.test(value.trim())) choose('team')
            if (/^https:\/\/(?:www\.)?hltv\.org\/events\//i.test(value.trim())) choose('event')
          }}
        />
      </div>
      {retry && <button onClick={retry}>目录加载失败，重试</button>}
      {matches.slice(0, limit).map((key) => (
        <Setting {...editor} key={key} field={fieldFor(key, names)} />
      ))}
      {matches.length > limit && (
        <button className="quiet" onClick={() => more(limit + 20)}>
          显示更多 · 还剩 {matches.length - limit} 项
        </button>
      )}
      {!matches.length &&
        (loading ? (
          <p className="muted">读取目录中…</p>
        ) : (
          <Empty
            title="未找到匹配项目"
            detail="选择赛事或战队后，输入对应的 HLTV 数字编号，或直接粘贴 HLTV 链接。"
          />
        ))}
    </div>
  )
}

function Review({
  groups,
  draft,
  names,
  differences,
}: {
  groups: Group[]
  draft: Draft
  names: Map<string, string>
  differences: ReturnType<typeof prepare>['differences']
}) {
  const changed = new Set(differences.flatMap((row) => row.keys))
  return (
    <>
      <p className="muted small">按下方清单一次保存。任一群授权或配置已变化时，整批停止。</p>
      {(changed.has('learning') || (changed.has('profiles') && draft.profiles === 'false')) && (
        <p className={s.warn}>修改自动学习或关闭画像会清空对应群尚未学习的消息，已保存的画像保留。</p>
      )}
      {((changed.has('tibo') && draft.tibo === 'off') ||
        ['top20', 'steam'].some((k) => changed.has(k) && draft[k] === 'false')) && (
        <p className={s.warn}>取消订阅也会取消相应的待发自动推送。</p>
      )}
      {differences.map(({ item, keys }, index) => (
        <section className={s.review} key={item.id}>
          <div className="between">
            <strong>
              {groups[index].name} <span className="muted small mono">· {item.id}</span>
            </strong>
            {keys.length ? <Badge tone="accent">{keys.length} 项变更</Badge> : <Badge>无需更改</Badge>}
          </div>
          {keys.map((key) => {
            const field = fieldFor(key, names)
            return (
              <div className={s.change} key={key}>
                <span>{field.label}</span>
                <span className={s.transition}>
                  <span>{display(field, current(item, key))}</span>
                  <ArrowRight size={14} aria-label="改为" />
                  <strong>{display(field, draft[key])}</strong>
                </span>
              </div>
            )
          })}
        </section>
      ))}
    </>
  )
}

export default function Batch({ groups, close }: { groups: Group[]; close: (message?: string) => void }) {
  const ids = groups.map((group) => group.id)
  const action = useAction('groups', 'inline')
  const [tab, switchTab] = useState(0)
  const [draft, update] = useState<Draft>({})
  const [reviewing, review] = useState(false)
  const [failed, fail] = useState(false)
  const start = useRef<HTMLDivElement>(null)
  // Freeze this selection and revision until the user explicitly reloads it.
  const snapshot = useQuery({
    queryKey: ['group-batch', ids],
    gcTime: 0,
    staleTime: Infinity,
    queryFn: async ({ signal }) => {
      const result = await get<Snapshot>(GROUPS + '/batch?ids=' + ids.join(','), signal)
      if (result.items.length !== ids.length || result.items.some((item, i) => item.id !== ids[i]))
        throw new Error('群列表已变化，请重新选择。')
      return result
    },
  })
  const active = sections[tab]
  const sports = !active.fields.length
  const catalog = useQueryPath<Catalog>('/api/workspace/cs-directory', { enabled: sports })
  const names = sourceNames(catalog.data)
  useLayoutEffect(() => {
    if (start.current?.parentElement) start.current.parentElement.scrollTop = 0
  }, [reviewing, tab, failed])
  function exit() {
    if (action.busy) return
    if (snapshot.error || failed) void queryClient.invalidateQueries({ queryKey: [GROUPS] })
    close()
  }
  const data = snapshot.data
  if (!data || snapshot.error)
    return (
      <Modal wide title="读取所选群设置" onClose={exit}>
        <Status query={snapshot} />
      </Modal>
    )
  const editor = {
    draft,
    snapshot: data,
    set: (key: string, value: string) => {
      const next = { ...draft }
      if (value) next[key] = value
      else delete next[key]
      update(next)
    },
  }
  const { changes, differences, affected, errors } = prepare(data, draft)
  const count = Object.keys(draft).length
  const invalid = Object.keys(errors).length
  const summary = invalid
    ? invalid + ' 项时间设置有误'
    : count
      ? affected
        ? '将更新 ' + affected + ' 个群'
        : '已与各群设置一致'
      : '未选择修改项'
  const save = async () => {
    if (!reviewing || invalid || !affected || failed) return
    let receipt = ''
    const ok = await action.run(async () => {
      const result = await job<{ result: string }>(
        'ui.group.batch',
        { groups: ids, revision: data.revision, changes },
        { confirm: { reviewed: true } },
      )
      receipt = result.result
    })
    if (ok) close(receipt)
    else fail(true)
  }
  const footer = (
    <>
      <span className={s.summary} aria-live="polite">
        {action.writable ? summary : '当前为只读模式'}
      </span>
      {reviewing || failed ? (
        <>
          <button disabled={action.busy} onClick={failed ? exit : () => review(false)}>
            {failed ? '关闭并返回群目录' : '返回修改'}
          </button>
          {failed ? (
            <button
              onClick={async () => {
                review(false)
                fail(false)
                await snapshot.refetch()
              }}
            >
              <RotateCw size={15} />
              刷新设置，保留修改
            </button>
          ) : (
            <button className="primary" disabled={action.disabled || !!invalid || !affected} onClick={save}>
              <Check size={16} />
              {action.busy ? '保存中…' : '确认应用到 ' + affected + ' 个群'}
            </button>
          )}
        </>
      ) : (
        <>
          {count > 0 && (
            <button className="quiet" onClick={() => update({})}>
              清空修改
            </button>
          )}
          <button
            className="primary"
            disabled={!affected || !!invalid || snapshot.isFetching}
            onClick={() => review(true)}
          >
            预览变更
            <ArrowRight size={15} />
          </button>
        </>
      )}
    </>
  )
  return (
    <Modal
      wide
      title={(reviewing ? '确认变更' : '批量设置') + ' · 已选 ' + ids.length + ' 个群'}
      onClose={exit}
      footer={footer}
    >
      <div ref={start} className={s.content}>
        {failed && (
          <div className={s.error} role="alert">
            {action.failure?.message || '保存未完成，请核对操作记录。'}
          </div>
        )}
        {reviewing ? (
          <Review groups={groups} draft={draft} names={names} differences={differences} />
        ) : (
          <>
            <details className={s.targets}>
              <summary>
                查看所选群 ·{' '}
                {groups
                  .slice(0, 3)
                  .map((g) => g.name)
                  .join('、')}
                {groups.length > 3 && ' 等 ' + ids.length + ' 个群'}
              </summary>
              <ul>
                {groups.map((g) => (
                  <li key={g.id}>
                    {g.name} <span className="muted mono">· {g.id}</span>
                  </li>
                ))}
              </ul>
            </details>
            <div className={s.sections} role="group" aria-label="批量设置栏目">
              {sections.map(({ label, fields }, i) => {
                const keys = fields.length ? fields.map((f) => f.key) : Object.keys(draft).filter(isSource)
                const edits = keys.filter((k) => draft[k]).length
                return (
                  <button
                    key={label}
                    aria-pressed={tab === i}
                    aria-label={label}
                    onClick={() => switchTab(i)}
                  >
                    {label}
                    {edits > 0 && <b className={keys.some((k) => errors[k]) ? s.error : ''}>{edits}</b>}
                  </button>
                )
              })}
            </div>
            <p className={s.hint}>{active.help}</p>
            {sports ? (
              <Sources
                {...editor}
                names={names}
                loading={catalog.isLoading}
                retry={catalog.error ? () => void catalog.refetch() : undefined}
              />
            ) : (
              <div>
                {active.fields.map((f) => (
                  <Setting {...editor} field={f} key={f.key} error={errors[f.key]} />
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </Modal>
  )
}
