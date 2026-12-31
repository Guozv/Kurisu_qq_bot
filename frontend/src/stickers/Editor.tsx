import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { apiUrl, get, job, post, request, useQueryPath } from '../api'
import { Badge, Modal } from '../ui'
import {
  GROUPS,
  Status,
  Toggle,
  stamp,
  useAction,
  type Directory,
  type Group,
  type Data,
} from '../groups/common'
import s from './stickers.module.css'

export const STICKERS = '/api/management/stickers'
export const statuses: Record<string, string> = {
  missing: '待补全',
  queued: '排队中',
  running: '正在识别',
  ready: '说明可用',
  needs_review: '需人工检查',
  failed: '识别失败',
}
type Props = { groups: Group[]; group: string; onClose: () => void }
// Both the selected option and the route constrain a sticker's destination. Avoid the
// browser's fallback to the first option if a previously selected group disappears.
function allowedTarget(group: string, destination: string, groups: Group[]) {
  const allowed = (id: string) => groups.some((g) => g.allowed && g.id === id)
  if (group && !allowed(group)) return false
  if (destination === 'shared') return true
  if (destination === '0') return !group
  return (!group || group === destination) && allowed(destination)
}

function useTargetGuard(group: string, destination: string, groups: Group[], writable: boolean) {
  const valid = allowedTarget(group, destination, groups)
  const current = useRef(false)
  const route = useRef(window.location.hash)
  useLayoutEffect(() => {
    current.current = valid && writable
    return () => {
      current.current = false
    }
  }, [valid, writable, group, destination])
  function check() {
    if (!current.current || route.current !== window.location.hash)
      throw new Error('查看范围或权限已变化，已停止提交。')
  }
  async function verify() {
    check()
    if (group || !['0', 'shared'].includes(destination)) {
      const directory = await get<Directory>(GROUPS)
      check()
      if (!allowedTarget(group, destination, directory.items))
        throw new Error('目标群已不在授权范围，请重新选择。')
    }
  }
  return { valid, check, verify }
}

const groupName = (id: string, groups: Group[]) => groups.find((g) => g.id === id)?.name || '群 ' + id
export const owner = (item: Data, groups: Group[]) =>
  item.shared ? '共享' : item.group_id ? groupName(item.group_id, groups) : '主人私聊'
const fields: Record<string, string> = {
  title: '简短名称',
  meaning: '表达含义',
  visual: '画面与动作',
  visible_text: '图中文字',
  style: '语气与风格',
  use_cases: '适用场景',
  avoid_cases: '不适用场景',
  keywords: '检索词',
  uncertainty: '尚不确定的内容',
}
const limits: Record<string, number> = {
  title: 60,
  meaning: 240,
  visual: 360,
  visible_text: 360,
  style: 120,
  uncertainty: 200,
}
const display = (v: unknown) => (Array.isArray(v) ? v.join('\n') : String(v ?? ''))

export function Editor(props: Props & { id: number }) {
  const result = useQueryPath<Data>(STICKERS + '/' + props.id)
  if (!result.data)
    return (
      <Modal drawer title="图片说明" onClose={props.onClose}>
        <Status query={result} />
      </Modal>
    )
  const item = result.data
  if (item.id !== props.id || (props.group && !(item.shared || props.group === item.group_id)))
    return (
      <Modal drawer title="图片说明" onClose={props.onClose}>
        图片不属于当前范围。
      </Modal>
    )
  return (
    <Annotation
      {...props}
      initial={item}
      reload={async () => {
        const r = await result.refetch()
        if (r.error) throw r.error
        return r.data!
      }}
    />
  )
}

