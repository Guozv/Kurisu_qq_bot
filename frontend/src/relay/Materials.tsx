import { useState } from 'react'
import { Link } from 'react-router-dom'
import { MessagesSquare, ZoomIn } from 'lucide-react'
import { apiUrl } from '../api'
import { Badge, Modal, useNotify } from '../ui'
import {
  canRetry,
  categories,
  categoryLabel,
  lanes,
  reviewLabels,
  Choice,
  destinations,
  kinds,
  modelLabel,
  origins,
  root,
  signals,
  signed,
  stages,
  stamp,
  Status,
  Targets,
  useRelay,
} from './shared'
import type { Assessment, Fields, Material, PickRow, Reaction } from './types'
import css from './relay.module.css'

export const images = (item: Material) => item.nodes.flatMap((node) => node.images)
export const intake = (item: Material) => item.intake || item.review
export const category = (item: Material, fallback?: string) =>
  item.display_category ?? categoryLabel(intake(item)?.category || fallback || item.outbound?.category)
export function reviewState(item: Material) {
  if (item.queue?.status === 'review_pending') return 'pending'
  if (item.review_status) return item.review_status
  if (item.queue?.status === 'skipped') return 'skipped'
  if (item.review_status == null && [intake(item)?.category, item.outbound?.category].includes('写真待核'))
    return 'pending'
  return ''
}
export const outboundScore = (item: Material) =>
  reviewState(item) === 'pending' ? null : item.outbound?.score
export function reviewReason(item: Material) {
  return item.review_reason || item.outbound?.reason || item.queue?.skip_reason || intake(item)?.reason
}
export function summary(item: Material) {
  return (
    intake(item)?.description ||
    item.nodes.find((part) => part.text)?.text ||
    intake(item)?.reason ||
    item.name ||
    kinds[item.kind]
  )
}
export function delta(item: Material) {
  const first = intake(item)?.score
  const second = outboundScore(item)
  return first != null && second != null ? second - first : null
}

function Photo({ gid, id, thumb = false }: { gid: string; id: string; thumb?: boolean }) {
  const [broken, setBroken] = useState(false)
  const [open, setOpen] = useState(false)
  const src = apiUrl(root + '/image/' + encodeURIComponent(gid) + '/' + encodeURIComponent(id))
  if (broken) return <span className="small muted">图片失效</span>
  const image = <img alt="素材图片" src={src} loading="lazy" onError={() => setBroken(true)} />
  if (thumb) return image
  return (
    <>
      <button className={css.photo} onClick={() => setOpen(true)} aria-label="放大图片">
        {image}
        <ZoomIn size={15} />
      </button>
      {open && (
        <Modal wide title="查看图片" onClose={() => setOpen(false)}>
          <div className={css.full}>
            <img alt="素材原图" src={src} />
          </div>
        </Modal>
      )}
    </>
  )
}
export function Thumbnail({ item }: { item: Material }) {
  const keys = images(item)
  return (
    <div className={css.thumb}>
      {keys.length ? <Photo thumb gid={item.gid} id={keys[0]} key={keys[0]} /> : <MessagesSquare size={20} />}
      {keys.length > 1 && <span>{keys.length}</span>}
    </div>
  )
}
const correctionCategories: Fields = { ...lanes, reaction: '纯表情' }
const correctionActions = {
  fun: '不是纯表情，改为屎',
  art: '不是纯表情，改为涩图',
  reaction: '是纯表情，归档',
}
const checks = {
  standalone: 'Qwen 独立复核 · 有独立内容',
  confirmed: 'Qwen 独立复核 · 两次均判为纯表情',
  disputed: 'Qwen 独立复核 · 两次判断不一致，待核',
  unavailable: 'Qwen 独立复核未完成，待核',
  '': '未进行额外复核',
}
export function ReactionInfo({ rating }: { rating: Reaction }) {
  const check = rating.reaction_check
  return (
    <>
      {rating.is_reaction === true && <Badge tone="warn">纯反应表情</Badge>}
      {check != null && (
        <p className={check === 'disputed' || check === 'unavailable' ? 'small warn-text' : 'small muted'}>
          {checks[check]}
        </p>
      )}
    </>
  )
}

export function corrected(item: Material) {
  return !!(item.correction || item.reaction_corrected)
}

export function ownerLabel(item: Material) {
  return item.correction ? '主人纠正 · ' + correctionCategories[item.correction] : ''
}

