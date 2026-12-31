import { useState } from 'react'
import { Link } from 'react-router-dom'
import { apiUrl } from '../api'
import { Empty, Switch } from '../ui'
import { id, Line, Pager, root, type Row, stamp, State, useAction, View } from './common'

export function Feedback({ kind, reference }: { kind: string; reference: string }) {
  const a = useAction()
  return (
    <details>
      <summary>评价执行结果</summary>
      <div className="row">
        {Object.entries({
          ok: '符合要求',
          incomplete: '有遗漏',
          wrong_scope: '选错资料',
          incorrect: '结论错误',
          delivery: '投递问题',
          undo: '撤销评价',
        }).map(([choice, label]) => (
          <button
            key={choice}
            disabled={a.disabled}
            onClick={() =>
              a.send(
                'feedback',
                { kind, ref: reference, choice },
                { message: choice === 'undo' ? '评价已撤销。' : '已记录评价。' },
              )
            }
          >
            {label}
          </button>
        ))}
      </div>
    </details>
  )
}

export function Exports() {
  const a = useAction()
  return (
    <View path="overview?view=jobs">
      {(data) => (
        <section className="panel stack">
          <div className="between">
            <h2>近期 PDF 摘选</h2>
            <Link to="/agent/tasks/tools">下载与管理</Link>
          </div>
          {data.exports.map((f: Row) => (
            <div key={f.id}>
              <Line
                title={f.name}
                detail={
                  '原件 #' +
                  f.source +
                  ' · 第 ' +
                  f.pages +
                  ' 页 · 共 ' +
                  f.count +
                  ' 页 · ' +
                  stamp(f.expires) +
                  ' 到期'
                }
              >
                <State value={f.status} />
                {['failed', 'uncertain'].includes(f.status) && (
                  <button
                    disabled={a.disabled}
                    onClick={() =>
                      a.send(
                        'exports/' + id(f.id) + '/retry',
                        { confirmed_missing: true, attempts: f.attempts },
                        {
                          ask: '请检查 QQ，确认没有收到此 PDF 并重新发送一次？',
                          message: '已加入投递队列。',
                        },
                      )
                    }
                  >
                    核对后补发
                  </button>
                )}
              </Line>
              <details>
                <summary>查看核验 · 已尝试 {f.attempts} 次</summary>
                {f.requests != null && (
                  <p>
                    GPT 请求 {f.requests} 次 · 调整 {f.retries} 次 · 用时 {f.duration} ms
                  </p>
                )}
                {f.tools.map((step: Row, i: number) => (
                  <Line
                    key={i}
                    title={step.name}
                    detail={(step.ok ? '已完成' : '待纠正') + ' · ' + step.ms + ' ms'}
                  />
                ))}
              </details>
              <Feedback kind="pdf" reference={f.id} />
            </div>
          ))}
          {!data.exports.length && <Empty title="没有可访问的 PDF 摘选" />}
        </section>
      )}
    </View>
  )
}

export function Recovery() {
  const [offset, move] = useState(0)
  const a = useAction()
  const labels: Record<string, string> = {
    waiting: '等待补充',
    processing: '正在核对资料',
    ambiguous: '请选择资料',
    submitted: '已关联任务',
  }
  return (
    <>
      <View path="reliability">
        {({ settings: s, continuation: t, dedicated, proxy_configured }) => (
          <section className="panel">
            <h2>私聊资料接续</h2>
            {labels[t.state] && (
              <Line
                title={labels[t.state] + ' · ' + t.expected}
                detail={t.job ? '任务 #' + t.job : '有效至 ' + stamp(t.until)}
              >
                {t.state === 'ambiguous' &&
                  t.candidates.map((file: number) => (
                    <button
                      key={file}
                      disabled={a.disabled}
                      onClick={() =>
                        a.send(
                          'continuation',
                          { token: t.token, action: 'choose', id: file },
                          { ask: '确认使用文件 #' + file + ' 继续执行？' },
                        )
                      }
                    >
                      使用文件 #{file}
                    </button>
                  ))}
                {t.job ? (
                  <Link to={'/agent/tasks/job/' + id(t.job)}>查看任务</Link>
                ) : (
                  <>
                    <Link to="/agent/library/documents">核对文件</Link>
                    <button
                      disabled={a.disabled}
                      onClick={() =>
                        a.send(
                          'continuation',
                          { token: t.token, action: 'dismiss' },
                          { ask: '放弃本次接续？已上传文件会保留。' },
                        )
                      }
                    >
                      放弃接续
                    </button>
                  </>
                )}
              </Line>
            )}
            {Object.entries({
              continuation: '自动接续资料',
              recovery: '断网后自动恢复',
              connection: 'GPT 连接保护',
              backup: '使用备用出口',
            }).map(
              ([key, label]) =>
                !(dedicated && key === 'backup') && (
                  <Line
                    key={key}
                    title={label}
                    detail={key === 'backup' ? '需先配置备用出口并开启连接保护。' : undefined}
                  >
                    <Switch
                      label={label}
                      checked={s[key]}
                      disabled={
                        a.disabled || (key === 'backup' && !s.backup && (!s.connection || !proxy_configured))
                      }
                      onChange={(value) =>
                        a.send(
                          'reliability',
                          { key, value, revision: s.revision },
                          {
                            ask:
                              key === 'continuation' && !value
                                ? '关闭接续并清除等待补充的任务关联？'
                                : '确认' + (value ? '启用' : '关闭') + label + '？',
                          },
                        )
                      }
                    />
                  </Line>
                ),
            )}
          </section>
        )}
      </View>
      <View path={'overview?view=recovery&offset=' + offset}>
        {(d) => (
          <section className="panel">
            <h2>待恢复的任务</h2>
            {d.items.map((t: Row) => (
              <Line key={t.id} title={t.title} detail={t.error || t.label}>
                <Link to={'/agent/tasks/job/' + id(t.id)}>核对执行步骤</Link>
              </Line>
            ))}
            {!d.items.length && <Empty title="没有等待恢复的任务" />}
            <Pager offset={offset} more={d.more} move={move} />
          </section>
        )}
      </View>
    </>
  )
}

