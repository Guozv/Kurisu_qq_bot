import { useState } from 'react'
import { useQueryPath } from '../api'
import s from './groups.module.css'
import { Badge, Empty, Modal } from '../ui'
import {
  Choices,
  Grid,
  GROUPS,
  Metrics,
  Pager,
  Status,
  params,
  stamp,
  useAction,
  useSearch,
  type Group,
  type Data,
} from './common'

const signed = (v: number) => (v > 0 ? '+' + v : String(v))
const states: Record<string, string> = {
  draft: '草稿',
  open: '进行中',
  closed: '待结算',
  settled: '已结算',
  cancelled: '已取消',
}
const kinds: Record<string, string> = {
  choice: '单选题',
  number: '猜数字',
  time: '猜时刻',
  duration: '猜时长',
}
const actions: Record<string, string> = { open: '开盘', cancel: '取消', close: '提前封盘', settle: '结算' }

export default function Quiz({ g }: { g: Group }) {
  const path = GROUPS + '/' + g.id + '/quiz'
  const [tab, change] = useState('active')
  const [board, rank] = useState('wealth')
  const [offset, page] = useState(0)
  const [focus, show] = useState<Data>()
  const [editing, edit] = useState<Data>()
  const [op, set] = useState<Data>()
  const members = useSearch()
  const access = useAction()
  const result = useQueryPath<Data>(
    path + '?' + params({ offset, board, query: members.query, members_offset: members.offset, ...focus }),
    { refetchInterval: tab === 'active' && !focus && !op && !editing ? 9000 : false },
  )
  const d = result.data
  const u = d?.account
  const q = d?.detail
  const rounds = d?.rounds.filter(
    (r: Data) => ['cancelled', 'settled'].includes(r.status) === (tab === 'history'),
  )
  const people = tab === 'members' || tab === 'ranking'
  return (
    <>
      <div className="between">
        <Choices
          label="竞猜栏目"
          items={{ active: '当前竞猜', history: '历史竞猜', ranking: '排行榜', members: '群账户' }}
          value={tab}
          onChange={change}
        />
        <div className="row">
          <button onClick={() => result.refetch()}>刷新竞猜</button>
          <button className="primary" disabled={!d?.enabled || access.disabled} onClick={() => edit({})}>
            出题
          </button>
        </div>
      </div>
      {tab === 'members' && members.search('搜索昵称或 QQ 号')}
      {tab === 'ranking' && (
        <Choices
          label="榜单"
          value={board}
          items={{ wealth: '财富榜', profit: '盈利榜', rate: '胜率榜', plays: '参与榜' }}
          onChange={rank}
        />
      )}
      {!d ? (
        <Status query={result} />
      ) : (
        <>
          {!d.enabled && <p className="notice">竞猜总开关已关闭。</p>}
          <Metrics
            values={{
              进行中: d.stats.open,
              待结算: d.stats.closed,
              总奖池: d.stats.pool,
              群账户: d.stats.members,
              流通竞猜币: d.stats.circulation,
            }}
          />
          {people ? (
            <section className="panel stack">
              {tab === 'ranking' && board === 'rate' && (
                <span className="muted">参与至少 10 次才进入胜率榜。</span>
              )}
              <Grid
                rows={(tab === 'ranking' ? d.board : d.members) as Data[]}
                empty="暂无群账户记录"
                columns={[
                  ...(tab === 'ranking' ? [{ header: '名次', accessorKey: 'rank' }] : []),
                  {
                    header: '成员',
                    cell: ({ row: { original: i } }) => (
                      <button onClick={() => show({ uid: i.uid })}>
                        {i.name} · {i.uid}
                      </button>
                    ),
                  },
                  { header: '财富', accessorKey: 'wealth' },
                  { header: '盈利', accessorKey: 'profit' },
                  {
                    header: '猜中 / 参与',
                    cell: ({ row }) => row.original.wins + ' / ' + row.original.plays,
                  },
                  { header: '胜率', cell: ({ row }) => row.original.rate + '%' },
                ]}
              />
              {tab === 'members' && (
                <Pager total={d.members_total} offset={members.offset} page={members.page} size={20} />
              )}
            </section>
          ) : (
            <>
              {!rounds.length && (
                <Empty title={tab === 'active' ? '当前没有进行中的竞猜或草稿' : '暂无历史竞猜'} />
              )}
              {rounds.map((r: Data) => (
                <section key={r.id} className="panel stack">
                  <div className="between">
                    <h2>
                      #{r.id} · {r.title}
                    </h2>
                    <Badge tone={r.status === 'open' ? 'ok' : 'muted'}>{states[r.status]}</Badge>
                  </div>
                  <div className="small muted">
                    {kinds[r.kind]} · {r.count} 人 · 奖池 {r.pool} 币 ·{' '}
                    {r.deadline ? stamp(r.deadline) + ' 封盘' : '手动封盘'} {r.answer && '· 结果 ' + r.answer}
                  </div>
                  <Rules round={r} />
                  <Distribution round={r} />
                  <div className="row">
                    <button onClick={() => show({ qid: r.id })}>参与明细</button>
                    <button disabled={!d.enabled || access.disabled} onClick={() => edit({ round: r })}>
                      复制出题
                    </button>
                    {r.status === 'draft' && (
                      <button
                        disabled={!d.enabled || access.disabled}
                        onClick={() => edit({ round: r, update: true })}
                      >
                        编辑草稿
                      </button>
                    )}
                    {(r.status === 'open'
                      ? ['close', 'cancel']
                      : r.status === 'draft'
                        ? ['open', 'cancel']
                        : r.status === 'closed'
                          ? ['settle', 'cancel']
                          : []
                    ).map((action) => (
                      <button
                        key={action}
                        disabled={!d.enabled || access.disabled}
                        onClick={() => set({ action, round: r })}
                      >
                        {actions[action]}
                      </button>
                    ))}
                  </div>
                </section>
              ))}
              {tab === 'history' && <Pager total={d.total} size={20} page={page} offset={offset} />}
            </>
          )}
        </>
      )}
      {focus && (
        <Modal wide title={focus.uid ? '账户明细' : '参与明细'} onClose={() => show(undefined)}>
          {!d ? (
            <Status query={result} />
          ) : u ? (
            <div className="stack">
              <h3>
                {u.name} · QQ {u.uid}
              </h3>
              <Metrics
                values={{ 总财富: u.wealth, 可用: u.balance, 锁定: u.locked, 净盈利: signed(u.profit) }}
              />
              <span className="muted small">
                参与 {u.plays} 次 · 猜中 {u.wins} 次 · 胜率 {u.rate}% · 单次最高盈利 {u.best} 币
              </span>
              <AccountRecords data={d} />
            </div>
          ) : q ? (
            <div className="stack">
              <h3>
                #{q.id} · {q.title} · {states[q.status]}
              </h3>
              <Rules round={q} />
              <Distribution round={q} />
              <Entries rows={q.entries} result={['settled', 'cancelled'].includes(q.status)} />
            </div>
          ) : (
            <Empty title="暂无明细" />
          )}
        </Modal>
      )}
      {editing && (
        <Draft
          path={path}
          g={g}
          round={editing.round}
          update={editing.update}
          onClose={() => edit(undefined)}
          onSave={(round, preview) => {
            change('active')
            edit(undefined)
            if (preview) set({ action: 'open', round })
          }}
        />
      )}
      {op && (
        <QuizAction path={path} g={g} action={op.action} round={op.round} close={() => set(undefined)} />
      )}
    </>
  )
}

