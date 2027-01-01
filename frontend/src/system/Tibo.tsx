import { useEffect, useRef, useState } from 'react'
import { ArrowUpRight, ChevronRight, ScanText } from 'lucide-react'
import { Badge, Empty, Modal } from '../ui'
import { Load, type Data, stamp, useAction, workspace } from './common'
import css from './Tibo.module.css'

const pageSize = 10
const states = {
  ready: '已生成',
  skipped: '已跳过',
  waiting: '等待重试',
  pending: '待分析',
  invalid: '待核对',
  expired: '已过期',
  archived: '仅归档',
}
const sections = { reset: '重置相关', product: 'GPT / Codex 动态' }
const kinds = {
  usage_reset: '额度重置',
  banked_reset: '重置次数发放',
  feature_release: '新功能上线',
  quota_change: '额度调整',
  plan_change: '套餐调整',
  deadline_change: '期限调整',
  service_update: '服务更新',
}
const phases = {
  scheduled: '预告',
  started: '已开始',
  rolling_out: '逐步开放',
  completed: '已完成',
  live: '已生效',
  delayed: '延期',
  corrected: '更正',
  cancelled: '取消',
}
const sources = { target: '原帖', quote: '引用帖', related: '关联帖', article: '补充资料', image: '配图' }
const fields = {
  products: '产品',
  audience: '适用人群',
  changes: '主要变化',
  actions: '建议操作',
  background: '背景',
}
const previews = {
  ok: '建议通知',
  skipped: '建议跳过',
  waiting: '分析未完成',
  unavailable: '暂时无法分析',
  disabled: '公告服务已关闭',
  not_found: '原帖已不存在',
}

function label(names: Record<string, string>, key: string, fallback = '') {
  return Object.hasOwn(names, key) ? names[key] : fallback
}

function eventPhase(kind: string, phase: string) {
  if (phase === 'rolling_out' && kind !== 'feature_release') return '逐步生效'
  return label(phases, phase)
}

function Status({ value }: { value: string }) {
  return (
    <Badge tone={value === 'ready' ? 'ok' : value === 'waiting' || value === 'invalid' ? 'warn' : 'muted'}>
      {label(states, value, '未知')}
    </Badge>
  )
}

const pollStates = {
  awaiting_baseline: '等待首次检查',
  polling: '正在检查',
  ready: '检查完成',
  source_stale: '来源滞后',
  source_error: '来源不可用',
  model_error: '分析未完成',
}
const feedStates = {
  ok: '读取成功',
  stale: '内容滞后',
  empty: '没有记录',
  blocked: '访问受限',
  error: '读取失败',
  invalid: '内容无效',
}

