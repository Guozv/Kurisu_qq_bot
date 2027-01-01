import { useState } from 'react'
import { Modal } from '../ui'
import { useRelay } from './shared'
import type { RelayData } from './types'

type Policy = NonNullable<RelayData['compression']>

function summary(p: Policy) {
  if (!p.enabled) return '已关闭 · 超过 8 MiB 的单图会停止重试'
  const edge = p.max_edge ? '最长边 ' + p.max_edge + ' px' : '按需缩放'
  return '已开启 · 单图最多 ' + p.target_kib / 1024 + ' MiB · ' + edge
}

export function Compression({ settings }: { settings: Policy }) {
  const { writable, pending, act } = useRelay()
  const [editing, edit] = useState<Policy | null>(null)
  const [target, setTarget] = useState('')
  const [edge, setEdge] = useState('')
  const kib = Number(target) * 1024
  const side = Number(edge)
  const stale = editing && settings.rev !== editing.rev
  const valid =
    Number.isInteger(kib) &&
    kib >= 256 &&
    kib <= 8192 &&
    edge !== '' &&
    Number.isInteger(side) &&
    (side === 0 || (side >= 320 && side <= 8192))
  return (
    <section className="panel between">
      <div>
        <h3>图片压缩</h3>
        <p className="muted small">{summary(settings)}</p>
      </div>
      <button
        disabled={!writable || pending}
        onClick={() => {
          edit(settings)
          setTarget(String(settings.target_kib / 1024))
          setEdge(String(settings.max_edge))
        }}
      >
        调整图片大小
      </button>
      {editing && (
        <Modal title="调整图片大小" onClose={() => !pending && edit(null)}>
          <form
            className="stack"
            onSubmit={async (event) => {
              event.preventDefault()
              if (!writable || pending || stale || !valid) return
              if (
                await act('compression', {
                  rev: editing.rev,
                  confirmed: true,
                  settings: { enabled: editing.enabled, target_kib: kib, max_edge: side },
                })
              )
                edit(null)
            }}
          >
            <label>
              <input
                type="checkbox"
                checked={editing.enabled}
                onChange={(e) => {
                  edit({ ...editing, enabled: e.target.checked })
                  if (!e.target.checked && !valid) {
                    setTarget(String(settings.target_kib / 1024))
                    setEdge(String(settings.max_edge))
                  }
                }}
              />
              自动压缩搬运图片
            </label>
            <label>
              单图上限（MiB）
              <input
                type="number"
                min="0.25"
                max="8"
                step="any"
                value={target}
                required
                disabled={!editing.enabled}
                onChange={(e) => setTarget(e.target.value)}
              />
            </label>
            <label>
              最长边（像素）
              <input
                type="number"
                min="0"
                max="8192"
                step="1"
                value={edge}
                required
                disabled={!editing.enabled}
                onChange={(e) => setEdge(e.target.value)}
              />
            </label>
            <p className="muted small">
              单图上限可填 0.25 至 8 MiB。最长边填 0 表示只在超出文件上限时缩放，也可填 320 至
              8192。保持比例，不放大小图。
            </p>
            <p className="muted small">
              仅影响今后采集的素材。服务器临时读取最多 24 MiB
              的原图，达标的图片保持原样。动图无法保留全部帧和时序时会停止处理。已超限的旧图不会重新下载。
            </p>
            {stale && <p role="alert">压缩设置已变化，请重新打开。</p>}
            {!valid && <p role="alert">请检查数值范围，大小需能换算成整 KiB。</p>}
            <div className="row">
              <button type="submit" className="primary" disabled={!writable || pending || !!stale || !valid}>
                保存压缩设置
              </button>
              <button type="button" disabled={pending} onClick={() => edit(null)}>
                取消
              </button>
            </div>
          </form>
        </Modal>
      )}
    </section>
  )
}