function AccountRecords({ data }: { data: Data }) {
  const [tab, set] = useState('ledger')
  return (
    <>
      <div className="between">
        <Choices
          label="账户记录"
          items={{ ledger: '最近流水', history: '参与记录' }}
          value={tab}
          onChange={set}
        />
        <span className="muted small">最近 30 条 · 北京时间</span>
      </div>
      {tab === 'ledger' ? (
        <Grid
          rows={data.ledger as Data[]}
          empty="暂无流水"
          columns={[
            {
              header: '来源',
              cell: ({ row: { original: r } }) => (r.qid ? '#' + r.qid + ' · ' : '') + r.reason,
            },
            { header: '时间', cell: ({ row }) => stamp(row.original.at) },
            { header: '变动', cell: ({ row }) => signed(row.original.delta) },
            { header: '余额', accessorKey: 'balance' },
          ]}
        />
      ) : (
        <Grid
          rows={data.history as Data[]}
          empty="暂无参与记录"
          columns={[
            { header: '题目', cell: ({ row: { original: r } }) => '#' + r.qid + ' · ' + r.title },
            { header: '答案', accessorKey: 'answer' },
            { header: '状态', cell: ({ row }) => states[row.original.status] },
            { header: '投入', accessorKey: 'amount' },
            { header: '返还', accessorKey: 'payout' },
            { header: '净变动', cell: ({ row }) => signed(row.original.net) },
          ]}
        />
      )}
    </>
  )
}