function ReactionActions({ item }: { item: Material }) {
  const { act, writable } = useRelay()
  return (
    <div className={'row ' + css.ratings} role="group" aria-label="纠正表情识别">
      {Object.entries(correctionActions).map(([decision, title]) => (
        <button
          key={decision}
          disabled={!writable || item.correction === decision}
          onClick={() =>
            void act(
              'correct_reaction',
              { item_id: item.id, decision, confirmed: true },
              '确认「' +
                title +
                '」？仅在管理页纠正，保留原评分，取消未开始发送的待发任务。已发消息不会撤回，纠正后不自动补发。素材仅供审阅，不能直接发送。',
            )
          }
        >
          {title}
        </button>
      ))}
    </div>
  )
}

function deliveryHint(item: Material) {
  if (corrected(item)) return ''
  if (item.delivery_mode === 'images_only') return '仅发全部原图，不含聊天文字。'
  if (item.kind === 'forward') return '匿名整包发送，保留聊天和图片。'
  return item.context_required ? '附带匿名关联讨论。' : ''
}

export function Content({ item, anonymous = false }: { item: Material; anonymous?: boolean }) {
  const hint = item.delivery_mode && deliveryHint(item)
  const speakers = new Map<string, number>()
  const discussion = (key: 'before' | 'after') => {
    const lines = item.context?.[key]
    if (!lines?.length) return null
    return (
      <blockquote>
        <strong>匿名讨论 · {key === 'before' ? '截图前' : '截图后'}</strong>
        {lines.map((part, i) => (
          <p key={i}>
            <b>{part.speaker}</b> {part.text}
          </p>
        ))}
      </blockquote>
    )
  }
  return (
    <div className={css.content}>
      {corrected(item) && <strong>{ownerLabel(item) || '主人已纠正'} · 仅供审阅</strong>}
      {hint && <p className="small muted">{hint}</p>}
      {item.context_required && !item.context && (
        <p className="warn-text">关联讨论缺失或已过期，不能单独发送。</p>
      )}
      {discussion('before')}
      {item.nodes.map((part, i) => {
        if (!speakers.has(part.speaker)) speakers.set(part.speaker, speakers.size + 1)
        return (
          <div key={i}>
            {(anonymous ? !!part.speaker : item.kind === 'forward') && (
              <b>{anonymous ? part.speaker : '成员 ' + speakers.get(part.speaker)}</b>
            )}
            {part.text && <p>{part.text}</p>}
            {!!part.images.length && (
              <div className={css.gallery}>
                {part.images.map((id, k) => (
                  <Photo key={id + k} gid={item.gid} id={id} />
                ))}
              </div>
            )}
          </div>
        )
      })}
      {discussion('after')}
    </div>
  )
}

function AssessmentBlock({
  label,
  value,
  pending,
}: {
  label: string
  value?: Assessment
  pending?: boolean
}) {
  if (!value) return pending ? null : <span className="muted small">{label}未评分</span>
  const a = value
  const sample = a.samples
  return (
    <section className={css.assessment}>
      <div className="between">
        <strong>
          {label} · {modelLabel(a.model) || '旧版'} {a.legacy && '（旧版）'}
        </strong>
        <b>
          {pending
            ? '—'
            : (a.score ??
              (a.status === 'excluded' ? '跳过' : a.status === 'unavailable' ? '不可用' : '未评分'))}
        </b>
      </div>
      <div className="muted small">
        {[
          !pending && a.art_score != null ? '审美 ' + a.art_score : '',
          a.origin === 'manual' ? '人工重评仅供审阅，不会自动投递' : '',
          pending || a.recommend == null ? '' : a.recommend ? '推荐转发' : '不推荐',
          a.confidence == null ? '' : '置信度 ' + a.confidence,
        ]
          .filter(Boolean)
          .join(' · ')}
      </div>
      <ReactionInfo rating={a} />
      {sample?.input_level ? (
        <p className="muted small">
          {sample.preflight ? '已按上下文预算精简输入' : 'HTTP 413 后已精简输入'}
          {!!sample.positions?.length &&
            ` · 抽看 ${sample.positions.length}/${sample.total} 张原图 · 预览长边最多 ${sample.max_side} px`}
        </p>
      ) : null}
      {!!a.tags?.length && <p className="muted small">内容描述 · {a.tags.join('、')}</p>}
      {a.description && <p>{a.description}</p>}
      {!pending && (a.reason || a.error) && <p>{a.reason || a.error}</p>}
      {(a.context_reason || a.context_required) && <p className="warn-text">需上下文 {a.context_reason}</p>}
      {a.last_error && (
        <p className="warn-text">
          最近失败{!pending && a.score != null ? '，保留上次评分' : ''} · {a.last_error}
        </p>
      )}
      <details>
        <summary>抽样与评分依据</summary>
        {!pending && (
          <p>
            {[
              a.share_score != null
                ? '分享 ' + a.share_score
                : a.humor_score != null
                  ? '旧版搞笑分 ' + a.humor_score
                  : '',
              a.quality_score != null ? '质量 ' + a.quality_score : '',
            ]
              .filter(Boolean)
              .join(' · ')}
          </p>
        )}
        <p>
          {[
            origins[a.origin || ''],
            a.cached_from ? '缓存复用' : '',
            a.preference_used ? '已参考偏好' : '',
            a.model_version,
            a.prompt_version,
            a.at && stamp(a.at),
          ]
            .filter(Boolean)
            .join(' · ')}
        </p>
        {sample?.positions?.length ? (
          <p>
            共 {sample.total} 张原图，抽看第 {sample.positions.join('、')} 张
          </p>
        ) : null}
        {sample?.views
          ?.filter((v) => v.kind !== 'image')
          .map((v, i) => (
            <p key={i}>
              图 {v.position} · {v.count} {v.kind === 'panels' ? '张切片' : '帧动图'}
            </p>
          ))}
        <p>{a.views ? '合计 ' + a.views + ' 张预览' : '无图片预览'}</p>
      </details>
    </section>
  )
}

