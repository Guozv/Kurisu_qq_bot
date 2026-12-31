import { useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Image, Link2, MessagesSquare, ContactRound } from 'lucide-react'
import { Badge } from '../ui'
import { Choices, FREQUENCY, Metrics, Toggle, stamp, useAction, type Data } from './common'
import s from './groups.module.css'

function Delay({
  label,
  value,
  range,
  disabled,
  onSave,
}: {
  label: string
  value: number
  range: number[]
  disabled: boolean
  onSave: (n: number) => void
}) {
  const [draft, change] = useState(String(value))
  return (
    <form
      className="field-row"
      onSubmit={(e) => {
        e.preventDefault()
        if (+draft !== value) onSave(+draft)
      }}
    >
      <label className={s.time}>
        <span>{label}</span>
        <input
          className={s.delay}
          aria-label={label}
          type="number"
          min={range[0]}
          max={range[1]}
          value={draft}
          required
          disabled={disabled}
          onChange={(e) => change(e.target.value)}
        />
        秒
      </label>
      {+draft !== value && <button disabled={disabled}>应用</button>}
    </form>
  )
}

function Effective({ on, reason }: { on: boolean; reason?: string }) {
  return <Badge tone={reason ? 'warn' : on ? 'ok' : 'muted'}>{reason || (on ? '生效中' : '已关闭')}</Badge>
}

function Secondary({ title, children }: { title: string; children: ReactNode }) {
  const [compact] = useState(() => window.matchMedia?.('(max-width: 640px)').matches)
  return compact ? (
    <details>
      <summary>{title}</summary>
      {children}
    </details>
  ) : (
    <>{children}</>
  )
}