function Distribution({ round: r }: { round: Data }) {
  const estimate = r.kind === 'choice' && r.pool > 0 && !r.answer && r.status !== 'cancelled'
  let rows: Data[] = r.distribution
  if (r.kind !== 'choice' && r.entries) {
    const counts = new Map<string, number>()
    for (const item of r.entries) counts.set(item.answer, (counts.get(item.answer) || 0) + 1)
    rows = [...counts].map(([answer, count]) => ({
      answer: answer + (r.unit || ''),
      count,
      amount: count * r.fee,
    }))
  }
  if (!rows.length) return null
  return (
    <div className={s.distribution}>
      {rows.map((v) => {
        const label = v.answer + (v.label && v.label !== v.answer ? ' · ' + v.label : '')
        return (
          <div key={v.answer}>
            <span>{label}</span>
            <span className="muted small">
              {v.count} 人 · {v.amount} 币
              {estimate && v.amount > 0 && v.multiplier ? ' · 约 ' + v.multiplier + ' 倍' : ''}
            </span>
            <progress aria-label={label + ' 投入占比'} max={r.pool || 1} value={v.amount} />
          </div>
        )
      })}
      {estimate && <small className="muted">按当前奖池估算回报，倍数含本金。</small>}
    </div>
  )
}

function Entries({ rows, result = true }: { rows: Data[]; result?: boolean }) {
  return (
    <Grid
      rows={rows}
      empty="暂无参与记录"
      columns={[
        {
          header: '参与成员',
          cell: ({ row: { original: i } }) => (
            <>
              <strong>{i.name}</strong>
              <div className="small muted mono">QQ {i.uid}</div>
            </>
          ),
        },
        { header: '答案', accessorKey: 'answer' },
        { header: '投入', accessorKey: 'amount' },
        ...(result && rows.some((i) => i.distance !== '' && i.distance != null)
          ? [{ header: '误差', accessorKey: 'distance' }]
          : []),
        ...(result
          ? [
              { header: '返还', accessorKey: 'payout' },
              { header: '净变动', cell: ({ row }: { row: { original: Data } }) => signed(row.original.net) },
            ]
          : []),
      ]}
    />
  )
}

