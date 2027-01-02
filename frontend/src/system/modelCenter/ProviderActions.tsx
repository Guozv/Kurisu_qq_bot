import { useState } from 'react'
import { Link } from 'react-router-dom'
import { RefreshCw, TestTube2 } from 'lucide-react'
import { useQueryClient } from '@tanstack/react-query'
import { Modal } from '../../ui'
import { job, useWritable } from '../../api'
import { useAction, workspace } from '../common'
import { canManage, capability, qoderCaps, type Snapshot, type Provider } from './snapshot'
import css from './editor.module.css'

function probeAllowed(data: Snapshot, provider: Provider) {
  const limits = qoderCaps(data)
  return provider.id !== 'qoder_cn' || ((limits.daily ?? 0) > 0 && (limits.hourly ?? 0) > 0)
}

function Probe({ provider: p, close }: { provider: Provider; close: () => void }) {
  const action = useAction()
  const cache = useQueryClient()
  const [typed, manual] = useState(false)
  const [id, select] = useState('')
  const [kind, set] = useState('text')
  const [result, show] = useState<{ verified: boolean; message: string }>()
  const model = id.trim()
  const valid = typed
    ? /^[A-Za-z0-9][A-Za-z0-9._:-]*(?:\/[A-Za-z0-9][A-Za-z0-9._:-]*)*$/.test(model) &&
      !model.includes('..') &&
      !model.includes(':/')
    : p.models.some((m) => m.id === model)
  async function run() {
    if (!valid || action.disabled) return
    const label = p.name + ' · ' + model + ' · ' + capability(kind)
    if (!window.confirm('向 ' + label + ' 发送固定测试样例？可能消耗额度或产生费用。')) return
    const receipt = await action.run(
      () =>
        job('ui.model.probe', { provider: p.id, model, capability: kind }, { confirm: { reviewed: true } }),
      '',
    )
    if (receipt) {
      show({ verified: receipt.data?.verified === true, message: receipt.message || '' })
    } else {
      show(undefined)
      await cache.invalidateQueries({
        predicate: ({ queryKey: [key] }) => typeof key === 'string' && key.startsWith(workspace + 'models?'),
      })
    }
  }
  return (
    <Modal
      title={'检测能力 · ' + p.name}
      onClose={() => {
        if (!action.busy) close()
      }}
    >
      <form
        className="stack"
        onSubmit={(e) => {
          e.preventDefault()
          run()
        }}
      >
        <p className="notice">仅发送固定测试样例，不读取对话或文件。检测可能消耗额度或产生费用。</p>
        <fieldset className={css.fields} disabled={action.disabled} onChange={() => show(undefined)}>
          <div className="stack">
            {(p.id === 'qwen' || p.id === 'deepseek') && (
              <label className="row">
                <input
                  type="checkbox"
                  checked={typed}
                  onChange={(e) => {
                    manual(e.target.checked)
                    select('')
                  }}
                />
                手动输入型号 ID
              </label>
            )}
            {typed ? (
              <label className="field">
                型号 ID
                <input
                  required
                  maxLength={128}
                  value={id}
                  onChange={(e) => select(e.target.value)}
                  placeholder="输入服务端型号 ID"
                />
              </label>
            ) : (
              <label className="field">
                检测型号
                <select aria-label="检测型号" required value={id} onChange={(e) => select(e.target.value)}>
                  <option value="">选择型号</option>
                  {p.models.map((m) => (
                    <option key={m.id} value={m.id}>
                      {m.name && m.name !== m.id ? m.name + ' · ' + m.id : m.id}
                    </option>
                  ))}
                </select>
              </label>
            )}
            {typed && id && !valid && <p className="small warn-text">请填写有效的型号 ID。</p>}
            <label className="field">
              检测能力
              <select aria-label="检测能力" value={kind} onChange={(e) => set(e.target.value)}>
                {['text', 'vision', 'tools', 'json']
                  .filter((k) => k !== 'tools' || p.id !== 'qwen')
                  .map((k) => (
                    <option key={k} value={k}>
                      {capability(k)}
                    </option>
                  ))}
              </select>
            </label>
            <button className="primary" disabled={!valid}>
              {action.busy ? '检测中…' : '开始检测'}
            </button>
          </div>
        </fieldset>
        {result && (
          <p role="status" className={result.verified ? 'success-text' : 'warn-text'}>
            {result.verified ? '能力已验证' : '能力未通过验证'}
            {result.message && ' · ' + result.message}
          </p>
        )}
      </form>
    </Modal>
  )
}

