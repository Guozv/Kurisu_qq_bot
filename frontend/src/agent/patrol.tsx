import { useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { Empty, Modal, useNotify } from '../ui'
import {
  actions,
  Choices,
  Delivery,
  External,
  Field,
  id,
  Line,
  local,
  Nav,
  type Row,
  selection,
  stamp,
  State,
  Text,
  useAction,
  useNonce,
  type Versioned,
  View,
  words,
} from './common'
import { modes, Rule, Schedule, scheduleFields, Sources } from './rules'
import css from './agent.module.css'

type PatrolJob = Versioned & Row
type Props = { initial?: Row; task?: PatrolJob; onClose: () => void }
function Evidence({
  result,
  follow,
  watch,
}: {
  result: Row
  follow?: (url: string) => void
  watch?: (s: Row) => void
}) {
  return (
    <div className="stack">
      {result.decision && <h3>{result.decision}</h3>}
      <Text>{result.answer}</Text>
      {result.detail && <Text>{result.detail}</Text>}
      {!!result.skipped?.length && (
        <details>
          <summary>过滤原因 · {result.skipped.length} 项</summary>
          {result.skipped.map((s: Row, i: number) => (
            <Line key={i} title={s.title || s.source} detail={s.reason} />
          ))}
        </details>
      )}
      {result.sources
        ?.filter((s: Row) => /^https?:\/\//i.test(s.url || ''))
        .map((s: Row, i: number) => (
          <Line
            key={i}
            title={<External url={s.url}>{s.title || s.url}</External>}
            detail={'发布 ' + (s.published || '未标注') + ' · 核验 ' + (s.checked || '本次查询')}
          >
            {follow && <button onClick={() => follow(s.url)}>追问这篇</button>}
            {watch && <button onClick={() => watch(s)}>转为巡查</button>}
          </Line>
        ))}
    </div>
  )
}

export function PatrolEditor(props: Props) {
  return (
    <Modal title={props.task ? '修改巡查' : '新建巡查与定时任务'} onClose={props.onClose} wide>
      <View path="patrol">{(options) => <Editor {...props} options={options} />}</View>
    </Modal>
  )
}
function Editor({ task, initial = task?.spec || {}, onClose, options }: Props & { options: Row }) {
  const a = useAction()
  const nonce = useNonce()
  const nav = useNavigate()
  const fromList = useLocation().state?.fromList
  const notify = useNotify()
  const [sources, set] = useState<Row[]>(initial.sources || [{ kind: 'web', target: '' }])
  const [mode, setMode] = useState(initial.mode || 'watch')
  const [keepTemplate, setKeepTemplate] = useState(Boolean(initial.template))
  const [review, show] = useState<Row>()
  const [trial, inspect] = useState<Row>()
  const preview = async (fd: FormData, test: boolean) => {
    const schedule = scheduleFields(fd, initial.schedule)
    const spec = {
      ...(keepTemplate ? { template: initial.template } : {}),
      mode,
      title: String(fd.get('title')).trim(),
      condition: String(fd.get('condition') || '').trim(),
      immediate: fd.has('immediate'),
      schedule,
      sources: mode === 'remind' ? [] : sources,
    }
    if (
      (fd.get('cadence') === 'weekly' && !schedule.weekdays.length) ||
      (fd.get('cadence') === 'monthly' && !schedule.monthdays.length)
    )
      return notify('请至少选择一个执行日。', 'error')
    if (new Set(schedule.times).size !== schedule.times.length) return notify('请移除重复的时刻。', 'error')
    if (mode === 'watch' && schedule.once) return notify('单次执行请使用定时报告。', 'error')
    inspect(undefined)
    const result = await a.send(
      test ? 'patrol/trial' : 'patrol/preview',
      { spec },
      {
        refresh: false,
        ask: test
          ? '确认读取已选来源并试运行？可能使用模型额度，教务成绩和学分仅展示课程名。不会发送 QQ。'
          : undefined,
      },
    )
    if (result) (test ? inspect : show)(result)
  }
  const save = async () => {
    if (!review) return
    const payload = { spec: review.spec, ...(task ? selection(task) : {}) }
    const result = await a.send(
      'patrol/save',
      { ...payload, request_id: nonce(payload) },
      {
        ask: task
          ? '停止旧版本并保存新规则？'
          : review.spec.schedule.once
            ? '保存后按指定时间执行一次，确认预约？'
            : undefined,
      },
    )
    if (result) {
      onClose()
      nav('/agent/patrol/job/' + id(result.id), task ? { replace: true, state: { fromList } } : {})
    }
  }
  return (
    <>
      <div hidden={!!review}>
        <form
          onSubmit={(e) => {
            e.preventDefault()
            const test = (e.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'trial'
            void preview(new FormData(e.currentTarget), test)
          }}
        >
          <fieldset disabled={a.busy} className={css.form}>
            {initial.template && (
              <label className={css.checks}>
                <input
                  type="checkbox"
                  checked={keepTemplate}
                  onChange={(e) => setKeepTemplate(e.target.checked)}
                />
                保留专用巡查模板。修改模板规则前请取消勾选，改为普通巡查。
              </label>
            )}
            <Field title="任务类型">
              <select value={mode} onChange={(e) => setMode(e.target.value)}>
                <Choices choices={modes} />
              </select>
            </Field>
            <Field title="任务目标或提醒内容">
              <textarea name="title" required maxLength={800} defaultValue={initial.title} />
            </Field>
            {mode !== 'remind' && (
              <>
                <Field title="关注条件（可选）">
                  <input name="condition" maxLength={350} defaultValue={initial.condition} />
                </Field>
                <Sources value={sources} onChange={set} options={options} />
                {mode === 'watch' && (
                  <div className={css.checks}>
                    <label>
                      <input type="checkbox" name="immediate" defaultChecked={initial.immediate} />
                      变化时立即私聊，包括夜间
                    </label>
                  </div>
                )}
              </>
            )}
            <Schedule initial={initial.schedule || {}} mode={mode} />
            <div className="row">
              <button className="primary" disabled={a.disabled || (mode !== 'remind' && !sources.length)}>
                预览规则
              </button>
              {mode !== 'remind' && (
                <button value="trial" disabled={a.disabled || !sources.length}>
                  试运行
                </button>
              )}
              {a.busy && <span role="status">正在核对规则与来源…</span>}
            </div>
            {trial && <Evidence result={trial} />}
          </fieldset>
        </form>
      </div>
      {review && (
        <div className="stack">
          <h2>{review.spec.title}</h2>
          <Rule data={review} options={options} />
          <div className="row">
            <button disabled={a.busy} onClick={() => show(undefined)}>
              返回修改
            </button>
            <button className="primary" disabled={a.disabled} onClick={save}>
              {task ? '保存新版本' : review.spec.schedule.once ? '预约执行' : '保存并待确认'}
            </button>
          </div>
        </div>
      )}
    </>
  )
}

function Query() {
  const a = useAction()
  const [question, set] = useState('')
  const [urls, targets] = useState('')
  const [result, show] = useState<Row>()
  const [draft, edit] = useState<Row>()
  return (
    <section className="panel stack">
      <h2>联网查询</h2>
      <Field title="公开问题">
        <textarea
          maxLength={1000}
          placeholder="想了解什么？"
          value={question}
          onChange={(e) => set(e.target.value)}
        />
      </Field>
      <Field title="指定公开网址（可选，每行一条）">
        <textarea value={urls} onChange={(e) => targets(e.target.value)} placeholder="https://" />
      </Field>
      <div className="row">
        <button
          className="primary"
          disabled={a.disabled || (!question.trim() && !urls.trim())}
          onClick={async () => {
            const data = await a.send(
              'patrol/query',
              { question: question.trim() || '阅读并概括指定的原文', urls: words(urls) },
              { refresh: false, ask: '确认仅包含公开信息并允许联网核验？将使用模型请求额度。' },
            )
            if (data) show(data)
          }}
        >
          {a.busy ? '核验来源中…' : '查询网页'}
        </button>
        <Link to="/accounts/sites">管理网站与账号</Link>
      </div>
      {result && (
        <Evidence
          result={result}
          follow={(url) => {
            targets(url)
            set('')
          }}
          watch={(s) =>
            edit({ title: s.title || question, mode: 'watch', sources: [{ kind: 'web', target: s.url }] })
          }
        />
      )}
      {draft && <PatrolEditor initial={draft} onClose={() => edit(undefined)} />}
    </section>
  )
}

function History({ jobs, notices = false }: { jobs: PatrolJob[]; notices?: boolean }) {
  const rows = jobs
    .flatMap((job) => job.history.map((h: Row) => ({ ...h, job })))
    .filter((row) => !notices || row.delivery)
    .sort((a, b) => b.at - a.at)
  return (
    <section className="panel">
      <h2>{notices ? '巡查通知' : '执行记录'}</h2>
      {rows.map((r, i) => (
        <div key={i}>
          <Line
            title={<Link to={'/agent/patrol/job/' + id(r.job.id)}>{r.job.title}</Link>}
            detail={[stamp(r.at), r.status, r.detail, r.delivery].filter(Boolean).join(' · ')}
          >
            {r.delivery_id && <Delivery item={r} />}
          </Line>
          {r.summary && (
            <details>
              <summary>查看本次结果</summary>
              <Text>{r.summary}</Text>
            </details>
          )}
        </div>
      ))}
      {!rows.length && <Empty title={notices ? '暂无通知' : '暂无执行记录'} />}
    </section>
  )
}
function Calendar({ jobs }: { jobs: PatrolJob[] }) {
  const now = Date.now() / 1000
  const days = Array.from({ length: 7 }, (_, i) => local(now + i * 86400).slice(0, 10))
  const events = jobs
    .filter((t) => ['queued', 'running'].includes(t.state))
    .flatMap((t) =>
      (t.times?.length ? t.times : t.next_at ? [t.next_at] : []).map((at: number) => ({
        t,
        at,
        day: local(at).slice(0, 10),
      })),
    )
    .sort((a, b) => a.at - b.at)
  const [selected, set] = useState(events.find((e) => days.includes(e.day))?.day || days[0])
  const rows = events.filter((e) => e.day === selected)
  return (
    <section className="panel stack">
      <span className="muted">未来七天 · 每项巡查最多预览接下来的五次执行。</span>
      <div className={css.days}>
        {days.map((day, i) => (
          <button key={day} aria-pressed={selected === day} onClick={() => set(day)}>
            {i ? '周' + '日一二三四五六'[new Date(day).getUTCDay()] : '今天'}
            <strong>{day.slice(8)}</strong>
            {events.filter((e) => e.day === day).length} 次
          </button>
        ))}
      </div>
      {rows.map(({ t, at }, i) => (
        <Line
          key={i}
          title={
            <Link to={'/agent/patrol/job/' + id(t.id)}>
              {stamp(at).slice(-5)}　{t.title}
            </Link>
          }
          detail={modes[t.spec.mode]}
        />
      ))}
      {!rows.length && <Empty title="当天没有预览范围内的安排" />}
    </section>
  )
}

function Detail({ task: t, options }: { task: PatrolJob; options: Row }) {
  const a = useAction()
  const [editing, set] = useState<PatrolJob>()
  const [result, show] = useState<Row>()
  const { state: routeState } = useLocation()
  const state = routeState?.task,
    fromList = routeState?.fromList
  const stale = state && (state.id !== t.id || state.version !== t.version || state.state !== t.state)
  const allowed = (
    {
      awaiting: ['approve'],
      queued: t.spec.schedule.once ? ['pause'] : ['run_now', 'pause'],
      running: ['pause'],
      paused: ['resume'],
      failed: ['retry'],
    } as Record<string, string[]>
  )[t.state]
  const nav = useNavigate()
  const control = async (action: string) => {
    if (
      await a.send(
        'jobs/' + id(t.id),
        { version: t.version, action },
        { ask: '确认' + actions[action] + '「' + t.title + '」？\n' + t.description },
      )
    )
      nav('/agent/patrol/job/' + id(t.id), { replace: true, state: { fromList } })
  }
  const check = async (simulate: boolean) => {
    const result = await a.send(
      simulate ? 'patrol/simulate' : 'patrol/trial',
      simulate ? selection(t) : { spec: t.spec },
      {
        refresh: false,
        ask: '确认读取已授权的来源？可能使用模型额度，成绩和学分仅展示课程名。不会发送 QQ 或更新巡查基线。',
      },
    )
    if (result) show(result)
  }
  return (
    <>
      {fromList && <Link to={fromList}>返回任务列表</Link>}
      <section className="panel stack">
        <div className="between">
          <h2>
            {t.title} · 版本 {t.version}
          </h2>
          <State value={t.state} />
        </div>
        <Rule data={t} options={options} />
        {t.stats.map((s: Row, i: number) => (
          <Line
            key={i}
            title={s.name}
            detail={
              s.state + ' · ' + s.items + ' 项 · 变化 ' + s.changes + ' 项 · 待处理 ' + s.pending + ' 项'
            }
          />
        ))}
        {stale ? (
          <div className="notice">巡查状态已变化，请返回列表重新核对。</div>
        ) : (
          allowed && (
            <div className="row">
              {[...allowed, 'edit', 'cancel']
                .filter((op) => !state || state.actions.includes(op === 'run_now' ? 'check' : op))
                .map((op) => (
                  <button
                    key={op}
                    disabled={a.disabled}
                    className={op === 'approve' ? 'primary' : op === 'cancel' ? 'danger' : ''}
                    onClick={() => (op === 'edit' ? set(t) : control(op))}
                  >
                    {actions[op]}
                  </button>
                ))}
              <button disabled={a.disabled} onClick={() => check(false)}>
                检查来源
              </button>
              {t.state === 'queued' && options.simulation && (
                <button disabled={a.disabled} onClick={() => check(true)}>
                  模拟本轮巡查
                </button>
              )}
              {a.busy && <span role="status">处理中…</span>}
            </div>
          )
        )}
      </section>
      <History jobs={[t]} />
      {editing && <PatrolEditor key={editing.id} task={editing} onClose={() => set(undefined)} />}
      {result && (
        <Modal title="来源核验" onClose={() => show(undefined)}>
          <Evidence result={result} />
        </Modal>
      )}
    </>
  )
}
export function Notifications() {
  return (
    <View path="patrol">
      {(data) => (
        <>
          <History jobs={data.jobs} notices />
          <DeliveryStatus />
        </>
      )}
    </View>
  )
}
export default function Patrol({ part, item }: { part: string; item: string }) {
  const a = useAction()
  const [text, set] = useState('')
  const [draft, edit] = useState<Row>()
  const selected = part === 'job' ? item : ''
  return (
    <>
      <Nav
        base="patrol"
        current={selected ? 'list' : part || 'list'}
        items={{
          list: '巡查任务',
          calendar: '定时日历',
          history: '执行记录',
          query: '联网查询',
        }}
      />
      {part === 'query' ? (
        <Query />
      ) : (
        <View path="patrol">
          {(data) => {
            const jobs: PatrolJob[] = data.jobs,
              task = jobs.find((t) => t.id === selected)
            if (selected)
              return task ? (
                <Detail key={task.id} task={task} options={data} />
              ) : (
                <Empty title="找不到这条巡查" />
              )
            if (part === 'history') return <History jobs={jobs} />
            return (
              <>
                <div className="toolbar">
                  <input
                    className={css.wideText}
                    aria-label="一句话创建巡查"
                    value={text}
                    onChange={(e) => set(e.target.value)}
                    maxLength={800}
                    placeholder="例如，每天 9 点检查选课通知，有变化时提醒我"
                  />
                  <button
                    disabled={a.disabled || !text.trim()}
                    onClick={async () => {
                      const data = await a.send(
                        'patrol/preview',
                        { text: text.trim() },
                        {
                          refresh: false,
                          ask: '允许助手根据这段描述生成规则？可能使用模型额度，保存前不会执行。',
                        },
                      )
                      if (data) edit(data.spec)
                    }}
                  >
                    {a.busy ? '拟定中…' : '生成规则'}
                  </button>
                  <button
                    onClick={() =>
                      edit(part === 'calendar' ? { mode: 'report', schedule: { times: ['08:00'] } } : {})
                    }
                  >
                    手动配置
                  </button>
                </div>
                {part === 'calendar' ? (
                  <Calendar jobs={jobs} />
                ) : (
                  <section className="panel">
                    {jobs.map((t) => (
                      <Line
                        key={t.id}
                        title={<Link to={'/agent/patrol/job/' + id(t.id)}>{t.title}</Link>}
                        detail={[
                          t.description.split('\n')[0],
                          t.state === 'queued' ? '下次 ' + stamp(t.next_at) : '',
                          t.history[0]?.status,
                        ]
                          .filter(Boolean)
                          .join(' · ')}
                      >
                        <State value={t.state} />
                        <Link to={'/agent/patrol/job/' + id(t.id)}>查看规则</Link>
                      </Line>
                    ))}
                    {!jobs.length && (
                      <Empty title="暂无巡查" detail="可手动设置巡查来源、执行频率和通知方式。" />
                    )}
                  </section>
                )}
              </>
            )
          }}
        </View>
      )}
      {draft && <PatrolEditor initial={draft} onClose={() => edit(undefined)} />}
    </>
  )
}

const labels: Record<string, string> = {
  briefing: '简报',
  mail: '邮件',
  mail_read: '邮件查询',
  patrol: '巡查',
  report: '报告与进度',
  file: '文件',
  auth: '授权',
  quota: '额度不足',
  rate_limit: '限流',
  connect: '建连失败',
  certificate: '证书校验',
  timeout: '超时',
  provider: '服务拒绝',
  unknown: '中断或未知',
  offline: '网关未连接',
  revoked: '权限变化',
  no_receipt: '缺少回执',
  rejected: '明确拒绝',
  adapter: '适配器错误',
  cancelled: '取消',
  empty: '空回复',
  failed: '失败',
  pending: '排队',
  sending: '发送中',
  generated: '待发送',
  partial: '部分确认',
  sent: '已确认',
  uncertain: '结果不明',
  retry: '发送前重试',
  duplicates: '拦截重复',
  expired: '已过期',
  brief: '摘要',
  detail: '全文',
  fallback: '纯文字',
  artifact: '文件',
}
function summarize(values: Row) {
  return Object.entries(values)
    .filter(([, n]) => n)
    .map(([key, n]) => (labels[key] || '其他') + ' ' + n)
    .join(' · ')
}
function DeliveryStatus() {
  const [hours, set] = useState(24)
  return (
    <section className="panel">
      <div className="between">
        <h2>QQ 投递与核对</h2>
        <div className="row">
          {[24, 168].map((n) => (
            <button key={n} aria-pressed={n === hours} onClick={() => set(n)}>
              {n === 24 ? '近 24 小时' : '近 7 天'}
            </button>
          ))}
        </div>
      </div>
      <View path={'stability?hours=' + hours}>
        {(data) =>
          data.chat && data.outbox ? (
            <>
              <Line
                title="私聊与群聊回复"
                detail={[summarize(data.chat.counts) || '暂无记录', summarize(data.chat.errors)]
                  .filter(Boolean)
                  .join(' · ')}
              />
              {Object.keys(data.outbox.totals).map((k) => (
                <Line key={k} title={labels[k] || '其他'} detail={summarize(data.outbox.totals[k])} />
              ))}
              {data.outbox.issues.map((r: Row) => (
                <Line
                  key={r.id}
                  title={[labels[r.kind], labels[r.part], '#' + r.id].join(' · ')}
                  detail={stamp(r.at) + ' · ' + labels[r.status]}
                >
                  <Delivery item={{ ...r, delivery_id: r.id, delivery_status: r.status }} />
                </Line>
              ))}
            </>
          ) : (
            <Empty title="暂无投递统计" />
          )
        }
      </View>
    </section>
  )
}