export function TiboMonitor({ poll }: { poll: Data }) {
  const feeds: Data[] = poll.sources ?? []
  const active = poll.enabled && poll.subscriptions > 0
  const monitor =
    poll.enabled === false
      ? '监控已关闭'
      : poll.subscriptions === 0
        ? '暂无有效订阅群'
        : active
          ? '监控已开启'
          : '监控状态未记录'
  const mixed = feeds.some((s) => s.status === 'ok') && feeds.some((s) => s.status !== 'ok')
  const ready = poll.state === 'ready'
  const reading = ready || poll.state === 'source_stale' || poll.state === 'model_error'
  return (
    <section className={css.meta} aria-label="Tibo 监控状态">
      <div className="between">
        <div className="row">
          <Badge tone={active ? 'info' : 'muted'}>{monitor}</Badge>
          {active && <span>{poll.subscriptions} 个订阅群</span>}
          {poll.pending != null && <span>待分析 {poll.pending} 条</span>}
        </div>
        <small>北京时间</small>
      </div>
      <div className="between">
        <span>最近轮询 · {stamp(poll.last_attempt_at)}</span>
        <Badge tone={!active || poll.state === 'polling' ? 'muted' : ready && !mixed ? 'ok' : 'warn'}>
          {ready && mixed ? '部分来源可用' : label(pollStates, poll.state, '暂无轮询结果')}
        </Badge>
      </div>
      {poll.state === 'source_stale' && <p>仅取得滞后内容，无法确认是否有新公告。</p>}
      {poll.state === 'source_error' && <p>未取得可用内容，无法确认是否有新公告。</p>}
      <div className="between">
        <span>本轮来源最新帖</span>
        <span>{reading && poll.source_latest_at ? stamp(poll.source_latest_at) : '暂无记录'}</span>
      </div>
      <div className="between">
        <span>库内最新帖</span>
        <span>{stamp(poll.latest_post_at)}</span>
      </div>
      <div className="between">
        <small>上次成功读取 · {stamp(poll.last_success_at)}</small>
        {active && poll.next_fetch_at && <small>下次抓取 · {stamp(poll.next_fetch_at)}</small>}
      </div>
      {feeds.length > 0 ? (
        <div className={css.section} role="group" aria-label="来源诊断">
          <h3>来源诊断</h3>
          {feeds.map((feed, index) => (
            <div className="between" key={index}>
              <div className="row">
                <Badge tone={feed.status === 'ok' ? 'ok' : 'warn'}>
                  {label(feedStates, feed.status, '未识别')}
                </Badge>
                {feed.name}
                {reading && feed.name === poll.source && <small>本轮采用</small>}
              </div>
              <small>
                {feed.count != null && `${feed.count} 条`}
                {feed.latest && ` · 最新 ${stamp(feed.latest)}`}
              </small>
            </div>
          ))}
        </div>
      ) : (
        reading && poll.enabled != null && poll.source && <small>记录来源 · {poll.source}</small>
      )}
    </section>
  )
}

function External({ url, title }: { url: string; title?: string }) {
  // Server also restricts hosts and strips credentials and query strings.
  let host = ''
  try {
    const link = new URL(url)
    if (
      link.protocol === 'https:' &&
      !link.username &&
      !link.password &&
      /^(?:(?:www\.)?(?:x|twitter)\.com|(?:[a-z0-9-]+\.)*(?:openai|chatgpt)\.com)$/.test(link.host)
    )
      host = link.host
  } catch {
    // Some historical decisions have no source URL.
  }
  return host ? (
    <a href={url} target="_blank" rel="noopener noreferrer">
      {title || host} <ArrowUpRight size={13} />
    </a>
  ) : (
    <>{title}</>
  )
}

function Source({ item }: { item: Data }) {
  const name = label(sources, item.kind, item.id || '来源未记录')
  const who = item.author ? ' · ' + item.author : ''
  const ref = /^ref[0-9]+$/.test(item.id) ? ' · ' + item.id.slice(3) : ''
  return (
    <span>
      <External url={item.url} title={name + who + ref} />
      {item.trusted === false && <small className="muted"> · 仅作背景</small>}
    </span>
  )
}

