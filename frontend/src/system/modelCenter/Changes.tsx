import { useLayoutEffect, useRef, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { History } from 'lucide-react'
import { job, post, useWritable } from '../../api'
import { Modal } from '../../ui'
import { stamp, useAction, workspace } from '../common'
import { canManage, type Snapshot, type Task } from './snapshot'
import { PolicyEditor, type Draft, type EditableTask } from './PolicyEditor'
import css from './editor.module.css'

type Payload = ({ restore: number } | Draft) & { revision: string }
type Preview = {
  summary: string
  affected: number
  changes: { name: string; before: string; after: string }[]
  warnings: string[]
}
function ChangePreview({ view }: { view: Preview }) {
  return (
    <div className="stack">
      <div className="between">
        <h3>{view.summary}</h3>
        <span>影响 {view.affected} 项</span>
      </div>
      {view.warnings.map((w, i) => (
        <p key={i} className="warn-text">
          {w}
        </p>
      ))}
      {view.changes.map((c, i) => (
        <section key={i} className={css.diff}>
          <h3>{c.name}</h3>
          <dl>
            <dt>当前</dt>
            <dd>{c.before}</dd>
            <dt>变更后</dt>
            <dd>{c.after}</dd>
          </dl>
        </section>
      ))}
    </div>
  )
}
function ChangeDialog({ data, task, close }: { data: Snapshot; task?: EditableTask; close: () => void }) {
  const [snapshot] = useState(data)
  const [initial] = useState(task)
  const action = useAction()
  const cache = useQueryClient()
  const refresh = () =>
    cache.invalidateQueries({
      predicate: ({ queryKey: [key] }) => typeof key === 'string' && key.startsWith(workspace + 'models?'),
    })
  const preview = useMutation({
    mutationFn: async (draft: Draft | { restore: number }) => {
      const payload: Payload = { ...draft, revision: snapshot.revision }
      const view = await post<Preview>(workspace + 'models/preview', payload)
      return { payload, view }
    },
    onError: refresh,
  })
  const stale = snapshot.revision !== data.revision
  const busy = preview.isPending || action.busy
  const locked = stale || busy || action.disabled
  const review = preview.data
  const top = useRef<HTMLDivElement>(null)
  // Keep warnings and the scope count in view after moving up from a long form.
  useLayoutEffect(() => {
    top.current?.scrollIntoView?.({ block: 'start' })
  }, [review, stale])
  async function save() {
    if (locked || !review) return
    const result = await action.run(
      () => job('ui.model.apply', review.payload, { confirm: { reviewed: true } }),
      '模型路由已更新',
    )
    if (result) close()
    else {
      preview.reset()
      await refresh()
    }
  }
  return (
    <Modal
      wide
      title={review ? '确认模型变更' : initial ? '配置路由 · ' + initial.name : '模型变更记录'}
      onClose={() => {
        if (!busy) close()
      }}
      footer={
        review ? (
          <>
            <button disabled={busy} onClick={() => preview.reset()}>
              返回
            </button>
            <button className="primary" disabled={locked || !review.view.affected} onClick={save}>
              {action.busy ? '提交中…' : '确认应用'}
            </button>
          </>
        ) : null
      }
    >
      <div className="stack" ref={top}>
        {stale && (
          <p className="warn-text" role="alert">
            配置已变化，请关闭后重新打开核对。
          </p>
        )}
        <div hidden={!!review}>
          <fieldset disabled={locked} className={css.fields}>
            {initial ? (
              <PolicyEditor task={initial} data={snapshot} preview={preview.mutate} />
            ) : (
              snapshot.history?.map((row) => (
                <div key={row.revision} className="field-row">
                  <div className={css.entry}>
                    <h3>{row.summary}</h3>
                    <p className="small muted">
                      版本 {row.revision} · {stamp(row.at)}
                    </p>
                  </div>
                  {row.revertible && (
                    <button onClick={() => preview.mutate({ restore: row.revision })}>预览回退</button>
                  )}
                </div>
              ))
            )}
          </fieldset>
        </div>
        {preview.isPending && <p role="status">正在读取变更预览…</p>}
        {preview.error && (
          <p role="alert" className="danger-text">
            {preview.error.message}
          </p>
        )}
        {review && <ChangePreview view={review.view} />}
      </div>
    </Modal>
  )
}

function isEditable(task: Task): task is EditableTask {
  return !!(
    task.editable &&
    task.options?.length &&
    task.policy &&
    task.fallback_modes?.length &&
    task.writable_module
  )
}

// The detail drawer and the editor are sibling dialogs so Escape closes only the top one.
export function useRouteEditor(task: Task | undefined, data: Snapshot) {
  const [editing, set] = useState<EditableTask>()
  const system = useWritable('system')
  const module = useWritable((editing || task)?.writable_module || 'system')
  if (!canManage(data) || !system || !module) return {}
  return {
    button: task && isEditable(task) && (
      <button className="primary" onClick={() => set(task)}>
        配置路由
      </button>
    ),
    dialog: editing && <ChangeDialog task={editing} data={data} close={() => set(undefined)} />,
  }
}

export function HistoryButton({ data }: { data: Snapshot }) {
  const [open, set] = useState(false)
  if (!canManage(data) || !data.history?.length) return null
  return (
    <>
      <button className="quiet" onClick={() => set(true)}>
        <History size={15} />
        变更记录
      </button>
      {open && <ChangeDialog data={data} close={() => set(false)} />}
    </>
  )
}