function Annotation({
  initial,
  groups,
  group,
  reload,
  onClose,
}: Props & { initial: Data; reload: () => Promise<Data> }) {
  const [item, setItem] = useState(initial)
  const [edits, set] = useState<Record<string, string>>({})
  const [enabled, allow] = useState<boolean>()
  const [warnings, warn] = useState<string[]>([])
  const [destination, target] = useState(group || initial.group_id || '0')
  const { run, versioned, submit, disabled, failure, busy, writable } = useAction('stickers')
  const recipientGuard = useTargetGuard(group, destination, groups, writable)
  const dirty = !!Object.keys(edits).length || enabled !== undefined
  const close = () => {
    if (!busy && (!dirty || confirm('放弃未保存的说明修改？'))) onClose()
  }
  useEffect(() => {
    if (!dirty) return
    const protect = (e: BeforeUnloadEvent) => {
      e.preventDefault()
      e.returnValue = ''
    }
    window.addEventListener('beforeunload', protect)
    return () => window.removeEventListener('beforeunload', protect)
  }, [dirty])
  async function save(reset = false) {
    if (reset && !confirm('撤销「' + owner(item, groups) + '」这张图片的全部人工备注？')) return
    const manual: Data = reset ? {} : { ...item.manual }
    if (!reset)
      for (const [k, input] of Object.entries(edits)) {
        const value = limits[k]
          ? input.trim()
          : input
              .split('\n')
              .map((v) => v.trim())
              .filter(Boolean)
        if (display(value) === display(item.automatic[k])) delete manual[k]
        else manual[k] = value
      }
    if (
      await run(
        () =>
          versioned(STICKERS + '/' + item.id + '/annotation', {
            manual,
            auto_enabled: enabled ?? item.auto_enabled,
            revision: item.revision,
          }),
        '已保存图片说明',
      )
    )
      onClose()
  }
  async function merge() {
    try {
      const fresh = await reload()
      const conflicts = Object.keys(edits)
        .filter((k) => display(item.effective[k]) !== display(fresh.effective[k]))
        .map((k) => fields[k] + ' · 最新值为 ' + (display(fresh.effective[k]) || '空'))
      if (enabled !== undefined && item.auto_enabled !== fresh.auto_enabled)
        conflicts.push('最新自动配图设置为' + (fresh.auto_enabled ? '开启' : '关闭'))
      setItem(fresh)
      warn(['已保留本地编辑，请核对后保存。', ...conflicts])
    } catch (e) {
      warn([String(e)])
    }
  }
  const recipient =
    destination === '0' ? '主人私聊' : groupName(destination, groups) + '（' + destination + '）'
  return (
    <Modal
      drawer
      title={'图片说明 · #' + item.id}
      onClose={close}
      footer={
        <>
          <button disabled={disabled || !Object.keys(item.manual).length} onClick={() => save(true)}>
            撤销人工备注
          </button>
          <button className="primary" disabled={disabled || !dirty} onClick={() => save()}>
            保存说明
          </button>
        </>
      }
    >
      <div className={s.editor}>
        <div className="stack">
          <img
            className={s.preview}
            src={apiUrl(STICKERS + '/' + item.id + '/image')}
            alt={item.name || '表情预览'}
          />
          <div className="row">
            <Badge>{owner(item, groups)}</Badge>
            <Badge tone={item.auto_eligible ? 'ok' : 'warn'}>{statuses[item.status]}</Badge>
          </div>
          <span className="small muted">
            版本 {item.revision} · {stamp(item.updated_at)}
          </span>
          {item.shared && <p className="warn-text">共享图片，修改会影响所有群。</p>}
          {item.review_reason && <p className="warn-text">已暂停自动发送 · {item.review_reason}</p>}
          {item.error && <p className="danger-text">识别失败，可重新识别。</p>}
          <Toggle
            label="允许自动配图"
            hint="仍需通过图片审核"
            checked={enabled ?? item.auto_enabled}
            disabled={disabled}
            onChange={allow}
          />
        </div>
        <div className="stack">
          {failure && (
            <div className="notice" role="alert">
              {failure.message}
              {failure.status === 409 && <button onClick={merge}>加载最新版本，保留编辑</button>}
            </div>
          )}
          {warnings.map((w) => (
            <p className="warn-text" key={w}>
              {w}
            </p>
          ))}
          {Object.entries(fields).map(([k, label]) => (
            <label key={k} className="field">
              <span className="between">
                {label}
                {!limits[k] && '（每行一条）'}
                <small className="muted">{k in item.manual ? '人工备注' : '自动说明'}</small>
              </span>
              <textarea
                aria-label={label}
                rows={k === 'title' ? 1 : 2}
                disabled={disabled}
                maxLength={limits[k] || 900}
                value={edits[k] ?? display(item.effective[k])}
                onChange={(e) => set({ ...edits, [k]: e.target.value })}
              />
            </label>
          ))}
        </div>
        <div className="stack">
          <h3>识别与发送</h3>
          <button
            disabled={disabled || dirty}
            onClick={async () => {
              if (
                confirm('调用视觉模型重新识别这张图片？人工备注会保留。') &&
                (await run(
                  () => post(STICKERS + '/describe', { ids: [item.id], retry: true }),
                  '已提交识别请求',
                ))
              )
                onClose()
            }}
          >
            重新识别
          </button>
          {item.shared && !group && (
            <select
              aria-label="发送目标"
              disabled={busy}
              value={destination}
              onChange={(e) => target(e.target.value)}
            >
              {!recipientGuard.valid && (
                <option value={destination} disabled>
                  原目标已不可用
                </option>
              )}
              <option value="0">主人私聊</option>
              {groups.map((g) => (
                <option key={g.id} value={g.id}>
                  {g.name} · {g.id}
                </option>
              ))}
            </select>
          )}
          <button
            disabled={disabled || dirty || !recipientGuard.valid}
            onClick={async () => {
              if (
                await run(async () => {
                  await recipientGuard.verify()
                  recipientGuard.check()
                  return job(
                    'ui.sticker.send',
                    { sticker: String(item.id), group: destination },
                    { confirm: '发送图片 #' + item.id + ' 到「' + recipient + '」？' },
                  )
                })
              )
                onClose()
            }}
          >
            发送到{recipient}
          </button>
          <button
            className="danger"
            disabled={disabled || dirty}
            onClick={async () => {
              if (
                await submit(
                  'ui.sticker.delete',
                  { sticker: String(item.id), group: item.group_id || '0' },
                  '删除图片 #' +
                    item.id +
                    ' 及说明？' +
                    (item.shared ? '所有群都将无法使用这张共享图片。' : ''),
                )
              )
                onClose()
            }}
          >
            删除图片
          </button>
        </div>
      </div>
    </Modal>
  )
}

