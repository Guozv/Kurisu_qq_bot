import { EffectiveModels } from '../system/modelCenter/EffectiveModels'
import { useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { job, useWritable } from '../api'
import { Badge, Empty, Modal, useNotify } from '../ui'
import { qwenTextNotice, qwenTextMode } from '../qwenText'
import {
  Choice,
  destinations,
  Jobs,
  kinds,
  lanes,
  modelLabel,
  models,
  Options,
  outboundModels,
  root,
  stamp,
  Status,
  Targets,
  useRelay,
} from './shared'
import type { Decision, Fields, Rule, Source } from './types'
import css from './relay.module.css'

const standard =
  '有槽点就搬，不要求笑点。看完想发给群友吐槽的发言、截图、梗图、漫画、新闻、动图或图文打包都可以。结合具体槽点、分享欲、上下文完整性和主人偏好独立评分。纯反应表情不转发，有独立梗或槽点的表情可选。只有理解内容确实需要缺失的讨论时才补上下文。'
const standards: Fields = {
  fun: standard,
  art: '只选非露骨的二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除真人照片、露骨内容、聊天截图和表情包。',
}

const portraitStandard =
  '按主要分享目的识别涩图。二次元插画、成人 Cosplay 和公开成人写真以欣赏画面为主即可，不要求笑点、专业构图或出处证明。排除普通随拍、表情和聊天截图。'
const artDefaults = new Set([
  '',
  standards.art,
  portraitStandard,
  '选非露骨的二次元插画、成人 Cosplay 和公开成人写真。按主体表现、造型、构图、光影和画质评分，无需笑点。排除生活随拍、私人影像、年龄或公开属性存疑的敏感照片、聊天截图和表情包。',
  '只选二次元插画，按画面质量、构图和创意评分，不要求有笑点。排除聊天截图和表情包。',
])

function SourceModal({
  gid,
  source,
  history,
  close,
}: {
  gid: string
  source?: Source
  history: boolean
  close: () => void
}) {
  const { act, group, writable, pending } = useRelay()
  const [consent, setConsent] = useState(false)
  const [text, setText] = useState(source?.models || false)
  const [redact, setRedact] = useState(source?.redact_text ?? false)
  const [images, setImages] = useState(source?.images || false)
  const [count, setCount] = useState('50')
  return (
    <Modal title={history ? '补拉历史消息' : '采集授权'} onClose={() => !pending && close()}>
      <div className="stack">
        <strong>{group(gid, true)}</strong>
        {source && <EffectiveModels scope={'source:' + gid} tasks={['relay.intake']} />}
        {history ? (
          <>
            <p>历史仅用于审阅、盲测与试运行，已授权的素材可能自动评分。不会自动转发。</p>
            <Choice
              label="消息数量"
              options={Object.fromEntries([50, 100, 200, 500].map((n) => [n, '最近 ' + n + ' 条']))}
              value={count}
              change={setCount}
            />
            <button
              className="primary"
              disabled={!writable}
              onClick={async () => {
                if (await act('backfill', { gid, count: Number(count) })) close()
              }}
            >
              开始补拉
            </button>
          </>
        ) : (
          <>
            <p>
              采集合并转发与纯图片，暂存最多 72
              小时。仅在理解素材需要时临时提取关联讨论。变更采集授权会停用相关规则。
            </p>
            <label>
              <input
                type="checkbox"
                checked={text}
                onChange={(e) => {
                  setText(e.target.checked)
                  if (!e.target.checked) setImages(false)
                }}
              />
              允许向 Qwen 与 GPT 发送文字
            </label>
            {text && (
              <>
                {source ? (
                  <p>本来源 Qwen 文字 · {qwenTextMode(redact)}。可在来源群列表单独切换。</p>
                ) : (
                  <Choice
                    label="本来源 Qwen 文字"
                    options={{ raw: '原文', redacted: '脱敏' }}
                    value={redact ? 'redacted' : 'raw'}
                    change={(v) => setRedact(v === 'redacted')}
                  />
                )}
                <p className="small warn-text">{qwenTextNotice} GPT 与目标群匿名转发策略不变。</p>
              </>
            )}
            <label>
              <input
                type="checkbox"
                checked={images}
                disabled={!text}
                onChange={(e) => setImages(e.target.checked)}
              />
              允许向 Qwen 与 GPT 发送图片
            </label>
            <p className="warn-text">
              模型授权后可能自动评分。图中头像、昵称和水印无法保证去除，请核对外发范围。
            </p>
            <label>
              <input type="checkbox" checked={consent} onChange={(e) => setConsent(e.target.checked)} />
              已告知群成员采集和跨群使用范围，并取得授权
            </label>
            <button
              className="primary"
              disabled={!writable || !consent}
              onClick={async () => {
                if (
                  await act('source', {
                    gid,
                    enabled: true,
                    models: text,
                    images,
                    rev: source?.rev || 0,
                    ...(!source && text ? { redact_text: redact } : {}),
                    confirmed: consent,
                  })
                )
                  close()
              }}
            >
              {source?.enabled ? '保存授权' : '确认开启'}
            </button>
          </>
        )}
      </div>
    </Modal>
  )
}
export function Sources({ search, change }: { search: string; change: (v: string) => void }) {
  const { data, act, group, writable } = useRelay()
  const groupsWrite = useWritable('groups')
  const [editing, setEditing] = useState<{ gid: string; source?: Source; history: boolean }>()
  const [busy, setBusy] = useState(false)
  const client = useQueryClient()
  const notify = useNotify()
  const rows = data.groups.filter(
    (g) =>
      (g.joined || data.sources.some((s) => s.gid === g.id)) &&
      group(g.id, true).toLowerCase().includes(search.trim().toLowerCase()),
  )
  async function refresh() {
    if (!groupsWrite || !writable || busy) return
    setBusy(true)
    try {
      await job('ui.refresh', { kind: 'groups', force: true }, { confirm: '从 QQ 刷新群目录？' })
      await client.invalidateQueries({ queryKey: [root] })
      notify('群目录已更新')
    } catch (error) {
      notify((error as Error).message, 'error')
    } finally {
      setBusy(false)
    }
  }
  return (
    <>
      <div className="between">
        <input
          type="search"
          placeholder="搜索群名或群号"
          aria-label="搜索来源群"
          value={search}
          onChange={(e) => change(e.target.value)}
        />
        <button disabled={!writable || !groupsWrite || busy} onClick={refresh}>
          刷新群目录
        </button>
      </div>
      <p className="muted">
        开启或修改授权前，请先刷新群目录，并在 5 分钟内确认。开启采集不会授权机器人在群内聊天。
        {qwenTextNotice} 逐来源切换仅影响 Qwen 文字，不改变 GPT、图片授权或目标群匿名转发策略。
      </p>
      <div className="panel">
        {rows.map((g) => {
          const gid = g.id
          const s = data.sources.find((s) => s.gid === gid)
          const name = group(gid, true)
          return (
            <div className="field-row" key={gid}>
              <div>
                <div className="row">
                  <strong>{name}</strong>
                  <Badge tone={g.joined && s?.enabled ? 'ok' : 'muted'}>
                    {!g.joined ? '待核对成员身份' : s?.enabled ? '采集中' : s ? '已暂停' : '未开启'}
                  </Badge>
                </div>
                <p className="muted small">
                  {g.allowed ? '已授权群' : '仅采集'} · 模型外发{' '}
                  {s?.models ? (s.images ? '文字与图片' : '仅文字') : '关闭'} {s?.report}
                  {s && ' · Qwen 文字 ' + qwenTextMode(s.redact_text)}
                </p>
              </div>
              <div className="row">
                {s && (
                  <button
                    disabled={!writable || !g.joined}
                    onClick={() =>
                      void act(
                        'source_text',
                        {
                          gid,
                          rev: s.rev,
                          text_rev: s.text_rev ?? 0,
                          redact_text: !s.redact_text,
                          confirmed: true,
                        },
                        `将「${name}」的 Qwen 文字切换为${qwenTextMode(!s.redact_text)}？${qwenTextNotice} 不改变采集与发送授权。`,
                      )
                    }
                  >
                    Qwen 改用{qwenTextMode(!s.redact_text)}
                  </button>
                )}
                {g.joined && (
                  <button disabled={!writable} onClick={() => setEditing({ gid, source: s, history: false })}>
                    {s?.enabled ? '管理授权' : '开启采集'}
                  </button>
                )}
                {s?.enabled && (
                  <>
                    <button
                      disabled={!writable || !g.joined}
                      onClick={() => setEditing({ gid, source: s, history: true })}
                    >
                      补拉历史
                    </button>
                    <button
                      disabled={!writable}
                      onClick={() =>
                        void act(
                          'source',
                          {
                            gid,
                            rev: s.rev,
                            enabled: false,
                            models: s.models,
                            images: s.images,
                            confirmed: true,
                          },
                          '暂停 ' + name + ' 的采集，将停用相关规则并取消待发消息，保留已有素材。确认继续？',
                        )
                      }
                    >
                      暂停采集
                    </button>
                  </>
                )}
                {s && (
                  <button
                    disabled={!writable}
                    className="danger"
                    onClick={() =>
                      void act(
                        'clear',
                        { gid, rev: s.rev, confirmed: true },
                        '撤销 ' + name + ' 的授权并永久删除该群全部素材？',
                      )
                    }
                  >
                    撤权并清空
                  </button>
                )}
              </div>
            </div>
          )
        })}
        {!rows.length && <Empty title="没有匹配的来源群" />}
      </div>
      {editing && <SourceModal {...editing} close={() => setEditing(undefined)} />}
      <Jobs />
    </>
  )
}

function RuleEditor({ rule: r, close }: { rule?: Rule; close: () => void }) {
  const { data, group, act, writable, pending } = useRelay()
  const [lane, setLane] = useState(r?.lane || 'fun')
  const [model, setModel] = useState(r?.model || data.blind.model || 'qwen')
  const [sources, setSources] = useState(r?.sources || [])
  const [targets, setTargets] = useState(r?.targets || [])
  const [enabled, setEnabled] = useState(!!r?.enabled)
  const [ocr, setOcr] = useState(r?.image_ocr ?? true)
  const [portraits, setPortraits] = useState(r?.lane === 'art' && !!r.art_portraits)
  const [albums, setAlbums] = useState(portraits && !!r?.art_albums)
  const [outbound, setOutbound] = useState(r?.outbound_model || data.v2.default_outbound_model)
  const [intake, setIntake] = useState(String(r?.intake_threshold ?? 50))
  const [intakeOnly, setIntakeOnly] = useState(
    r?.lane === 'art' && !!r.art_intake_only && outbound !== 'manual',
  )
  const [drafts, setDrafts] = useState({
    ...standards,
    [r?.lane || 'fun']:
      r?.lane === 'art' && artDefaults.has(r.standard?.trim() || '')
        ? portraits
          ? portraitStandard
          : standards.art
        : (r?.standard ?? standard),
  })
  function changePortraits(value: boolean) {
    setPortraits(value)
    if (!value) setAlbums(false)
    if (artDefaults.has(drafts.art.trim())) {
      setDrafts({ ...drafts, art: value ? portraitStandard : standards.art })
    }
  }
  const [thresholds, setThresholds] = useState<Fields>({
    fun: '75',
    art: '70',
    [r?.lane || 'fun']: String(r?.threshold ?? 75),
  })
  const [error, setError] = useState('')
  const lists = {
    include: '只看 QQ 号',
    exclude: '排除 QQ 号',
    keywords: '包含关键词',
    blocked: '屏蔽关键词',
    domains: '允许域名',
  }
  const keys = Object.keys(lists) as (keyof typeof lists)[]
  const allowed = !data.blind.running && model === data.blind.model && (!r || lane === (r.lane || 'fun'))
  const numbers = [
    ['max_auto_age_hours', '最大年龄（小时）', r?.max_auto_age_hours ?? 6, 1, 72],
    ['repeats', '最少出现次数', r?.repeats ?? 0, 0, 999],
    ['delay', '发送延迟（秒）', r?.delay ?? 60, 60, 3600],
    ['hourly', '每群每小时批次', r?.hourly ?? 6, 1, 30],
  ] as const
  return (
    <Modal
      wide
      title={r ? (writable || pending ? '编辑规则' : '查看规则') : '新建规则'}
      onClose={() => !pending && close()}
    >
      <form
        className="stack"
        onSubmit={async (e) => {
          e.preventDefault()
          const form = new FormData(e.currentTarget)
          if (!sources.length || !targets.length) return setError('请分别勾选来源群和目标群。')
          if (sources.some((id) => targets.includes(id))) return setError('来源群和目标群不能重叠。')
          const gpt_images = model === 'qwen' && ocr && form.has('gpt_images')
          if (
            (lane === 'art' || gpt_images) &&
            !sources.every((id) => data.sources.some((s) => s.gid === id && s.models && s.images))
          )
            return setError('请先为所有来源群授权模型筛选及图片外发。')
          const rule = {
            ...Object.fromEntries(form),
            id: r?.id || '',
            rev: r?.rev || 0,
            lane,
            model,
            sources,
            targets,
            enabled: allowed && enabled,
            image_ocr: ocr,
            gpt_images,
            context_enabled: form.has('context_enabled'),
            preferences_enabled: form.has('preferences_enabled'),
            ...(lane === 'art' ? { art_intake_only: intakeOnly } : {}),
            outbound_model: outbound,
            intake_threshold: Number(intake),
            art_portraits: lane === 'art' && portraits,
            art_albums: lane === 'art' && albums,
            kinds: lane === 'art' ? (albums ? ['image', 'forward'] : ['image']) : form.getAll('kinds'),
            threshold: Number(thresholds[lane]),
            ...Object.fromEntries(
              keys.map((key) => [
                key,
                String(form.get(key))
                  .split(/[,，\n]/)
                  .map((v) => v.trim())
                  .filter(Boolean),
              ]),
            ),
            ...Object.fromEntries(numbers.map(([key]) => [key, Number(form.get(key))])),
          }
          if (
            await act(
              'rule',
              { rule, confirmed: true },
              rule.enabled
                ? '保存并启用自动转发至 ' + targets.map((t) => group(t, true)).join('、') + '？'
                : undefined,
            )
          )
            close()
        }}
      >
        {r && <EffectiveModels scope={'rule:' + r.id} tasks={['relay.outbound']} />}
        <fieldset className={'stack ' + css.settings} disabled={!writable}>
          <div className={css.grid}>
            <label className="field">
              规则名称
              <input required name="name" defaultValue={r?.name} maxLength={48} />
            </label>
            <label className="field">
              精选分类
              <Choice
                label="精选分类"
                options={lanes}
                value={lane}
                change={(v) => {
                  setLane(v)
                  setIntakeOnly(false)
                  setTargets([])
                  setEnabled(false)
                  setError('')
                  if (!r) setOcr(v !== 'art')
                }}
              />
            </label>
          </div>
          <p className="muted">切换分类会清空目标群并关闭自动转发。</p>
          {lane === 'art' && (
            <div className="stack">
              <label>
                <input
                  type="checkbox"
                  checked={portraits}
                  onChange={(e) => changePortraits(e.target.checked)}
                />
                同时接收成人 Cosplay 和公开成人写真
              </label>
              <label>
                <input
                  type="checkbox"
                  disabled={!portraits}
                  checked={albums}
                  onChange={(e) => setAlbums(e.target.checked)}
                />
                允许合并转发中的单图或多图（可含聊天）
              </label>
              <p className="small muted">
                默认只收非露骨的二次元插画。普通作品无需提供出处或年龄证明。排除未成年人性化描绘、偷拍、私密影像泄露和露骨内容。打包图集只发全部原图，不含聊天文字。待核素材不能投递。请为每个来源群授权图片外发并使用视觉模型，投递仅限已授权的目标群。
              </p>
              <label>
                <input
                  type="checkbox"
                  name="art_intake_only"
                  checked={intakeOnly}
                  disabled={outbound === 'manual'}
                  onChange={(e) => setIntakeOnly(e.target.checked)}
                />
                仅初评分类
              </label>
              <p className="small muted">
                {outbound === 'manual'
                  ? '人工审核与仅初评分类不能同时启用。如需切换，请先更改出库方式。'
                  : '初评确认属于涩图且符合接收范围即可通过，不再复评，分数仅供参考。仍保留表情预检、授权检查、去重和限流。'}
              </p>
              {intakeOnly && (
                <p className="small muted">
                  仅对新素材生效。旧分数和复评标准会保留，不参与自动筛选。人工补发仍按原规则执行。
                </p>
              )}
            </div>
          )}
          <div className={css.grid}>
            <Targets
              label="来源群"
              selected={sources}
              change={setSources}
              groups={Object.fromEntries(
                data.sources.map((s) => [s.gid, group(s.gid, true) + (s.enabled ? '' : '（暂停）')]),
              )}
            />
            <Targets label="目标群" selected={targets} change={setTargets} groups={destinations(data)} />
            <label className="field">
              筛选模型
              <Choice
                label="筛选模型"
                options={models}
                value={model}
                change={(v) => {
                  setModel(v)
                  setEnabled(false)
                }}
              />
            </label>
            <label className="field">
              出库方式
              <select
                name="outbound_model"
                value={outbound}
                disabled={intakeOnly}
                onChange={(e) => setOutbound(e.target.value)}
              >
                <Options values={outboundModels} />
              </select>
            </label>
          </div>
          <div className={css.fields}>
            <label className="field">
              最终发送门槛
              <input
                required
                type="number"
                min="1"
                max="100"
                name="threshold"
                disabled={intakeOnly}
                value={thresholds[lane]}
                onChange={(e) => setThresholds({ ...thresholds, [lane]: e.target.value })}
              />
            </label>
            <label className="field">
              初筛门槛
              <input
                required
                type="number"
                name="intake_threshold"
                min="0"
                max="100"
                disabled={intakeOnly}
                value={intake}
                onChange={(e) => setIntake(e.target.value)}
              />
            </label>
            {numbers.map(([key, label, value, min, max]) => (
              <label className="field" key={key}>
                {label}
                <input required type="number" name={key} defaultValue={value} min={min} max={max} />
              </label>
            ))}
            <label className="field">
              北京时间起
              <input type="time" required name="start" defaultValue={r?.start || '00:00'} />
            </label>
            <label className="field">
              结束（同值全天）
              <input type="time" required name="end" defaultValue={r?.end || '00:00'} />
            </label>
          </div>
          <div className="row">
            <label>
              <input type="checkbox" name="context_enabled" defaultChecked={r?.context_enabled ?? true} />
              按需补充上下文
            </label>
            <label>
              <input
                type="checkbox"
                name="preferences_enabled"
                defaultChecked={r?.preferences_enabled ?? true}
              />
              参考审美偏好
            </label>
            <label>
              <input type="checkbox" checked={ocr} onChange={(e) => setOcr(e.target.checked)} />
              本地图片 OCR
            </label>
            {model === 'qwen' && ocr && (
              <label>
                <input type="checkbox" name="gpt_images" defaultChecked={r?.gpt_images} />
                Qwen 仅支持文字时允许 GPT 处理纯图
              </label>
            )}
          </div>
          <p className="warn-text">
            {ocr ? '本地 OCR 可能漏掉敏感文字。' : '已关闭图中文字识别和敏感文字拦截，无法使用 GPT 兜底。'}
            每轮最多抽样 5 张预览。打包的屎匿名整包发送，涩图只发全部原图，可能包括模型没有看到的图片。
          </p>
          <label className="field">
            自然语言筛选标准
            <textarea
              rows={4}
              name="standard"
              maxLength={600}
              value={drafts[lane]}
              onChange={(e) => setDrafts({ ...drafts, [lane]: e.target.value })}
            />
          </label>
          {lane !== 'art' && (
            <div className="row">
              素材类型（留空不限）
              {Object.entries(kinds).map(([k, v]) => (
                <label key={k}>
                  <input
                    type="checkbox"
                    name="kinds"
                    value={k}
                    defaultChecked={r?.lane !== 'art' && r?.kinds?.includes(k)}
                  />
                  {v}
                </label>
              ))}
            </div>
          )}
          <p className="muted">多项用逗号分隔。关键词命中任一即可，屏蔽词优先。</p>
          <div className={css.fields}>
            {keys.map((k) => (
              <label key={k} className="field">
                {lists[k]}
                <input name={k} defaultValue={r?.[k]?.join('，')} />
              </label>
            ))}
          </div>
          <label>
            <input
              type="checkbox"
              disabled={!allowed}
              checked={allowed && enabled}
              onChange={(e) => setEnabled(e.target.checked)}
            />
            保存后启用自动转发（须完成盲测并选定此模型）
          </label>
          {error && (
            <p className="danger-text" role="alert">
              {error}
            </p>
          )}
        </fieldset>
        {(writable || pending) && (
          <button className="primary" disabled={!writable}>
            保存规则
          </button>
        )}
      </form>
    </Modal>
  )
}

function DecisionLine({ row: d }: { row: Decision }) {
  const { group } = useRelay()
  return (
    <div>
      <div className="row">
        <Status value={d.status} />
        <strong>{d.rule}</strong>
        {d.reason}
      </div>
      <p className="small muted">
        {[
          stamp(d.at),
          group(d.gid),
          lanes[d.lane],
          d.count + ' 条',
          modelLabel(d.model),
          d.code === 'legacy' ? '评分未记录' : d.score == null ? '未评分' : d.score + ' 分',
          d.threshold != null ? '门槛 ' + d.threshold : '',
        ]
          .filter(Boolean)
          .join(' · ')}
      </p>
    </div>
  )
}
export function Decisions() {
  const { data } = useRelay()
  const [params, select] = useSearchParams()
  const rule = params.get('rule') || ''
  const choices: Fields = { '': '全部规则' }
  for (const r of data.decisions) choices[r.rule_id] = r.rule
  for (const r of data.rules) choices[r.id] = r.name
  const rows = data.decisions.filter((r) => !rule || r.rule_id === rule)
  return (
    <>
      <div className="between">
        <Choice
          label="按规则查看"
          options={choices}
          value={rule}
          change={(v) => select(v ? { rule: v } : {})}
        />
        <span className="small muted">最近 100 批正式筛选中匹配 {rows.length} 批 · 北京时间</span>
        <Link to="/relay/deliveries">查看实际投递</Link>
      </div>
      <section className="panel">
        {rows.map((d, i) => (
          <div className="field-row" key={i}>
            <DecisionLine row={d} />
          </div>
        ))}
        {!rows.length && <Empty title="暂无正式筛选记录" />}
      </section>
    </>
  )
}
export function Rules() {
  const { data, writable, act, group } = useRelay()
  const [editing, setEditing] = useState<Rule | null>()
  const names = (ids: string[]) => ids.map((id) => group(id)).join('、')
  return (
    <>
      <div className="between">
        <span className="muted">
          {data.blind.model ? '试运行可能调用模型评分，不会投递。' : '未选定正式模型，试运行仅检查本地条件。'}
        </span>
        <button className="primary" disabled={!writable} onClick={() => setEditing(null)}>
          新建规则
        </button>
      </div>
      {data.rules.map((r) => {
        const ref = { id: r.id, rev: r.rev }
        const route = names(r.sources) + ' → ' + names(r.targets)
        const latest = data.decisions.find((d) => d.rule_id === r.id)
        const valid =
          !data.blind.running &&
          data.blind.model === r.model &&
          r.sources.every((id) =>
            data.sources.some((s) => s.gid === id && s.enabled && s.models && (r.lane !== 'art' || s.images)),
          )
        return (
          <section key={r.id} className="panel stack">
            <div className="between">
              <div className="row">
                <h3>{r.name}</h3>
                <Badge>{lanes[r.lane || 'fun']}</Badge>
                <Badge tone={r.enabled ? 'ok' : 'muted'}>{r.enabled ? '已启用' : '已停用'}</Badge>
              </div>
              <div className="row">
                <button
                  disabled={!writable}
                  onClick={() =>
                    void act('trial', ref, '试运行「' + r.name + '」？可能调用模型，不会实际发送。')
                  }
                >
                  试运行
                </button>
                <button onClick={() => setEditing(r)}>{writable ? '编辑' : '查看规则'}</button>
                <button
                  disabled={!writable || (!r.enabled && !valid)}
                  onClick={() =>
                    void act(
                      'rule',
                      { rule: { ...r, enabled: !r.enabled }, confirmed: true },
                      (r.enabled ? '停用' : '启用') + '「' + r.name + '」自动转发 ' + route + '？',
                    )
                  }
                >
                  {r.enabled ? '停用' : '启用'}
                </button>
                <button
                  className="danger"
                  disabled={!writable}
                  onClick={() =>
                    void act('remove', { ...ref, confirmed: true }, '删除规则「' + r.name + '」？')
                  }
                >
                  删除
                </button>
              </div>
            </div>
            <div>
              <strong>{route}</strong>
              {r.lane === 'art' && (
                <p className="muted small">
                  {r.art_portraits ? '接收二次元插画、成人 Cosplay 和公开成人写真' : '仅接收二次元插画'}
                  {r.art_portraits && r.art_albums && ' · 允许打包图集，仅发全部原图'}
                </p>
              )}
              <p className="muted small">
                {modelLabel(r.model)} ·{' '}
                {r.lane === 'art' && r.art_intake_only
                  ? '仅初评分类 · 分数仅供参考'
                  : `复评 ${modelLabel(r.outbound_model || data.v2.default_outbound_model)} · 门槛 ${r.intake_threshold ?? 50} / ${r.threshold}`}
                {' · '}OCR {r.image_ocr === false ? '关' : '开'} · 延迟 {r.delay} 秒 · 每小时 {r.hourly} 批
              </p>
            </div>
            <div className="between">
              {latest ? <DecisionLine row={latest} /> : <span className="muted">暂无正式筛选记录</span>}
              <Link to={'/relay/decisions?rule=' + encodeURIComponent(r.id)}>筛选记录</Link>
            </div>
          </section>
        )
      })}
      {!data.rules.length && <Empty title="还没有转发规则" detail="可分别为「屎」和「涩图」指定目标群。" />}
      {editing !== undefined && (
        <RuleEditor rule={editing || undefined} close={() => setEditing(undefined)} />
      )}
      <Jobs />
    </>
  )
}
