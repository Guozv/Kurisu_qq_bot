import { useState } from 'react'
import { useQueryPath } from '../../api'
import { Badge, Empty } from '../../ui'
import { root, stamp, ms, ratio, Metrics, Choices, Reload, Wait } from './common'
import { visionModes, visionReasons } from './labels'

type Trace = {
  at: number
  group: string
  mode: string
  auto_reply: boolean
  reason: string
  quote: number
  focus: boolean
  candidates: number
  requested: number
  sent: number
  cache_hits: number
  failed: number
  lookups: number
  calls: number
  model_calls?: number
  extra_calls?: number
  elapsed_ms: number
}
export default function Vision() {
  const [days, setDays] = useState(1)
  const [scene, setScene] = useState('all')
  const [group, setGroup] = useState('')
  const groups = useQueryPath<{ items: { id: string; name: string; allowed: boolean }[] }>(root + 'groups')
  const names = new Map(groups.data?.items.filter((g) => g.allowed).map((g) => [String(g.id), g.name]))
  const args = new URLSearchParams({ days: String(days), scene })
  const scoped = ['group', 'auto'].includes(scene)
  if (scoped && group) args.set('group', group)
  const query = useQueryPath<{
    end: number
    summary: Record<string, number>
    reasons: Record<string, number>
    recent: Trace[]
  }>(root + 'vision?' + args)
  const data = query.data
  const s = data?.summary
  return (
    <>
      <div className="toolbar">
        <Choices
          label="图片统计时段"
          items={[
            [1, '24 小时'],
            [7, '7 天'],
          ]}
          value={days}
          change={setDays}
        />
        <select aria-label="会话范围" value={scene} onChange={(e) => setScene(e.target.value)}>
          <option value="all">全部会话</option>
          <option value="group">群聊</option>
          <option value="private">主人私聊</option>
          <option value="auto">主动接话</option>
        </select>
        {scoped && (
          <select aria-label="筛选群聊" value={group} onChange={(e) => setGroup(e.target.value)}>
            <option value="">全部授权群</option>
            {[...names].map(([id, name]) => (
              <option key={id} value={id}>
                {name} · {id}
              </option>
            ))}
          </select>
        )}
        <Reload query={query} />
      </div>
      {scoped && groups.isError && <Wait query={groups} />}
      {query.isError || !data || !s ? (
        <Wait query={query} />
      ) : (
        <>
          <p className="small muted">
            更新于 {stamp(data.end)} · 仅保留 7 天指标，无消息正文、图片或媒体链接。未上报的调用显示为 —。
          </p>
          {!s.total ? (
            <Empty title="当前范围暂无图片理解记录" />
          ) : (
            <>
              <section className="panel stack">
                <h2>读取概况</h2>
                <Metrics
                  values={{
                    相关对话: s.total,
                    送入图片轮次: s.with_images,
                    '候选 / 选中 / 送入': [s.candidates, s.requested, s.sent].join(' / '),
                    缓存命中率: ratio(s.cache_hits, s.requested),
                    '命中 / 请求': s.cache_hits + ' / ' + s.requested,
                    平均读取耗时: ms(s.avg_ms),
                    引用关联: s.quoted,
                    视觉焦点命中: s.focus,
                    '工具调用 / 取图': s.lookups + ' / ' + s.calls,
                    模型调用: s.model_calls,
                    额外模型调用: s.extra_calls,
                    读取失败: s.failed,
                    读取成功率: ratio(s.sent, s.requested),
                    多轮取图: s.multiple_reads,
                  }}
                />
                <div className="row">
                  {Object.entries(data.reasons).map(([code, count]) => (
                    <Badge tone="warn" key={code}>
                      {visionReasons[code] || code} · {count} 轮
                    </Badge>
                  ))}
                </div>
              </section>
              <section className="panel stack">
                <h2>单次追踪 · 最近 {data.recent.length} 轮</h2>
                {data.recent.map((r, i) => (
                  <details key={i}>
                    <summary>
                      {stamp(r.at)}　{r.group ? names.get(String(r.group)) || '群 ' + r.group : '主人私聊'}
                      {r.auto_reply ? ' · 主动接话' : ''}　
                      <Badge tone={r.reason === 'ok' ? 'ok' : 'warn'}>{visionReasons[r.reason]}</Badge>
                      　候选 {r.candidates} · 送入 {r.sent} · {ms(r.elapsed_ms)}
                    </summary>
                    <Metrics
                      values={{
                        图片来源: visionModes[r.mode],
                        引用关联图片: r.quote,
                        视觉焦点: r.focus ? '命中' : '未命中',
                        '选中 / 送入模型': r.requested + ' / ' + r.sent,
                        缓存命中: r.requested ? r.cache_hits + ' / ' + r.requested : '—',
                        读取失败: r.failed,
                        图片工具调用: r.lookups,
                        其中取图: r.calls,
                        模型调用: r.model_calls,
                        额外模型调用: r.extra_calls,
                        图片读取耗时: ms(r.elapsed_ms),
                        处理结果: visionReasons[r.reason],
                      }}
                    />
                  </details>
                ))}
              </section>
            </>
          )}
        </>
      )}
    </>
  )
}