export function ItemDetails({ item }: { item: Material }) {
  const { group, writable, act } = useRelay()
  const q = item.queue
  const diff = delta(item)
  const state = reviewState(item)
  const pending = state === 'pending'
  const reason = state && reviewReason(item)
  const showQueue = q && !(state && ['category_mismatch', 'review_pending', 'skipped'].includes(q.status))
  return (
    <div className="stack">
      <div>
        <div className="row">
          <strong>{group(item.gid)}</strong>
          {!corrected(item) && category(item) && <Badge>{category(item)}</Badge>}
          {state && <Badge tone={pending ? 'warn' : 'muted'}>{reviewLabels[state]}</Badge>}
          <Badge>{item.delivery_mode === 'images_only' ? '打包图集' : kinds[item.kind]}</Badge>
          {item.historical && <Badge>历史补拉</Badge>}
          {!!item.compression?.length && <Badge>已压缩 {item.compression.length} 张</Badge>}
          {item.excluded && <Badge tone="warn">已排除</Badge>}
          {item.archived && <Badge tone="warn">已归档</Badge>}
          {item.incomplete && <Badge tone="warn">内容不全</Badge>}
        </div>
        <p className="muted small">
          {[
            item.name,
            stamp(item.at),
            item.archived && (item.archive_reason === 'reaction' ? '按纯表情归档' : item.archive_reason),
          ]
            .filter(Boolean)
            .join(' · ')}
        </p>
        {item.compression?.map((image) => (
          <p key={image.index} className="muted small">
            第 {image.index} 张 · {image.original_size.join(' × ')} → {image.size.join(' × ')} px ·{' '}
            {(image.before / 1048576).toFixed(2)} → {(image.after / 1048576).toFixed(2)} MiB · {image.format}
            {image.frames > 1 && ' · ' + image.frames + ' 帧'}
          </p>
        ))}
      </div>
      <div className={css.scoreline}>
        <span>
          初评 <b>{intake(item)?.score ?? '—'}</b>
        </span>
        <span>
          复评 <b>{outboundScore(item) ?? '—'}</b>
        </span>
        <span>
          人工 <b>{item.manual_score ?? '—'}</b>
        </span>
        <span className={diff != null && Math.abs(diff) >= 20 ? 'warn-text' : ''}>
          分歧 <b>{diff == null ? '—' : signed(diff)}</b>
        </span>
      </div>
      <ReactionActions item={item} />
      {reason && <p className={pending ? 'warn-text' : ''}>{reason}</p>}
      {showQueue && (
        <section>
          <div className="row">
            <Status value={q.paused ? 'paused' : q.status} />
            <span>{stages[q.stage]}</span>
            {!corrected(item) && canRetry(q) && !item.excluded && !(state && q.stage === 'delivery') && (
              <button
                disabled={!writable}
                onClick={() =>
                  void act(
                    'queue_action',
                    { id: q.id, op: 'retry' },
                    q.stage === 'delivery'
                      ? '仅重试已明确失败的目标群，确认继续？'
                      : '确认重新排队处理这一件素材？',
                  )
                }
              >
                重试
              </button>
            )}
            <Link to="/relay/queue">查看队列</Link>
          </div>
          {q.skip_reason && q.skip_reason !== reason && <p>{q.skip_reason}</p>}
          {q.error && q.error !== reason && q.error !== q.skip_reason && (
            <p className="warn-text">{q.error}</p>
          )}
          {q.status === 'delivery_uncertain' && <p className="warn-text">请先核实目标群，禁止重复发送。</p>}
          {!!q.attempts && (
            <p className="small muted">
              失败 {q.attempts} 次{' '}
              {q.next_attempt_at && q.next_attempt_at > Date.now() / 1000
                ? '· 下次尝试 ' + stamp(q.next_attempt_at)
                : ''}
            </p>
          )}
        </section>
      )}
      {item.deliveries?.map((d) => (
        <div key={d.target} className="between">
          <span>{group(d.target)}</span>
          <Status value={d.status} />
        </div>
      ))}
      <Content item={item} />
      <AssessmentBlock label="入库初评" value={intake(item)} />
      <AssessmentBlock label="出库复评" value={item.outbound} pending={pending} />
      {!!item.feedback?.length && (
        <section>
          <h3>人工反馈</h3>
          {item.feedback.map((f) => (
            <div key={f.id} className="field-row">
              <span>
                {[signals[f.signal], categoryLabel(f.corrected_category), f.manual_score ?? '', f.note]
                  .filter((x) => x !== '' && x != null)
                  .join(' · ')}
              </span>
              <button
                disabled={!writable}
                onClick={() => void act('remove_feedback', { id: f.id }, '确定撤销这条反馈？')}
              >
                撤销
              </button>
            </div>
          ))}
        </section>
      )}
    </div>
  )
}