export function Tools() {
  const a = useAction()
  const access: Record<string, string> = { web: '公开网络只读', private: '本机只读', sandbox: '断网计算' }
  return (
    <>
      <View path="overview">
        {(d) => (
          <section className="panel">
            <Line title="后台任务" detail="控制个人后台研究和巡查。">
              <Switch
                label="后台任务"
                checked={d.enabled}
                disabled={a.disabled}
                onChange={(enabled) =>
                  a.send(
                    'config',
                    { enabled },
                    { ask: enabled ? '启用个人后台任务？' : '暂停个人后台任务？' },
                  )
                }
              />
            </Line>
          </section>
        )}
      </View>
      <View path="tools">
        {(d) => (
          <>
            <section className="panel">
              <h2>主人私聊工具权限</h2>
              {d.execution && (
                <Line title="GPT 规划与多步执行" detail="关闭后停止私聊问答、看图和多步委托。">
                  <Switch
                    checked={d.execution.enabled}
                    label="GPT 规划与多步执行"
                    disabled={a.disabled}
                    onChange={(enabled) =>
                      a.send(
                        'tools/execution',
                        { enabled, revision: d.execution.revision },
                        { ask: enabled ? '恢复 GPT 规划和问答？' : '关闭主人私聊问答、看图和多步委托？' },
                      )
                    }
                  />
                </Line>
              )}
              {d.tools.map((t: Row) => (
                <Line
                  key={t.key}
                  title={t.label}
                  detail={[
                    access[t.access],
                    t.description,
                    t.seconds + ' 秒',
                    t.result,
                    t.enabled && !t.available ? '依赖功能已停用' : '',
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                >
                  <Switch
                    label={t.label}
                    checked={t.enabled}
                    disabled={a.disabled}
                    onChange={(enabled) =>
                      a.send(
                        'tools',
                        { key: t.key, enabled, revision: d.revision },
                        {
                          ask:
                            '确认' + (enabled ? '授权' : '停用') + '「' + t.label + '」？\n' + t.description,
                        },
                      )
                    }
                  />
                </Line>
              ))}
            </section>
            <section className="panel">
              <h2>计算结果与临时文件</h2>
              <p className="small muted">
                离线计算沙箱{d.sandbox ? '已连接' : '尚未连接'} · 文件最多保留 24 小时。
              </p>
              {d.files.map((f: Row) => (
                <Line
                  key={f.id}
                  title={f.name}
                  detail={Math.ceil(f.bytes / 1024) + ' KiB · ' + stamp(f.expires) + ' 到期'}
                >
                  {f.delivery && <State value={f.delivery.status} />}
                  <a href={apiUrl(root + 'tools/files/' + id(f.id))} download={f.name}>
                    下载
                  </a>
                  <button
                    className="danger"
                    disabled={a.disabled}
                    onClick={() =>
                      a.send(
                        'tools/files/' + id(f.id) + '/delete',
                        { confirm: true },
                        { ask: '删除生成的文件「' + f.name + '」？' },
                      )
                    }
                  >
                    删除
                  </button>
                </Line>
              ))}
              {!d.files.length && <Empty title="暂无计算结果" />}
            </section>
            {d.health.backlog && (
              <section className="panel">
                <h2>服务健康</h2>
                <p>
                  待运行 {d.health.backlog.waiting} · 执行中 {d.health.backlog.running} · 待投递{' '}
                  {d.health.backlog.delivery}
                </p>
                {Object.entries(d.health.containers).map(([name, state]) => (
                  <Line key={name} title={name} detail={String(state)} />
                ))}
              </section>
            )}
          </>
        )}
      </View>
    </>
  )
}