export function ProviderActions({ data, provider: p }: { data: Snapshot; provider: Provider }) {
  const [probe, open] = useState(false)
  const action = useAction()
  const writable = useWritable('system')
  if (!writable || !canManage(data) || !['gpt', 'deepseek', 'qwen', 'qoder_cn'].includes(p.id)) return null
  const eligible = probeAllowed(data, p)
  return (
    <div className="row">
      <button
        disabled={action.disabled}
        onClick={() => action.execute('ui.model.refresh', { provider: p.id }, undefined, '目录已更新')}
      >
        <RefreshCw size={14} />
        刷新目录
      </button>
      {eligible ? (
        (p.models.length > 0 || p.id === 'deepseek' || p.id === 'qwen') && (
          <button disabled={action.disabled} onClick={() => open(true)}>
            <TestTube2 size={14} />
            检测能力
          </button>
        )
      ) : (
        <Link to="/system/models/usage" className="small">
          检测前请先设置限额
        </Link>
      )}
      {probe && eligible && <Probe provider={p} close={() => open(false)} />}
    </div>
  )
}

type QoderValues = { revision: string; daily: number | null; hourly: number | null }
function QoderForm({ data, close }: { data: QoderValues; close: () => void }) {
  const action = useAction()
  const [initial] = useState(data)
  const caps = initial
  const [daily, setDaily] = useState(String(caps.daily ?? ''))
  const [hourly, setHourly] = useState(String(caps.hourly ?? ''))
  const stale = initial.revision !== data.revision
  const conflict = daily !== '' && hourly !== '' && Number(hourly) > Number(daily)
  const disabled = action.disabled || stale || conflict || !daily || !hourly
  return (
    <Modal
      title="Qoder CN 调用限额"
      onClose={() => {
        if (!action.busy) close()
      }}
    >
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault()
          if (disabled) return
          if (
            await action.execute(
              'ui.model.qoder_limits',
              { revision: initial.revision, daily: Number(daily), hourly: Number(hourly) },
              '将 Qoder CN 调用上限设为每日 ' + daily + ' 次、每小时 ' + hourly + ' 次？',
              '调用限额已保存',
            )
          )
            close()
        }}
      >
        <p className="notice">按调用次数限制，每项最多 10,000 次。任一上限设为 0 会停止调用和检测。</p>
        <div className={css.pair}>
          <label className="field">
            每日上限（次）
            <input
              type="number"
              min={0}
              max={10000}
              required
              disabled={action.disabled}
              value={daily}
              onChange={(e) => setDaily(e.target.value)}
            />
          </label>
          <label className="field">
            每小时上限（次）
            <input
              type="number"
              min={0}
              max={10000}
              required
              disabled={action.disabled}
              value={hourly}
              onChange={(e) => setHourly(e.target.value)}
            />
          </label>
        </div>
        {conflict && (
          <p role="alert" className="warn-text">
            每小时上限不能超过每日上限。
          </p>
        )}
        {stale && (
          <p role="alert" className="warn-text">
            配置已变化，请关闭后重新打开核对。
          </p>
        )}
        <button className="primary" disabled={disabled}>
          保存限额
        </button>
      </form>
    </Modal>
  )
}

export function QoderLimits({ data, current }: { data: Snapshot; current?: QoderValues }) {
  const [open, show] = useState(false)
  const writable = useWritable('system')
  const { daily, hourly } = current || qoderCaps(data)
  if (!writable || !canManage(data) || daily === undefined || hourly === undefined) return null
  return (
    <>
      <button onClick={() => show(true)}>设置 Qoder CN 限额</button>
      {open && (
        <QoderForm
          data={{ daily, hourly, revision: current?.revision || data.revision }}
          close={() => show(false)}
        />
      )}
    </>
  )
}