export default function Chat({ data }: { data: Data }) {
  const {
    group,
    flags,
    autoreply: auto,
    stickers,
    profiles,
    backend,
    limits,
    url_auto_summary: url,
    url_auto_summary_stats: stats = {},
  } = data
  const gid = group.id
  const { disabled, submit } = useAction()
  const save = (kind: string, payload: Data) => submit('ui.group.' + kind, { group: gid, ...payload })
  const update = (changes: Data) => save('autoreply', { changes })
  const link = (changes: Data) => save('url_auto_summary', { changes })
  const freq = stickers.override.level || 'default'
  const images = stickers.override.enabled ?? true
  const [domains, setDomains] = useState<string>()
  const delay = (label: string, key: string, isUrl = false) => {
    const value = (isUrl ? url : auto)[key]
    return (
      <Delay
        key={key + value}
        label={label}
        value={value}
        range={limits[isUrl ? 'url_cooldown' : key]}
        disabled={disabled}
        onSave={(n) => (isUrl ? link : update)({ [key]: n })}
      />
    )
  }
  const chatOff = !flags.chat ? '全局聊天关闭' : undefined
  const stickerOff = !flags.sticker
    ? '表情库关闭'
    : images && !stickers.effective.enabled
      ? '全局配图关闭'
      : undefined
  return (
    <>
      <div className="between">
        <span className="small muted">仅对「{group.name}」生效 · 全局关闭时保留本群设置</span>
        <Link to="/system/features">全局开关 ↗</Link>
      </div>
      <div className={s.cards + ' ' + s.chat}>
        <section className="panel">
          <div className="between">
            <h2 className="row">
              <MessagesSquare size={17} />
              自动接话
            </h2>
            <Effective
              on={auto.enabled}
              reason={chatOff || (!flags.autoreply ? '全局接话关闭' : undefined)}
            />
          </div>
          <Toggle
            label="允许主动接话"
            checked={auto.enabled}
            disabled={disabled}
            onChange={(enabled) => update({ enabled })}
            hint="关闭后仍可通过 @ 机器人对话"
          />
          <div className="field-row">
            接话积极度
            <Choices
              label="接话积极度"
              items={{ low: '低', normal: '标准', high: '高' }}
              value={auto.level}
              disabled={disabled}
              onChange={(level) => update({ level })}
            />
          </div>
          <Secondary title={'回复冷却 ' + auto.cooldown + ' 秒 · 判断间隔 ' + auto.check_interval + ' 秒'}>
            {delay('回复冷却', 'cooldown')}
            {delay('判断间隔', 'check_interval')}
          </Secondary>
        </section>
        <section className="panel">
          <div className="between">
            <h2 className="row">
              <Image size={17} />
              聊天配图
            </h2>
            <Effective on={stickers.effective.enabled} reason={chatOff || stickerOff} />
          </div>
          <Toggle
            label="允许自动配图"
            checked={images}
            disabled={disabled}
            onChange={(enabled) => save('stickers', { enabled, level: freq })}
            hint="仅为闲聊回复配图，不增加接话次数"
          />
          <Secondary title="配图频率与表情库">
            <div className="field-row">
              配图频率
              <Choices
                label="配图频率"
                items={FREQUENCY}
                value={freq}
                disabled={disabled}
                onChange={(level) => save('stickers', { enabled: images, level })}
              />
            </div>
            <div className="field-row muted">
              当前档位<strong>{FREQUENCY[stickers.effective.level as keyof typeof FREQUENCY]}</strong>
            </div>
            <div className="field-row">
              <Link to={'/stickers?group=' + gid}>本群与共享表情 ↗</Link>
              <Link to={'/stickers/diagnostics?group=' + gid}>配图记录 ↗</Link>
            </div>
          </Secondary>
        </section>
        <section className="panel">
          <div className="between">
            <h2 className="row">
              <Link2 size={17} />
              链接自动概括
            </h2>
            <Effective
              on={url.enabled}
              reason={
                !flags.linkreader ? '全局链接阅读关闭' : !flags.url_auto_summary ? '全局概括关闭' : undefined
              }
            />
          </div>
          <Toggle
            label="自动概括群内链接"
            checked={url.enabled}
            disabled={disabled}
            onChange={(enabled) => link({ enabled })}
            hint="独立于自动接话，重复链接会跳过"
          />
          <Toggle
            label="解析 QQ 分享卡片"
            checked={url.include_share_cards}
            disabled={disabled}
            onChange={(include_share_cards) => link({ include_share_cards })}
          />
          {delay('链接冷却', 'cooldown', true)}
          <details>
            <summary>域名黑名单 · {url.blocked_domains.length}</summary>
            <div className="stack">
              <label className="field">
                每行一个域名，包含子域名
                <textarea
                  rows={4}
                  disabled={disabled}
                  value={domains ?? url.blocked_domains.join('\n')}
                  onChange={(e) => setDomains(e.target.value)}
                />
              </label>
              <button
                disabled={disabled || domains === undefined}
                onClick={async () => {
                  if (await link({ blocked_domains: domains?.split(/[\s,，;；]+/).filter(Boolean) }))
                    setDomains(undefined)
                }}
              >
                保存域名黑名单
              </button>
            </div>
          </details>
          <details>
            <summary>解析记录 · 今日发送 {stats.today_sent || 0} 次</summary>
            <Metrics
              values={{
                今日解析: stats.today_parsed || 0,
                今日模型调用: stats.today_llm_calls || 0,
                累计发送: stats.sent || 0,
                累计解析: stats.parsed || 0,
                模型调用: stats.llm_calls || 0,
                不确定: stats.uncertain || 0,
                并发跳过: stats.skipped_busy || 0,
                低质量: stats.skipped_low_quality || 0,
                权限撤销: stats.skipped_revoked || 0,
                重复: stats.skipped_duplicate || 0,
                冷却: stats.skipped_cooldown || 0,
                黑名单: stats.skipped_blocked_domain || 0,
                不可读: stats.skipped_unreadable || 0,
                模型异常: stats.skipped_llm_error || 0,
                发送失败: stats.send_failed || 0,
              }}
            />
            {stats.last_sent_at > 0 && <p>最近发送 · {stamp(stats.last_sent_at)}</p>}
            {stats.last_skip_reason && (
              <p>
                最近跳过 · {stats.last_skip_reason} · {stamp(stats.last_skip_at)}
              </p>
            )}
          </details>
        </section>
        <section className="panel">
          <div className="between">
            <h2 className="row">
              <ContactRound size={17} />
              对话与画像
            </h2>
            <Badge tone="info">{backend.effective === 'gpt' ? 'GPT' : 'DeepSeek'}</Badge>
          </div>
          <div className="field-row">
            聊天后端
            <Choices
              label="聊天后端"
              items={{ default: '跟随全局', deepseek: 'DeepSeek', gpt: 'GPT' }}
              value={backend.override}
              disabled={disabled}
              onChange={(backend) => save('backend', { backend })}
            />
          </div>
          <Toggle
            label="使用本群画像"
            checked={profiles.enabled}
            disabled={disabled}
            onChange={(enabled) => save('profiles', { enabled })}
            hint={!flags.group_profiles ? '全局画像关闭' : '已有 ' + profiles.count + ' 位成员画像'}
          />
          <Toggle
            label="自动学习新消息"
            checked={profiles.learning}
            disabled={disabled}
            onChange={(enabled) => save('learning', { enabled })}
            hint={
              !flags.group_profile_learning
                ? '全局学习暂停'
                : !profiles.enabled || !flags.group_profiles
                  ? '画像关闭，暂停学习'
                  : '人工底稿与动态信息分开保存'
            }
          />
          <div className="field-row">
            <Link to={'/groups/' + gid + '/members'}>成员画像 ↗</Link>
            <Link to={'/groups/' + gid + '/memories'}>三层记忆 ↗</Link>
            <Link to={'/groups/' + gid + '/advanced/reasoning'}>推理设置 ↗</Link>
          </div>
        </section>
      </div>
    </>
  )
}