function Analysis({ decision: d, body, queued }: { decision: Data; body?: string; queued?: number }) {
  const cite = (key: string) => (
    <Source item={d.sources.find((s: Data) => s.id === key) || { id: key, kind: key }} />
  )
  return (
    <>
      {!d.events.length && d.summary && (
        <section className={css.section}>
          <h3>
            {label(kinds, d.kind, '公告摘要')} {label(phases, d.phase)}
          </h3>
          <p>{d.summary}</p>
          {d.timing_quote && <p>时间原文 · {d.timing_quote}</p>}
          {d.evidence && (
            <blockquote>
              {d.evidence}
              <footer>原帖或引用帖 · 旧版记录</footer>
            </blockquote>
          )}
        </section>
      )}
      {d.events.map((event: Data, i: number) => (
        <section key={i} className={css.section}>
          <div className="row">
            {event.section && <Badge>{label(sections, event.section)}</Badge>}
            <Badge tone="info">{label(kinds, event.event_type, '公告')}</Badge>
            {eventPhase(event.event_type, event.phase)}
          </div>
          <h3>{event.headline}</h3>
          {Object.entries(fields).map(
            ([key, title]) =>
              event[key].length > 0 && (
                <div key={key}>
                  <span className="muted">{title} · </span>
                  {event[key].join('、')}
                </div>
              ),
          )}
          {event.previous && (
            <div>
              先前公告 ·{' '}
              {event.previous_id ? (
                <External
                  url={'https://x.com/thsottiaux/status/' + event.previous_id}
                  title={event.previous}
                />
              ) : (
                event.previous
              )}
            </div>
          )}
          {event.time_hint && <div>{event.time_hint}</div>}
          {event.timing.map((time: Data, j: number) => (
            <div key={j}>
              {time.label || '时间'} · {time.display || time.quote}
              {time.display && (
                <div className="small muted">
                  {time.quote} {cite(time.source)}
                </div>
              )}
              {!time.display && <small> {cite(time.source)}</small>}
            </div>
          ))}
          {event.evidence.length > 0 && <h4>判断依据</h4>}
          {event.evidence.map((item: Data, j: number) => (
            <blockquote key={j}>
              {item.quote}
              <footer>
                {cite(item.source)} {label(fields, item.field)}
              </footer>
            </blockquote>
          ))}
        </section>
      ))}
      {d.sources.length > 0 && (
        <section className={css.section}>
          <h3>分析来源</h3>
          {d.sources.map((item: Data, i: number) => (
            <div key={i} className="between">
              <Source item={item} />
              {item.published_at && <small className="muted">{stamp(item.published_at)}</small>}
            </div>
          ))}
        </section>
      )}
      {body && (
        <details className={css.section}>
          <summary>{queued ? '最近入队内容 · ' + stamp(queued) : '公告正文'}</summary>
          <p className={css.text}>{body}</p>
        </details>
      )}
    </>
  )
}

export function TiboPreview({ value }: { value: Data }) {
  return (
    <article className={css.preview}>
      <h3>仅预览 · {label(previews, value.state, '未完成')}</h3>
      <small>未发送 · 未改变历史判断和推送队列</small>
      <small>
        <External url={'https://x.com/thsottiaux/status/' + value.post_id} title={'原帖 ' + value.post_id} />
      </small>
      {value.decision.model && <p>模型 · {value.decision.model}</p>}
      {value.reason && <p>{value.reason}</p>}
      <Analysis decision={value.decision} body={value.body} />
    </article>
  )
}