export function SendButton({ item, pick }: { item: Material; pick?: PickRow }) {
  const { data, writable } = useRelay()
  const [open, setOpen] = useState(false)
  if (corrected(item)) return null
  const enabled =
    data.blind.model &&
    !data.blind.running &&
    !reviewState(item) &&
    !pick?.review_status &&
    (!(item.context_required || pick?.context_required || pick?.category === '上下文截图') || item.context) &&
    Object.hasOwn(kinds, item.kind) &&
    !item.excluded &&
    !item.archived &&
    !item.incomplete &&
    data.sources.some((s) => s.enabled && s.gid === item.gid) &&
    (!pick || pick.id)
  return (
    <>
      <button disabled={!writable || !enabled} onClick={() => setOpen(true)}>
        预览发送
      </button>
      {open && enabled && <SendModal item={item} pick={pick} close={() => setOpen(false)} />}
    </>
  )
}
type Preview = {
  delivery_mode?: Material['delivery_mode']
  items: Material[]
  targets: string[]
  message: string
  token: string
}
function SendModal({ item, pick, close }: { item: Material; pick?: PickRow; close: () => void }) {
  const { data, group, writable, act, pending } = useRelay()
  const notify = useNotify()
  const [selected, change] = useState<string[]>([])
  const [result, setResult] = useState<Preview>()
  async function submit() {
    if (result) {
      if (await act('send', { token: result.token, confirmed: true })) close()
      return
    }
    const res = await act<Preview>('preview', { ids: [item.id], targets: selected, pick_id: pick?.id })
    if (!res) return
    if (
      !res.token ||
      res.items?.length !== 1 ||
      res.items[0].id !== item.id ||
      res.targets.length !== selected.length ||
      !selected.every((id) => res.targets.includes(id))
    )
      return notify('预览已变化，请重新选择。', 'error')
    if (corrected(res.items[0])) return notify('主人已纠正，素材仅供审阅。', 'error')
    const review = reviewState(res.items[0])
    if (review) return notify('素材' + reviewLabels[review] + '，不能发送。', 'error')
    const ctx = res.items[0].context
    if (
      (item.context_required ||
        res.items[0].context_required ||
        item.context ||
        pick?.context_required ||
        pick?.category === '上下文截图') &&
      ![...(ctx?.before || []), ...(ctx?.after || [])].some((row) => row.text?.trim())
    ) {
      return notify('缺少关联讨论，禁止单独发送。', 'error')
    }
    setResult(res)
  }
  return (
    <Modal
      title={result ? '核对匿名内容' : '手动发送 · 选择目标群'}
      onClose={() => !pending && close()}
      footer={
        <button className="primary" disabled={!writable || !selected.length} onClick={submit}>
          {result ? '确认发送' : '生成预览'}
        </button>
      }
    >
      {result ? (
        <div className="stack">
          <strong>发送至 {result.targets.map((id) => group(id, true)).join('、')}</strong>
          <p className="warn-text">{result.message}</p>
          <Content
            item={{
              ...result.items[0],
              delivery_mode: result.delivery_mode ?? result.items[0].delivery_mode,
            }}
            anonymous
          />
        </div>
      ) : (
        <div className="stack">
          <p>
            将发送一件{pick ? lanes[pick.lane || 'fun'] : category(item) || kinds[item.kind]}。
            {deliveryHint(item)}请检查图片内昵称与水印。
          </p>
          <Targets
            label="已加入且已授权"
            groups={destinations(data, item.gid)}
            selected={selected}
            change={change}
          />
        </div>
      )}
    </Modal>
  )
}

