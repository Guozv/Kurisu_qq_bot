import { useState } from 'react'
import { Badge, Empty } from '../ui'
import { Line, type Row, View, stamp, useAction, Pager } from './common'
import css from './agent.module.css'

const labels: Record<string, string> = {
  checked: '已核验',
  expired: '资料失效',
  blocked: '等待上游',
  ready: '待核对',
  ok: '成功',
  failed: '失败',
  timeout: '超时',
  skipped: '复用或跳过',
  denied: '授权失效',
  pending: '待确认',
  invalid: '参数有误',
  error: '异常',
  unsupported: '证据不足',
  missing: '资料缺失',
  network: '连接中断',
  unavailable: '来源不可用',
  permission: '权限不足',
  uncertain: '待核对回执',
}
const title: Record<string, string> = {
  read_hub: '查询教务',
  read_file: '读取文件',
  read_mail: '读取邮件',
  list_agent_tasks: '查看任务',
  list_ddl: '查询日程',
  plan_work: '建立计划',
  revise_work: '修订计划',
  verify_work: '核对依据',
  resume_work: '恢复任务',
  discover_tools: '查找工具',
  search_public: '搜索公开资料',
}
function Plan({ item: r }: { item: Row }) {
  const action = useAction()
  const [selecting, select] = useState(false)
  const [offset, move] = useState(0)
  const stats = r.stats || {}
  const update = (op: string, ask: string, extra: Row = {}) =>
    action.send('work', { id: r.id, version: r.version, action: op, confirmed: true, ...extra }, { ask })
  return (
    <section className="panel stack">
      <Line
        title={<strong>{r.title}</strong>}
        detail={
          stamp(r.updated) +
          ' · ' +
          (r.project ? '项目 #' + r.project : '通用项目') +
          ' · 已关联 ' +
          r.files +
          ' 份资料'
        }
      >
        <Badge tone={r.paused ? 'warn' : 'accent'}>
          {r.paused ? '接续已暂停' : r.verified + ' / ' + r.steps.length + ' 已核验'}
        </Badge>
      </Line>
      <progress
        className={css.workProgress}
        max={r.steps.length}
        value={r.verified}
        aria-label={r.title + ' 核验进度'}
      />
      {r.missing_files > 0 && (
        <div className="warn-text">有 {r.missing_files} 份原资料已失效，需重新关联后核对。</div>
      )}
      <dl className={css.workMetrics} aria-label="上次执行统计">
        {[
          ['耗时', stats.ms != null ? (stats.ms / 1000).toFixed(1) + ' 秒' : '—'],
          ['GPT 请求', stats.requests ?? '—'],
          ['工具调用', stats.calls ?? '—'],
          ['重排 / 重试', (stats.replans ?? '—') + ' / ' + (stats.retries ?? '—')],
          ['独立复核', stats.reviews ?? '—'],
          ['验收等级', stats.level != null ? 'L' + stats.level : '—'],
        ].map(([key, value]) => (
          <div key={key}>
            <dt>{key}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
      {Object.entries(r.failures || {}).map(([tool, code]) => (
        <div key={tool} className="muted small">
          {title[tool] || tool} · {labels[String(code)] || '未完成'}，已保留其他进度。
        </div>
      ))}
      {r.steps.map((step: Row) => (
        <Line
          key={step.step}
          title={step.step + '. ' + step.label}
          detail={[
            step.after.length ? '依赖步骤 ' + step.after.join('、') : '',
            title[step.tool] || step.tool,
            step.state === 'checked' && !step.fresh ? '沿用历史进度' : '',
            step.archived ? '使用留档' : '',
            stamp(step.checked_at),
          ]
            .filter((s) => s && s !== '—')
            .join(' · ')}
        >
          <Badge
            tone={
              step.state === 'checked'
                ? 'ok'
                : step.state === 'expired'
                  ? 'danger'
                  : step.state === 'ready'
                    ? 'warn'
                    : 'muted'
            }
          >
            {labels[step.state]}
          </Badge>
          <button
            disabled={action.disabled}
            onClick={() => update('redo', '下次继续时重新核对此项和依赖它的步骤？', { step: step.step })}
          >
            重查此项
          </button>
        </Line>
      ))}
      {!!r.traces.length && (
        <details>
          <summary>工具调用记录</summary>
          {[...r.traces]
            .sort((a, b) => a.sequence - b.sequence)
            .map((t: Row) => (
              <Line key={t.sequence} title={title[t.tool] || t.tool} detail={t.ms + ' ms'}>
                {labels[t.status] || t.status}
              </Line>
            ))}
        </details>
      )}
      <div className="row">
        <button
          disabled={action.disabled}
          onClick={() =>
            update(
              r.paused ? 'resume' : 'pause',
              r.paused
                ? '允许在主人私聊中继续这项工作？'
                : '暂停后私聊将无法恢复此进度，已有定时任务照常运行。',
            )
          }
        >
          {r.paused ? '恢复接续' : '暂停接续'}
        </button>
        <button disabled={action.disabled} onClick={() => select(!selecting)}>
          {selecting ? '收起资料' : '补充资料'}
        </button>
        <button
          disabled={action.disabled}
          onClick={() => update('remove', '仅清除此进度？关联原件、私聊记录和周期任务仍会保留。')}
        >
          清除进度
        </button>
      </div>
      {selecting && (
        <View path={'documents?project=' + r.project + '&offset=' + offset}>
          {(d) => (
            <>
              {d.items
                .filter((f: Row) => f.status === 'ready')
                .map((f: Row) => (
                  <Line key={f.id} title={f.name} detail={stamp(f.uploaded)}>
                    <button
                      disabled={action.disabled}
                      onClick={() =>
                        update('attach', '关联当前版本供本任务读取？文件有效期不变。', {
                          file: f.id,
                          file_version: f.version,
                        })
                      }
                    >
                      关联此版本
                    </button>
                  </Line>
                ))}
              {!d.items.some((f: Row) => f.status === 'ready') && <Empty title="本页暂无可关联的资料" />}
              <Pager offset={offset} move={move} more={offset + 30 < d.total} size={30} total={d.total} />
            </>
          )}
        </View>
      )}
    </section>
  )
}
export default function Work() {
  const a = useAction()
  return (
    <View path="work">
      {(d) => (
        <div className="stack">
          <p className="muted">
            保留最近 7 天的私聊进度，最多 32 项。在 QQ
            说「继续上次的任务」即可接续。这里的操作不会更改定时任务或发送消息。
          </p>
          {d.items.map((row: Row) => (
            <Plan key={row.id + '-' + row.version} item={row} />
          ))}
          {!d.items.length && <Empty title="暂无私聊任务进度" />}
          {d.methods.length > 0 && (
            <section className="panel stack">
              <h3>可复用的方法</h3>
              {d.methods.map((m: Row, i: number) => (
                <Line
                  key={i}
                  title={(title[m.tool] || m.tool) + ' → ' + (title[m.alternative] || m.alternative)}
                  detail={
                    (labels[m.code] || m.code) +
                    ' · 成功 ' +
                    m.successes +
                    ' 次 · 失败 ' +
                    m.failures +
                    ' 次 · ' +
                    stamp(m.at)
                  }
                >
                  <button
                    disabled={a.disabled}
                    onClick={() =>
                      a.send(
                        'work',
                        { ...m, action: 'forget_method', confirmed: true },
                        { ask: '移除此方法经验？' },
                      )
                    }
                  >
                    忘记方法
                  </button>
                </Line>
              ))}
            </section>
          )}
        </div>
      )}
    </View>
  )
}
