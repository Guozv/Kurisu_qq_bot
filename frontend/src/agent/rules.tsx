import { useState } from 'react'
import { Choices, epoch, Field, local, type Row, stamp, Text } from './common'
import css from './agent.module.css'

const categories: Record<string, string> = {
  web: '指定网页',
  search: '公开搜索',
  github: 'GitHub',
  papers: 'arXiv 论文',
  gmail: 'Gmail',
  ddl: '个人 DDL',
  health: '服务健康',
  site: '登录网站',
  project: '私人项目资料',
  link: '关联任务',
}
const columns: Record<string, string> = {
  notice: '教务通知',
  timetable: '个人课表',
  exam: '考试安排',
  grade: '成绩',
  credit: '学分',
}
const targets: Record<string, string> = {
  web: '公开网址',
  search: '公开搜索词',
  github: '组织名/仓库名',
  papers: '论文关键词或编号',
  gmail: 'Gmail 筛选条件',
}
const events: Record<string, string> = {
  release: '发行版',
  tag: '标签',
  commit: '仓库提交',
  major: '主版本',
  breaking: '不兼容更新',
  file: '文件提交',
  keyword: '发布关键词',
}
export const modes: Record<string, string> = { watch: '变化时通知', report: '定时报告', remind: '定时提醒' }
const days: Record<string, string> = {
  '': '全部在办',
  today: '执行当天',
  tomorrow: '执行次日',
  day_after: '执行后天',
  date: '指定日期',
}
export function sourceLabel(s: Row, options: Row) {
  const target =
    s.kind === 'site'
      ? [options.accounts?.find((a: Row) => a.id === s.account)?.name || '原账号', columns[s.target]].join(
          ' · ',
        )
      : s.kind === 'project'
        ? options.projects?.find((p: Row) => String(p.id) === s.target)?.name || '原项目不可用'
        : s.kind === 'ddl'
          ? days[s.target] || s.target
          : s.target === 'abnormal'
            ? '仅异常'
            : s.target
  return [categories[s.kind], target, events[s.event], s.path, s.keyword].filter(Boolean).join(' · ')
}
export function Rule({ data, options }: { data: Row; options: Row }) {
  const s = data.spec
  return (
    <div className="stack">
      <Text>{data.description || s.objective}</Text>
      {s.objective && (
        <>
          <div>完成条件 · {s.condition}</div>
          <div>
            {stamp(s.starts)} 至 {stamp(s.ends)} · 常规每 {s.normal_minutes} 分钟，截止前 48 小时每{' '}
            {s.fast_minutes} 分钟
          </div>
          {s.sources.map((src: Row, i: number) => (
            <div key={i}>{sourceLabel(src, options)}</div>
          ))}
          {s.links.map((link: Row) => (
            <div key={link.id}>
              只读关联 · {options.links?.find((v: Row) => v.id === link.id)?.title || link.id} · 版本{' '}
              {link.version}
            </div>
          ))}
        </>
      )}
      {data.times?.length > 0 && (
        <div className="small muted">接下来执行 · {data.times.slice(0, 5).map(stamp).join('、')}</div>
      )}
      {data.estimate && <div className="small muted">{data.estimate}</div>}
    </div>
  )
}