function Review({ item }: { item: Data }) {
  const action = useAction()
  const [preview, show] = useState<Data>()
  const output = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (preview) output.current?.scrollIntoView({ block: 'start' })
  }, [preview])
  async function analyze() {
    const response = await action.execute(
      'ui.tibo.preview',
      { post_id: item.post_id },
      '重新分析这条历史原帖会调用模型并消耗额度。仅生成预览，不发送、不入队，也不覆盖原判断。继续？',
      '',
    )
    if (response?.data) show(response.data)
  }
  return (
    <div className="stack">
      <div className="between">
        <Status value={item.status} />
        <small className="muted">发布于 {stamp(item.published_at)}（北京时间）</small>
      </div>
      <div className={css.meta}>
        {item.reason && item.status !== 'ready' && <p>{item.reason}</p>}
        <div>分析模型 · {item.model || '未记录'}</div>
        {item.updated_at && <div>更新于 {stamp(item.updated_at)}</div>}
        {item.attempts > 0 && <div>已尝试 {item.attempts} 次</div>}
        {item.status === 'waiting' && <div>下次重试 · {stamp(item.next_attempt)}</div>}
      </div>
      <section className={css.preview}>
        <small className="muted">消耗模型额度。仅预览，不推送，也不覆盖原判。</small>
        <button onClick={analyze} disabled={action.disabled}>
          <ScanText size={16} />
          {action.busy ? '正在分析…' : '重新分析并预览'}
        </button>
        {action.error && <p role="alert">{action.error}</p>}
      </section>
      {preview && (
        <div ref={output} aria-live="polite">
          <TiboPreview value={preview} />
        </div>
      )}
      <Analysis decision={item.decision} body={item.body} queued={item.queued_at} />
      <section className={css.section}>
        <div className="between">
          <h3>原帖 {item.truncated && <Badge tone="warn">内容不完整</Badge>}</h3>
          <External title="查看原帖" url={'https://x.com/thsottiaux/status/' + item.post_id} />
        </div>
        <p className={css.text}>{item.text}</p>
        {item.quoted_text && (
          <blockquote>
            {item.quoted_text}
            <footer>
              <div className="row">
                <External title={'引用帖 ' + item.quoted_author} url={item.quote_url} />
                {item.quote_links.map((url: string, i: number) => (
                  <External key={i} url={url} />
                ))}
              </div>
            </footer>
          </blockquote>
        )}
        <div className="row">
          {!item.quoted_text && item.quote_url && <External title="查看引用帖" url={item.quote_url} />}
          {item.reply_url && <External title="查看回复对象" url={item.reply_url} />}
          {item.links.map((url: string, i: number) => (
            <External key={i} url={url} />
          ))}
        </div>
      </section>
    </div>
  )
}

export default function Tibo() {
  const [status, filter] = useState('')
  const [offset, page] = useState(0)
  const [selected, open] = useState('')
  const path = workspace + 'tibo'
  return (
    <>
      <div className="between">
        <h3>公告记录</h3>
        <select
          aria-label="筛选公告状态"
          value={status}
          onChange={(e) => {
            filter(e.target.value)
            page(0)
          }}
        >
          <option value="">所有状态</option>
          {Object.entries(states).map(([key, name]) => (
            <option key={key} value={key}>
              {name}
            </option>
          ))}
        </select>
      </div>
      <Load
        path={path + '?' + new URLSearchParams({ status, offset: String(offset), limit: String(pageSize) })}
      >
        {({ items, has_more }) => (
          <>
            {!items.length ? (
              <Empty title={status ? '没有符合条件的记录' : '暂无公告'} />
            ) : (
              <div>
                {items.map((item: Data) => (
                  <button key={item.post_id} className={css.entry} onClick={() => open(item.post_id)}>
                    <span className={css.title}>{item.title || '查看原帖'}</span>
                    <span className="row small muted">
                      <Status value={item.status} />
                      {item.sections?.map((section: string) => (
                        <Badge key={section}>{label(sections, section)}</Badge>
                      ))}
                      {label(kinds, item.kind)}
                      {item.phase && <span>{eventPhase(item.kind, item.phase)}</span>}
                      {item.event_count > 1 && ' 等 ' + item.event_count + ' 项'}
                      <span className={css.stamp}>{stamp(item.published_at)}</span>
                    </span>
                    {item.status === 'archived' && item.reason && (
                      <small className={css.reason}>{item.reason}</small>
                    )}
                    <ChevronRight size={16} />
                  </button>
                ))}
              </div>
            )}
            {(offset > 0 || has_more) && (
              <div className="between">
                <button disabled={!offset} onClick={() => page(offset - pageSize)}>
                  上一页
                </button>
                <span className="muted small">第 {1 + offset / pageSize} 页</span>
                <button disabled={!has_more} onClick={() => page(offset + pageSize)}>
                  下一页
                </button>
              </div>
            )}
          </>
        )}
      </Load>
      {selected && (
        <Modal drawer title="Tibo 公告详情" onClose={() => open('')}>
          <Load path={path + '/' + encodeURIComponent(selected)}>{(item) => <Review item={item} />}</Load>
        </Modal>
      )}
    </>
  )
}