function QuizAction({
  path,
  g,
  action,
  round,
  close,
}: {
  path: string
  g: Group
  action: string
  round: Data
  close: () => void
}) {
  const { disabled, run, versioned, failure, busy } = useAction()
  const [answer, set] = useState('')
  const [preview, show] = useState<Data>()
  const final = !!preview || action === 'close'
  async function submit() {
    const payload = {
      id: round.id,
      version: round.version,
      ...(action === 'settle' ? { answer: answer.trim() } : {}),
    }
    const ok = await run(async () => {
      const response = await versioned(
        path,
        preview ? { action: 'confirm', payload: { token: preview.token } } : { action, payload },
      )
      if (!final) show(response)
      return { result: response.message }
    })
    if (ok && final) close()
  }
  return (
    <Modal
      wide={action === 'settle'}
      title={actions[action] + ' · ' + g.name + '（' + g.id + '）'}
      onClose={() => {
        if (!busy) close()
      }}
      footer={
        <button disabled={disabled || (action === 'settle' && !answer.trim())} onClick={submit}>
          {final ? '确认' : '预览'}
          {actions[action]}
        </button>
      }
    >
      <div className="stack">
        <h3>
          #{round.id} · {round.title}
        </h3>
        <Rules round={round} />
        <span>
          {round.count} 人参与 · {round.pool} 币 ·{' '}
          {round.deadline ? stamp(round.deadline) + ' 封盘' : '手动封盘'}
        </span>
        {round.options.map((v: string, i: number) => (
          <p key={i}>
            {String.fromCharCode(65 + i)} · {v}
          </p>
        ))}
        {action === 'settle' && (
          <label className="field">
            结果（{kinds[round.kind]}）
            {round.kind === 'choice' ? (
              <select value={answer} disabled={!!preview || busy} onChange={(e) => set(e.target.value)}>
                <option value="">选择答案</option>
                {round.options.map((v: string, i: number) => (
                  <option key={i} value={String.fromCharCode(65 + i)}>
                    {String.fromCharCode(65 + i)} · {v}
                  </option>
                ))}
              </select>
            ) : (
              <input
                disabled={!!preview || busy}
                placeholder={examples[round.kind]}
                value={answer}
                onChange={(e) => set(e.target.value)}
              />
            )}{' '}
          </label>
        )}
        {action === 'close' && <p>封盘后停止接受竞猜，待结果公布后再结算。</p>}
        {preview && (
          <>
            <p>{preview.message} · 5 分钟内有效</p>
            {preview.preview?.entries && (
              <>
                <p>
                  结果 {preview.preview.answer} · 获胜 {preview.preview.winners} 人 · 奖池{' '}
                  {preview.preview.pool} 币
                </p>
                <Entries rows={preview.preview.entries} />
                <button disabled={disabled} onClick={() => show(undefined)}>
                  修改结果
                </button>
              </>
            )}
          </>
        )}
        {final && <span className="warn-text">确认将更改本群竞猜状态，已公开的竞猜会发送群公告。</span>}
        {failure && <p role="alert">{failure.message}</p>}
      </div>
    </Modal>
  )
}

const examples: Record<string, string> = {
  time: '北京时间，如 18:30:00',
  duration: '时长，如 1:30:00',
  number: '数字，如 30',
}
const events: Record<string, string> = { open: '开盘', closed: '封盘', settled: '结算', cancelled: '取消' }
const deliveries: Record<string, string> = {
  pending: '待发送',
  sending: '发送中',
  sent: '已发送',
  failed: '失败',
  uncertain: '送达未知',
  expired: '已过期',
  cancelled: '已取消',
}
function Rules({ round: r }: { round: Data }) {
  return (
    <>
      {r.kind !== 'choice' && (
        <p className="small muted">
          最接近者赢 · 入场费 {r.fee} 币 · 范围 {r.minimum || '不限'} 至 {r.maximum || '不限'} {r.unit}{' '}
          {r.kind === 'number' && '· 最多 ' + r.precision + ' 位小数'} {r.date && '· 基准日 ' + r.date}
        </p>
      )}
      {!!r.notices.length && (
        <div className="row">
          {r.notices.map((item: Data) => (
            <Badge key={item.event} tone={item.status === 'sent' ? 'ok' : 'warn'}>
              {events[item.event]}公告 · {deliveries[item.status] || item.status}
            </Badge>
          ))}
        </div>
      )}
      {r.status === 'settled' && (
        <p>
          获胜 {r.winners} 人 {r.nearest && '· 最小差距 ' + r.nearest} ·{' '}
          {r.top.map((i: Data) => i.name + ' +' + i.net).join('、') || '无人猜中，已退款'}
        </p>
      )}
    </>
  )
}