export function Sources({
  value,
  onChange,
  options,
  goal = false,
}: {
  value: Row[]
  onChange: (sources: Row[]) => void
  options: Row
  goal?: boolean
}) {
  const kinds: string[] = goal
    ? options.kinds
    : Object.keys(categories).filter((k) => !['project', 'link'].includes(k))
  const accounts = options.accounts.filter((a: Row) => a.status === 'active' || (!goal && !a.status))
  const max = goal ? 8 : 5
  return (
    <div className="stack">
      <div className="between">
        <strong>
          授权来源 · {value.length} / {max}
        </strong>
        <button
          type="button"
          disabled={value.length >= max}
          onClick={() => onChange([...value, { kind: kinds.includes('web') ? 'web' : kinds[0], target: '' }])}
        >
          增加来源
        </button>
      </div>
      {value.map((s, i) => {
        const kind = s.kind
        const update = (patch: Row, replace = false) =>
          onChange(value.map((v, n) => (i === n ? (replace ? patch : { ...v, ...patch }) : v)))
        const allowed = accounts.find((a: Row) => a.id === s.account)?.targets || []
        return (
          <section key={i} className="panel stack">
            <div className="between">
              <select
                aria-label={'来源类型 ' + (i + 1)}
                value={kind}
                onChange={(e) =>
                  update(
                    {
                      kind: e.target.value,
                      target: '',
                      ...(e.target.value === 'github' ? { event: 'release' } : {}),
                    },
                    true,
                  )
                }
              >
                {kinds.map((k) => (
                  <option value={k} key={k}>
                    {categories[k]}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="quiet"
                onClick={() => onChange(value.filter((_, n) => n !== i))}
              >
                移除来源
              </button>
            </div>
            <div className={css.grid}>
              {targets[kind] && (
                <Field title={targets[kind]}>
                  <input
                    required
                    type={kind === 'web' ? 'url' : 'text'}
                    value={s.target}
                    onChange={(e) => update({ target: e.target.value })}
                  />
                </Field>
              )}
              {kind === 'site' && (
                <>
                  <Field title="网站账号">
                    <select
                      required
                      value={s.account || ''}
                      onChange={(e) => update({ account: e.target.value, target: '' })}
                    >
                      <option value="">请选择已授权账号</option>
                      {accounts.map((a: Row) => (
                        <option value={a.id} key={a.id}>
                          {a.name}
                        </option>
                      ))}
                    </select>
                  </Field>
                  <Field title="已授权栏目">
                    <select required value={s.target} onChange={(e) => update({ target: e.target.value })}>
                      <option value="">请选择栏目</option>
                      {Object.keys(columns)
                        .filter((k) => allowed.includes(k) && (!goal || !['grade', 'credit'].includes(k)))
                        .map((k) => (
                          <option value={k} key={k}>
                            {columns[k]}
                          </option>
                        ))}
                    </select>
                  </Field>
                </>
              )}
              {kind === 'ddl' && !goal && (
                <>
                  <Field title="查询范围">
                    <select
                      value={Object.hasOwn(days, s.target) ? s.target : 'date'}
                      onChange={(e) =>
                        update({
                          target:
                            e.target.value === 'date'
                              ? local(Date.now() / 1000).slice(0, 10)
                              : e.target.value,
                        })
                      }
                    >
                      <Choices choices={days} />
                    </select>
                  </Field>
                  {!Object.hasOwn(days, s.target) && (
                    <Field title="指定日期">
                      <input
                        type="date"
                        required
                        value={s.target}
                        onChange={(e) => update({ target: e.target.value })}
                      />
                    </Field>
                  )}
                </>
              )}
              {kind === 'health' && (
                <Field title="通知条件">
                  <select value={s.target} onChange={(e) => update({ target: e.target.value })}>
                    <option value="">全部运行状态</option>
                    <option value="abnormal">仅异常</option>
                  </select>
                </Field>
              )}
              {kind === 'project' && (
                <Field title="授权项目">
                  <select required value={s.target} onChange={(e) => update({ target: e.target.value })}>
                    <option value="">请选择项目</option>
                    {options.projects.map((p: Row) => (
                      <option key={p.id} value={p.id}>
                        {p.name}
                      </option>
                    ))}
                  </select>
                </Field>
              )}
              {kind === 'github' && (
                <Field title="监控事件">
                  <select
                    value={s.event || 'release'}
                    onChange={(e) => update({ kind, target: s.target, event: e.target.value }, true)}
                  >
                    <Choices choices={events} />
                  </select>
                </Field>
              )}
              {s.event === 'file' && (
                <Field title="仓库内路径">
                  <input required value={s.path || ''} onChange={(e) => update({ path: e.target.value })} />
                </Field>
              )}
              {['web', 'github', 'papers', 'search', 'project'].includes(kind) && (
                <Field title="限定关键词">
                  <input
                    maxLength={80}
                    required={kind === 'project' || s.event === 'keyword'}
                    value={s.keyword || ''}
                    onChange={(e) => update({ keyword: e.target.value })}
                  />
                </Field>
              )}
            </div>
          </section>
        )
      })}
      <span className="small muted">公开检索请勿填写凭据或私人信息。邮箱、网站与项目仅限已授权范围。</span>
    </div>
  )
}

// Existing jobs (including one-off jobs and built-in templates) may
// include seconds or fractional seconds. Do not truncate them on a no-op edit.
export function wallTime(seconds?: number) {
  if (!seconds) return ''
  const precision = seconds % 1 ? 23 : seconds % 60 ? 19 : 16
  return new Date((seconds + 28800) * 1000).toISOString().slice(0, precision)
}
export function timeField(fd: FormData, key: string, original?: number) {
  const value = epoch(String(fd.get(key) || ''))
  return original && value === epoch(wallTime(original)) ? original : value
}
export function Schedule({ initial, mode }: { initial: Row; mode: string }) {
  const pattern = initial.once
    ? 'once'
    : initial.minutes
      ? 'interval'
      : initial.monthdays?.length
        ? 'monthly'
        : initial.weekdays?.length
          ? 'weekly'
          : initial.times?.length
            ? 'daily'
            : 'interval'
  const [cadence, set] = useState(pattern)
  const week = cadence === 'weekly'
  const [times, setTimes] = useState<string[]>(initial.times?.length ? initial.times : ['08:00'])
  return (
    <>
      <Field title="执行频率">
        <select name="cadence" value={cadence} onChange={(e) => set(e.target.value)}>
          <option value="once" disabled={mode === 'watch'}>
            仅执行一次
          </option>
          <option value="interval">固定间隔</option>
          <option value="daily">每天</option>
          <option value="weekly">每周指定日</option>
          <option value="monthly">每月指定日</option>
        </select>
      </Field>
      {cadence === 'once' ? (
        <Field title="执行时间（北京）">
          <input
            type="datetime-local"
            name="once"
            required
            step="any"
            defaultValue={initial.once ? wallTime(initial.once) : local(Date.now() / 1000 + 3600)}
          />
        </Field>
      ) : cadence === 'interval' ? (
        <Field title="检查间隔（分钟）">
          <input
            type="number"
            name="minutes"
            min={5}
            max={43200}
            defaultValue={initial.minutes || 30}
            required
          />
        </Field>
      ) : (
        <>
          {(week || cadence === 'monthly') && (
            <div className={css.checks} key={cadence}>
              {Array.from({ length: week ? 7 : 31 }, (_, i) => {
                const n = week ? i : i + 1,
                  key = week ? 'weekdays' : 'monthdays'
                return (
                  <label key={i}>
                    <input
                      type="checkbox"
                      name={key}
                      value={n}
                      defaultChecked={initial[key]?.length ? initial[key].includes(n) : i === 0}
                    />
                    {week ? '周' + '一二三四五六日'[i] : n + '日'}
                  </label>
                )
              })}
            </div>
          )}
          <div className="row">
            {times.map((t, i) => (
              <div key={i} className="row">
                <input
                  name="times"
                  type="time"
                  aria-label="北京时间"
                  required
                  value={t}
                  onChange={(e) => setTimes(times.map((v, j) => (i === j ? e.target.value : v)))}
                />
                {times.length > 1 && (
                  <button type="button" onClick={() => setTimes(times.filter((_, j) => j !== i))}>
                    移除
                  </button>
                )}
              </div>
            ))}
            <button type="button" disabled={times.length >= 24} onClick={() => setTimes([...times, ''])}>
              增加时刻
            </button>
          </div>
        </>
      )}
      {cadence !== 'once' && (
        <Field title="停止时间（北京，可选）">
          <input name="until" type="datetime-local" step="any" defaultValue={wallTime(initial.until)} />
        </Field>
      )}
    </>
  )
}

export function scheduleFields(fd: FormData, initial: Row = {}) {
  return {
    once: timeField(fd, 'once', initial.once),
    minutes: Number(fd.get('minutes')),
    until: timeField(fd, 'until', initial.until),
    times: fd.getAll('times').map(String).sort(),
    weekdays: fd.getAll('weekdays').map(Number),
    monthdays: fd.getAll('monthdays').map(Number),
  }
}