export function RateActions({ item }: { item: Material }) {
  const { data, writable, act, pending } = useRelay()
  const [mode, setMode] = useState('')
  const [method, setMethod] = useState('qwen')
  const source = data.sources.find((s) => s.gid === item.gid)
  const allowed = source?.enabled && source.models && (!images(item).length || source.images)
  const out = data.v2?.default_outbound_model === 'qwen' ? 'qwen' : 'gpt'
  const choices = {
    qwen: 'Qwen 初评',
    gpt: 'GPT 初评',
    outbound: modelLabel(out) + ' 复评',
    compare: 'Qwen 与 GPT 对照',
  }
  const titles: Fields = { manual_score: '人工评分', wrong_category: '修正分类', rescore: '重新评分' }
  const compare = method === 'compare'
  const model = method === 'outbound' ? out : compare ? 'gpt' : method
  return (
    <>
      {['like', 'dislike', 'top_tier', 'not_funny', 'needs_context'].map((signal) => (
        <button
          disabled={!writable}
          key={signal}
          onClick={() =>
            void act(
              'feedback',
              { item_id: item.id, signal },
              signal === 'needs_context' ? '记录反馈并提交上下文补充任务？' : undefined,
            )
          }
        >
          {signals[signal]}
        </button>
      ))}
      {Object.entries(titles).map(([key, title]) => (
        <button
          key={key}
          disabled={!writable || (key === 'rescore' && !allowed)}
          title={key === 'rescore' && !allowed ? '需要来源群开启相应模型和图片授权' : undefined}
          onClick={() => setMode(key)}
        >
          {title}
        </button>
      ))}
      {mode && (
        <Modal title={titles[mode]} onClose={() => !pending && setMode('')}>
          <form
            className="stack"
            onSubmit={async (e) => {
              e.preventDefault()
              const form = new FormData(e.currentTarget)
              const result =
                mode === 'rescore'
                  ? await act('rescore', {
                      ids: [item.id],
                      stage: compare ? 'compare' : method === 'outbound' ? 'outbound' : 'intake',
                      model,
                      confirmed: true,
                    })
                  : await act('feedback', {
                      item_id: item.id,
                      signal: mode,
                      note: String(form.get('note') || '').trim(),
                      ...(mode === 'manual_score'
                        ? { manual_score: Number(form.get('score')) }
                        : { corrected_category: form.get('category') }),
                    })
              if (result) setMode('')
            }}
          >
            {mode === 'rescore' ? (
              <>
                <Choice label="重评方式" value={method} options={choices} change={setMethod} />
                <p>
                  预计请求 Qwen {compare || model === 'qwen' ? 1 : 0} 次，GPT {model === 'gpt' ? 1 : 0}{' '}
                  次。GPT 计入独立额度。
                  {(method === 'qwen' || compare) && '如需核实表情用途，会再请求一次 Qwen。'}
                  仅更新评分，不会自动发送。
                </p>
              </>
            ) : (
              <>
                {mode === 'manual_score' ? (
                  <label className="field">
                    人工评分（0–100）
                    <input
                      type="number"
                      min="0"
                      max="100"
                      step="1"
                      name="score"
                      defaultValue={item.manual_score ?? 80}
                      required
                    />
                  </label>
                ) : (
                  <label className="field">
                    正确分类
                    <select name="category" required defaultValue={category(item)}>
                      {categories.map((c) => (
                        <option key={c}>{c}</option>
                      ))}
                    </select>
                  </label>
                )}
                <label className="field">
                  备注
                  <input name="note" maxLength={100} />
                </label>
              </>
            )}
            <button className="primary" disabled={!writable}>
              {mode === 'rescore' ? '确认入队' : '保存' + titles[mode]}
            </button>
          </form>
        </Modal>
      )}
    </>
  )
}
