import { useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { Empty, Modal, Switch } from '../ui'
import {
  actions,
  External,
  Field,
  id,
  Line,
  local,
  type Row,
  selection,
  stamp,
  State,
  Text,
  useAction,
  useNonce,
  type Versioned,
  View,
} from './common'
import { Rule, sourceLabel, Sources, wallTime, timeField } from './rules'
import css from './agent.module.css'

type Goal = Versioned & Row
type EditorProps = { goal?: Goal; onClose: () => void }
export function GoalEditor(props: EditorProps) {
  return (
    <Modal title={props.goal ? '修改长期目标' : '新建长期目标'} onClose={props.onClose} wide>
      <View path="goals">{(options) => <Editor {...props} options={options} />}</View>
    </Modal>
  )
}
function Editor({ goal, onClose, options }: EditorProps & { options: Row }) {
  const s = goal?.spec || {}
  const [now] = useState(() => Date.now() / 1000)
  const needsStart = goal && s.starts < now - 86400
  const missingLinks = s.links?.some(
    (v: Versioned) =>
      !options.links.some((link: Versioned) => link.id === v.id && link.version === v.version),
  )
  const a = useAction()
  const nonce = useNonce()
  const nav = useNavigate()
  const fromList = useLocation().state?.fromList
  const [sources, set] = useState<Row[]>(s.sources || [{ kind: 'web', target: '' }])
  const [review, setReview] = useState<Row>()
  const preview = async (fd: FormData) => {
    const spec = {
      sources,
      objective: fd.get('objective'),
      condition: fd.get('condition'),
      starts: timeField(fd, 'starts', s.starts),
      ends: timeField(fd, 'ends', s.ends),
      normal_minutes: Number(fd.get('normal')),
      fast_minutes: Number(fd.get('fast')),
      links: fd.getAll('link').map((i) => selection(options.links[Number(i)])),
    }
    const data = await a.send('goals/preview', { spec }, { refresh: false })
    if (data) setReview({ spec, data })
  }
  const save = async () => {
    if (!review) return
    const payload = { spec: review.spec, ...(goal ? selection(goal) : {}) }
    const result = await a.send(
      'goals/save',
      { ...payload, request_id: nonce(payload) },
      { ask: goal ? '修改后将停止旧版本并清除旧草稿，需要重新确认。继续？' : undefined },
    )
    if (result) {
      onClose()
      nav('/agent/goals/' + id(result.id), goal ? { replace: true, state: { fromList } } : {})
    }
  }
  return (
    <>
      {!options.enabled && <p className="warn-text">长期目标已关闭，请先在目标列表启用。</p>}
      <div hidden={!!review}>
        <form
          onSubmit={(e) => {
            e.preventDefault()
            void preview(new FormData(e.currentTarget))
          }}
        >
          <fieldset disabled={a.busy} className={css.form}>
            <Field title="原始目标">
              <textarea required maxLength={1000} name="objective" defaultValue={s.objective} />
            </Field>
            <Field title="完成条件">
              <input
                required
                maxLength={1000}
                name="condition"
                defaultValue={s.condition || '持续跟进至目标到期'}
              />
            </Field>
            <div className={css.grid}>
              <Field title="开始时间（北京）">
                <input
                  name="starts"
                  type="datetime-local"
                  required
                  step="any"
                  defaultValue={s.starts ? wallTime(s.starts) : local(now)}
                />
              </Field>
              <Field title="结束时间（北京）">
                <input
                  name="ends"
                  type="datetime-local"
                  required
                  step="any"
                  defaultValue={s.ends ? wallTime(s.ends) : local(now + 30 * 86400)}
                />
              </Field>
              <Field title="常规间隔（分钟）">
                <input
                  name="normal"
                  type="number"
                  min={15}
                  max={1440}
                  required
                  defaultValue={s.normal_minutes || 360}
                />
              </Field>
              <Field title="临近截止间隔（分钟）">
                <input
                  name="fast"
                  type="number"
                  min={15}
                  max={1440}
                  required
                  defaultValue={s.fast_minutes || 60}
                />
              </Field>
            </div>
            {needsStart && (
              <p className="warn-text">原开始时间已超过一天，保存新版本前请重新选择开始时间。</p>
            )}
            {missingLinks && <p className="warn-text">部分关联任务的原版本已失效，请重新核对关联范围。</p>}
            <Sources value={sources} onChange={set} options={options} goal />
            {!!options.links.length && (
              <details>
                <summary>关联已有任务 · 仅读取所选版本</summary>
                <div className={css.checks}>
                  {options.links.map((link: Versioned & Row, i: number) => (
                    <label key={link.id + ':' + link.version}>
                      <input
                        type="checkbox"
                        name="link"
                        value={i}
                        defaultChecked={s.links?.some(
                          (v: Versioned) => v.id === link.id && v.version === link.version,
                        )}
                      />
                      {link.title} · 版本 {link.version}
                    </label>
                  ))}
                </div>
              </details>
            )}
            <button className="primary" disabled={a.disabled || !options.enabled || !sources.length}>
              预览规则
            </button>
          </fieldset>
        </form>
      </div>
      {review && (
        <div className="stack">
          <Rule data={review.data} options={options} />
          <div className="row">
            <button disabled={a.busy} onClick={() => setReview(undefined)}>
              返回修改
            </button>
            <button disabled={a.disabled || !options.enabled} className="primary" onClick={save}>
              保存并待确认
            </button>
          </div>
        </div>
      )}
    </>
  )
}

const statuses: Record<string, string> = {
  verified: '已核验',
  conflict: '存在分歧',
  unclear: '待核实',
  cancelled: '已取消',
  historical: '历史证据',
}
function Events({ g, enabled }: { g: Goal; enabled: boolean }) {
  const a = useAction()
  const blocked = a.disabled || !enabled || !['queued', 'running'].includes(g.state)
  return (
    <section className="panel stack">
      <h2>事件与私人 DDL 草稿</h2>
      {g.drafts.map((draft: Row) => {
        const due = (draft.old_due ? stamp(draft.old_due) + ' → ' : '') + stamp(draft.due)
        const change = (action: string) =>
          a.send(
            'goals/decide',
            { ...selection(g), draft_id: draft.id, action },
            {
              ask:
                (action === 'confirm' ? '确认写入私人 DDL' : '忽略提醒草稿') +
                '「' +
                draft.title +
                '」 · ' +
                due +
                '？',
            },
          )
        return (
          <Line key={draft.id} title={<External url={draft.url}>{draft.title}</External>} detail={due}>
            <button disabled={blocked} onClick={() => change('confirm')} className="primary">
              {draft.action === 'edit' ? '确认修改' : '确认新增'}
            </button>
            <button disabled={blocked} onClick={() => change('ignore')}>
              忽略
            </button>
          </Line>
        )
      })}
      {g.events.map((e: Row) => (
        <div key={e.id}>
          <Line
            title={e.title}
            detail={[
              e.kind,
              e.term,
              e.course,
              e.batch,
              e.scope,
              '版本 ' + e.version,
              '更新 ' + stamp(e.updated),
            ]
              .filter(Boolean)
              .join(' · ')}
          >
            {e.due > 0 && <>截止 {stamp(e.due)}</>}
            <strong>{statuses[e.status] || '待核验'}</strong>
          </Line>
          <details open={e.status === 'conflict'}>
            <summary>查看证据 · {e.evidence.length} 条</summary>
            {e.evidence.map((proof: Row) => (
              <Line
                key={proof.id}
                title={<External url={proof.url}>{proof.title}</External>}
                detail={[
                  statuses[proof.status],
                  proof.at ? stamp(proof.at) : proof.date,
                  proof.due ? '截止 ' + stamp(proof.due) : '',
                ]
                  .filter(Boolean)
                  .join(' · ')}
              >
                {e.status === 'conflict' && proof.status === 'verified' && !!proof.due && (
                  <button
                    disabled={blocked}
                    onClick={() =>
                      a.send(
                        'goals/resolve',
                        { ...selection(g), event_id: e.id, event_version: e.version, evidence_id: proof.id },
                        { ask: '采纳此证据的截止时间 ' + stamp(proof.due) + '？仍需单独确认 DDL。' },
                      )
                    }
                  >
                    采纳此时间
                  </button>
                )}
              </Line>
            ))}
            {e.history.map((h: Row) => (
              <p className="small muted" key={h.version}>
                版本 {h.version} · {statuses[h.status]} · 截止 {stamp(h.due)} · 更新于 {stamp(h.updated)}
              </p>
            ))}
          </details>
        </div>
      ))}
      {!g.events.length && !g.drafts.length && <Empty title="暂无事件或提醒草稿" />}
    </section>
  )
}

function Detail({ g, options, events }: { g: Goal; options: Row; events: boolean }) {
  const a = useAction()
  const [editing, set] = useState<Goal>()
  const [simulation, show] = useState<Row>()
  const base = '/agent/goals/' + id(g.id)
  const allowed =
    (
      {
        awaiting: ['approve', 'edit', 'cancel'],
        queued: ['check', 'pause', 'edit', 'complete', 'cancel'],
        running: ['pause', 'edit', 'complete', 'cancel'],
        paused: ['resume', 'edit', 'complete', 'cancel'],
      } as Record<string, string[]>
    )[g.state] || []
  const nav = useNavigate()
  const location = useLocation()
  const state = location.state?.task,
    fromList = location.state?.fromList
  const stale = state && (state.state !== g.state || state.id !== g.id)
  const control = async (action: string) => {
    if (action === 'edit') return set(g)
    const unknown = action === 'resume' && !!g.unknown
    const ask = unknown
      ? '上次请求结果未知，已人工核对并确认继续？'
      : '确认' + actions[action] + '「' + g.spec.objective + '」？'
    if (
      await a.send(
        'goals/control',
        { ...selection(g), action, confirmed_unknown: unknown },
        { ask, message: action === 'check' ? '已安排立即检查。' : '目标状态已更新。' },
      )
    )
      nav(base, { replace: true, state: { fromList } })
  }
  return (
    <>
      <div className="between">
        {fromList ? <Link to={fromList}>返回任务列表</Link> : <Link to="/agent/goals">返回长期目标</Link>}
        <Link state={location.state} to={events ? base : base + '/events'}>
          {events ? '查看目标详情' : '事件与证据 · ' + g.pending}
        </Link>
      </div>
      {events ? (
        <Events g={g} enabled={options.enabled} />
      ) : (
        <>
          <section className="panel stack">
            <div className="between">
              <h2>目标详情 · 版本 {g.version}</h2>
              <State value={g.state} />
            </div>
            <Rule data={g} options={options} />
            <div>
              下次执行 {stamp(g.next_at)} · 当前约每 {Math.round(g.interval)} 分钟 · 已执行 {g.runs} 次 ·
              发现变化 {g.changes} 项
            </div>
            <p>调整原因 · {g.reason || '等待确认执行范围'}</p>
            {g.progress && <Text>{g.progress}</Text>}
            <div className="row">
              {stale ? (
                <div className="notice">状态已变化，请返回目标列表重新核对。</div>
              ) : (
                allowed
                  .filter((op) => !state || state.actions.includes(op))
                  .map((op) => (
                    <button
                      key={op}
                      disabled={
                        a.disabled ||
                        (!options.enabled && !['pause', 'complete', 'cancel'].includes(op)) ||
                        (op === 'edit' && !!g.unknown)
                      }
                      className={op === 'approve' ? 'primary' : op === 'cancel' ? 'danger' : ''}
                      onClick={() => control(op)}
                    >
                      {op === 'cancel' ? '取消目标' : actions[op]}
                    </button>
                  ))
              )}
              {!!allowed.length && (
                <button
                  disabled={!options.enabled || a.disabled}
                  onClick={async () => show(await a.send('goals/simulate', selection(g), { refresh: false }))}
                >
                  模拟下一轮
                </button>
              )}
            </div>
          </section>
          <section className="panel">
            <h2>巡查计划</h2>
            <Text>{g.next_plan || g.reason}</Text>
            <p className="muted">
              本轮 GPT {g.gpt} / {g.gpt_limit} 次 · 工具 {g.tools} / 20 步 · 重新规划 {g.replans} / 3 次 ·
              已用 {Math.ceil(g.elapsed)} / 1800 秒
            </p>
            {g.sources.map((s: Row, i: number) => (
              <Line
                key={i}
                title={sourceLabel(s, options)}
                detail={s.status + (s.failures ? ' · 连续失败 ' + s.failures + ' 次' : '')}
              />
            ))}
            {g.tasks.map((t: Row, i: number) => (
              <Line key={i} title={t.title} detail={'子任务 · ' + t.status + ' · 更新 ' + stamp(t.updated)}>
                <Link to={base + '/events'}>核对证据</Link>
              </Line>
            ))}
          </section>
          <section className="panel">
            <h2>执行过程</h2>
            {g.history.map((h: Row, i: number) => (
              <Line key={i} title={'第 ' + h.run + ' 轮 · ' + stamp(h.at)} detail={h.detail}>
                {!!h.steps?.length && (
                  <details>
                    <summary>查看执行步骤</summary>
                    <Text>{h.steps.join('\n')}</Text>
                  </details>
                )}
                <span className="small muted">
                  工具 {h.tools} 步 · GPT {h.usage_recorded === 0 ? '未记录' : h.gpt + ' 次'} · 用时{' '}
                  {Math.ceil(h.elapsed)} 秒
                </span>
              </Line>
            ))}
            {!g.history.length && <Empty title="暂无执行记录" />}
          </section>
        </>
      )}
      {editing && <GoalEditor key={editing.id} goal={editing} onClose={() => set(undefined)} />}
      {simulation && (
        <Modal title="模拟下一轮" onClose={() => show(undefined)}>
          {Object.entries({
            tools: '计划调用的工具',
            tasks: '预计新建任务',
            notifications: '可能产生的通知',
          }).map(([k, title]) => (
            <section key={k}>
              <h3>{title}</h3>
              <Text>{simulation[k].join('\n') || '暂无'}</Text>
            </section>
          ))}
          <p>下次巡查 · {stamp(simulation.next_at)}</p>
          <Text>{simulation.reason}</Text>
        </Modal>
      )}
    </>
  )
}

export default function Goals({ gid, events }: { gid: string; events: boolean }) {
  const [creating, set] = useState(false)
  const a = useAction()
  return (
    <View path="goals">
      {(d) =>
        gid ? (
          <View<Goal> path={'goals/' + id(gid)}>
            {(g) => <Detail key={g.id + (events ? '/events' : '')} g={g} options={d} events={events} />}
          </View>
        ) : (
          <>
            <div className="between">
              <div className="row">
                <Switch
                  label="长期目标"
                  checked={d.enabled}
                  disabled={a.disabled}
                  onChange={(enabled) =>
                    a.send(
                      'goals/toggle',
                      { enabled, revision: d.revision },
                      {
                        ask: enabled
                          ? '启用长期目标？'
                          : '关闭后会暂停现有目标，重新启用后需逐个恢复。继续？',
                      },
                    )
                  }
                />
                {d.enabled ? '长期目标已启用' : '长期目标已关闭'}
              </div>
              <button disabled={!d.enabled} onClick={() => set(true)}>
                新建目标
              </button>
            </div>
            <section className="panel">
              {d.goals.map((g: Goal) => (
                <Line
                  key={g.id}
                  title={<Link to={'/agent/goals/' + id(g.id)}>{g.spec.objective}</Link>}
                  detail={
                    '下次 ' +
                    stamp(g.next_at) +
                    ' · 截止 ' +
                    stamp(g.spec.ends) +
                    ' · 已执行 ' +
                    g.runs +
                    ' 次 · 变化 ' +
                    g.changes +
                    ' 项'
                  }
                >
                  <State value={g.state} />
                  <Link to={'/agent/goals/' + id(g.id) + '/events'}>
                    事件与证据{g.pending ? ' · ' + g.pending : ''}
                  </Link>
                </Line>
              ))}
              {!d.goals.length && (
                <Empty title="尚无长期目标" detail="确定完成条件、授权来源和期限后，预览规则再确认启动。" />
              )}
            </section>
            {creating && <GoalEditor onClose={() => set(false)} />}
          </>
        )
      }
    </View>
  )
}