function Draft({
  path,
  g,
  round = {},
  update = false,
  onClose,
  onSave,
}: {
  path: string
  g: Group
  round?: Data
  update?: boolean
  onClose: () => void
  onSave: (round: Data, preview: boolean) => void
}) {
  const { run, versioned, disabled, failure, busy } = useAction()
  const [kind, choose] = useState<string>(round.kind || 'choice')
  const [options, change] = useState<string[]>(round.options?.length ? round.options : ['', ''])
  const [dirty, mark] = useState(false)
  const local = (timestamp: number) => new Date((timestamp + 8 * 3600) * 1000).toISOString().slice(0, 19)
  const deadline = update && round.deadline ? local(round.deadline) : ''
  return (
    <Modal
      title={(update ? '编辑草稿' : '新建竞猜') + ' · ' + g.name}
      onClose={() => {
        if (!busy && (!dirty || confirm('放弃未保存的竞猜草稿？'))) onClose()
      }}
    >
      <form
        className="stack"
        onChange={() => mark(true)}
        onSubmit={async (e) => {
          e.preventDefault()
          const form = new FormData(e.currentTarget)
          const fields = Object.fromEntries(form)
          const preview = (e.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'preview'
          const payload: Data = {
            kind,
            title: fields.title,
            deadline: fields.deadline ? Date.parse(fields.deadline + '+08:00') / 1000 : 0,
          }
          if (update) Object.assign(payload, { id: round.id, version: round.version })
          if (kind === 'choice') payload.options = options.map((v) => v.trim())
          else {
            Object.assign(payload, {
              fee: Number(fields.fee),
              minimum: fields.minimum,
              maximum: fields.maximum,
            })
            if (kind === 'time') payload.date = fields.date
            if (kind === 'number')
              Object.assign(payload, { unit: fields.unit, precision: Number(fields.precision) })
          }
          let saved: Data | undefined
          const ok = await run(async () => {
            const response = await versioned(path, { action: 'save', payload })
            saved = response.round
            return { result: response.message }
          })
          if (ok && saved) onSave(saved, preview)
        }}
      >
        <Choices
          label="竞猜玩法"
          items={kinds}
          disabled={disabled}
          value={kind}
          onChange={(v) => {
            mark(true)
            choose(v)
          }}
        />
        <label className="field">
          题目
          <input autoFocus name="title" required maxLength={80} defaultValue={round.title} />
        </label>
        {kind === 'choice' ? (
          <>
            {options.map((value, i) => (
              <div className="row" key={i}>
                <label className="row">
                  选项 {String.fromCharCode(65 + i)}
                  <input
                    required
                    maxLength={30}
                    value={value}
                    onChange={(e) => change(options.map((v, n) => (n === i ? e.target.value : v)))}
                  />
                </label>
                <button
                  type="button"
                  disabled={i === 0}
                  onClick={() => {
                    const copy = [...options]
                    copy[i] = options[i - 1]
                    copy[i - 1] = value
                    change(copy)
                    mark(true)
                  }}
                >
                  上移
                </button>
                <button
                  type="button"
                  disabled={options.length <= 2}
                  onClick={() => {
                    change(options.filter((_, n) => n !== i))
                    mark(true)
                  }}
                >
                  删除
                </button>
              </div>
            ))}
            <button
              type="button"
              disabled={options.length >= 8}
              onClick={() => {
                change([...options, ''])
                mark(true)
              }}
            >
              添加选项
            </button>
          </>
        ) : (
          <div key={kind} className="stack">
            <label className="field">
              入场费（竞猜币）
              <input
                name="fee"
                type="number"
                required
                min="1"
                max={Number.MAX_SAFE_INTEGER}
                defaultValue={round.fee || 100}
              />
            </label>
            {kind === 'number' && (
              <>
                <label className="field">
                  单位
                  <input name="unit" maxLength={10} defaultValue={round.unit} />
                </label>
                <label className="field">
                  小数位数
                  <input
                    name="precision"
                    type="number"
                    min="0"
                    max="4"
                    defaultValue={round.precision || 0}
                    required
                  />
                </label>
              </>
            )}
            {kind === 'time' && (
              <label className="field">
                基准日（北京时间）
                <input
                  type="date"
                  name="date"
                  required
                  defaultValue={round.date || local(Date.now() / 1000).slice(0, 10)}
                />
              </label>
            )}
            <span className="muted small">范围可留空 · {examples[kind]}</span>
            <label className="field">
              下限
              <input name="minimum" defaultValue={kind === round.kind ? round.minimum : ''} maxLength={40} />
            </label>
            <label className="field">
              上限
              <input name="maximum" defaultValue={kind === round.kind ? round.maximum : ''} maxLength={40} />
            </label>
          </div>
        )}
        <label className="field">
          封盘时间（北京时间，留空手动封盘）
          <input type="datetime-local" name="deadline" step={1} defaultValue={deadline} />
        </label>
        {failure && (
          <p className="danger-text" role="alert">
            {failure.message}
          </p>
        )}
        <div className="row">
          <button disabled={disabled}>保存草稿</button>
          <button value="preview" className="primary" disabled={disabled}>
            保存并预览开盘
          </button>
        </div>
      </form>
    </Modal>
  )
}