export function Upload({ group, groups, onClose }: Props) {
  const [destination, target] = useState(group || 'shared')
  const [name, rename] = useState('')
  const [file, choose] = useState<File>()
  const [url, preview] = useState('')
  const [error, fail] = useState('')
  const { writable, disabled, run, busy, failure } = useAction('stickers')
  const guard = useTargetGuard(group, destination, groups, writable)
  const token = useRef('')
  const validName = /^[\p{L}\p{N}_-]{1,24}$/u.test(name.trim())
  useEffect(() => {
    if (!file) return
    const reader = new FileReader()
    reader.onload = () => preview(String(reader.result))
    reader.onerror = () => fail('读取图片失败')
    reader.readAsDataURL(file)
    return () => reader.abort()
  }, [file])
  async function upload() {
    if (!file || !validName || disabled || !guard.valid || !url || error) return
    if (destination === 'shared' && !confirm('将「' + name.trim() + '」存为所有群都可用的共享图片？')) return
    if (
      await run(async () => {
        if (!token.current) {
          await guard.verify()
          guard.check()
          const response = await request('/api/management/uploads', {
            method: 'POST',
            headers: { 'Content-Type': file.type },
            body: file,
          })
          token.current = (await response.json()).id
        }
        // The first request only staged the bytes. A scope or authorization change
        // during transfer must stop the actual save, including on a staged retry.
        await guard.verify()
        guard.check()
        return job('ui.sticker.upload', {
          asset: token.current,
          name: name.trim(),
          group: destination === 'shared' ? '0' : destination,
          shared: destination === 'shared',
        })
      })
    )
      onClose()
  }
  return (
    <Modal
      title="上传表情图片"
      onClose={() => {
        if (!busy) onClose()
      }}
      footer={
        <button
          className="primary"
          disabled={disabled || !file || !url || !!error || !validName || !guard.valid}
          onClick={upload}
        >
          保存图片
        </button>
      }
    >
      <div className="stack">
        {!writable && <p className="notice">只读模式，仅在本机预览图片。</p>}
        <label className="field">
          选择图片 · 最大 4 MiB
          <input
            type="file"
            disabled={busy}
            accept="image/png,image/jpeg,image/gif,image/webp"
            onChange={(e) => {
              const f = e.target.files?.[0]
              token.current = ''
              choose(undefined)
              preview('')
              fail('')
              if (!f) return
              if (!/^image\/(png|jpeg|gif|webp)$/.test(f.type) || !f.size || f.size > 4 * 1024 * 1024)
                return fail('请选择不超过 4 MiB 的 PNG、JPEG、GIF 或 WebP 图片。')
              choose(f)
              rename(f.name.replace(/\.[^.]+$/, '').slice(0, 24))
            }}
          />
        </label>
        {url && (
          <img
            className={s.preview}
            src={url}
            alt="本地预览"
            onError={() => fail('图片无法读取')}
            onLoad={(e) => {
              if (e.currentTarget.naturalWidth * e.currentTarget.naturalHeight > 16000000)
                fail('图片超过 1600 万像素')
            }}
          />
        )}
        {(error || failure) && (
          <p role="alert" className="danger-text">
            {error || failure?.message}
          </p>
        )}
        <label className="field">
          图片名称
          <input maxLength={24} value={name} disabled={busy} onChange={(e) => rename(e.target.value)} />
        </label>
        {name && !validName && (
          <p className="warn-text">名称限 1 至 24 个文字、数字、字母、下划线或短横线。</p>
        )}
        <label className="field">
          存入范围
          <select value={destination} disabled={busy} onChange={(e) => target(e.target.value)}>
            {!guard.valid && (
              <option value={destination} disabled>
                原目标已不可用，请重新选择
              </option>
            )}
            <option value="shared">共享 · 所有群可见</option>
            {!group && <option value="0">主人私聊</option>}
            {groups
              .filter((g) => !group || g.id === group)
              .map((g) => (
                <option key={g.id} value={g.id}>
                  {g.name} · {g.id}
                </option>
              ))}
          </select>
        </label>
      </div>
    </Modal>
  )
}
