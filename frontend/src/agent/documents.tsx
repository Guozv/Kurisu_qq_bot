import { useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { apiUrl, request } from '../api'
import { Empty, Modal, Switch, useNotify } from '../ui'
import {
  Field,
  id,
  Line,
  Pager,
  Projects,
  root,
  type Row,
  stamp,
  State,
  Text,
  useAction,
  View,
} from './common'

function Preview({ file: f, close }: { file: Row; close: () => void }) {
  const [offset, move] = useState(0)
  return (
    <Modal title={f.name} onClose={close} wide>
      <View path={'documents/' + id(f.id) + '/preview?version=' + f.version + '&offset=' + offset}>
        {(d) => (
          <>
            {d.items.map((item: Row, i: number) => (
              <div key={i}>
                <h3>{item.location}</h3>
                <Text>{item.body}</Text>
              </div>
            ))}
            {!d.items.length && <Empty title={f.info || '暂无片段'} />}
            <Pager size={10} offset={offset} move={move} more={d.more} />
          </>
        )}
      </View>
    </Modal>
  )
}

export default function Documents({ item }: { item: string }) {
  const pid = Number(item || 0)
  const [offset, move] = useState(0)
  const [preview, show] = useState<Row>()
  const [adding, add] = useState(false)
  const [moving, pick] = useState<Row>()
  const [results, set] = useState<Row[]>()
  const nav = useNavigate()
  const notify = useNotify()
  const a = useAction()
  const change = (f: Row, action: string, ask: string, extra: Row = {}) =>
    a.send('documents/' + id(f.id), { action, version: f.version, ...extra }, { ask })
  return (
    <View path={'documents?project=' + pid + '&offset=' + offset}>
      {(d) => {
        const active = d.projects.filter((p: Row) => p.status === 'active')
        const enabled = d.enabled && (!pid || active.some((p: Row) => p.id === pid))
        const upload = async (form: HTMLFormElement) => {
          const fd = new FormData(form),
            file = fd.get('file') as File
          if (!file?.size || file.size > 20 * 1024 * 1024)
            return notify('请选择 20 MiB 以内的非空文件。', 'error')
          const retention = String(fd.get('retention'))
          const headers = {
            'Content-Type': 'application/octet-stream',
            'X-Project': String(pid),
            'X-Retention': retention,
            'X-Filename-B64': btoa(String.fromCharCode(...new TextEncoder().encode(file.name))),
          }
          const result = await a.run(
            () => request(root + 'documents/upload', { method: 'POST', headers, body: file, timeout: 90000 }),
            {
              ask:
                '将「' +
                file.name +
                '」上传至当前项目并' +
                (retention === 'save' ? '长期保存' : '临时保留 24 小时') +
                '？',
              message: '文件已接收，等待解析。',
            },
          )
          if (result) {
            form.reset()
            move(0)
          }
        }
        return (
          <>
            <div className="between">
              <select
                aria-label="文件项目"
                value={pid}
                onChange={(e) => nav('/agent/library/documents/' + e.target.value)}
              >
                <Projects projects={d.projects} />
              </select>
              <div className="row">
                私人文件处理
                <Switch
                  label="私人文件处理"
                  checked={d.enabled}
                  disabled={a.disabled}
                  onChange={(value) =>
                    a.send(
                      'memory/policy',
                      { revision: d.revision, changes: { documents: value } },
                      {
                        ask: value
                          ? '启用私人文件处理？'
                          : '关闭后停止导入、检索和处理，已有临时文件仍会清理。确认关闭？',
                      },
                    )
                  }
                />
              </div>
            </div>
            <form
              className="panel toolbar"
              onSubmit={(e) => {
                e.preventDefault()
                void upload(e.currentTarget)
              }}
            >
              <input
                aria-label="选择文件"
                title="每份上限 20 MiB"
                type="file"
                required
                name="file"
                disabled={!enabled || a.disabled}
              />
              <select name="retention" aria-label="保留方式">
                <option value="temporary">临时保留 24 小时</option>
                <option value="save">长期保存</option>
              </select>
              <button disabled={!enabled || a.disabled}>上传文件</button>
              <span className="small muted">每份上限 20 MiB</span>
            </form>
            <section className="panel stack">
              <div className="between">
                <h2>私人文件 · {d.total}</h2>
                <form
                  className="row"
                  onSubmit={async (e) => {
                    e.preventDefault()
                    const query = String(new FormData(e.currentTarget).get('query')).trim()
                    const data = await a.send('documents/search', { project: pid, query }, { refresh: false })
                    if (data) set(data.items)
                  }}
                >
                  <input
                    aria-label="项目内全文检索"
                    type="search"
                    name="query"
                    required
                    maxLength={300}
                    placeholder="项目内全文检索"
                  />
                  <button disabled={a.disabled || !enabled}>检索</button>
                </form>
              </div>
              {results && enabled && (
                <div>
                  <div className="between">
                    <h3>匹配片段 · {results.length}</h3>
                    <button onClick={() => set(undefined)}>关闭结果</button>
                  </div>
                  {results.map((r, i) => (
                    <div key={i}>
                      <strong>
                        {r.name} · {r.location}
                      </strong>
                      <Text>{r.body}</Text>
                    </div>
                  ))}
                </div>
              )}
              {d.items.map((f: Row) => (
                <Line
                  key={f.id}
                  title={'#' + f.id + ' · ' + f.name}
                  detail={[
                    Math.ceil(f.size / 1024) + ' KiB',
                    f.expires ? stamp(f.expires) + ' 到期' : '长期保存',
                    f.info,
                  ]
                    .filter(Boolean)
                    .join(' · ')}
                >
                  <State value={f.status} />
                  {enabled && (
                    <>
                      <button disabled={f.status !== 'ready'} onClick={() => show(f)}>
                        预览
                      </button>
                      <a
                        href={apiUrl(root + 'documents/' + id(f.id) + '/download?version=' + f.version)}
                        download={f.name}
                      >
                        下载
                      </a>
                      <button
                        disabled={a.disabled || f.status === 'running'}
                        onClick={() => change(f, 'parse', '重新解析此文件？')}
                      >
                        重新解析
                      </button>
                      {!!f.expires && (
                        <button disabled={a.disabled} onClick={() => change(f, 'save', '长期保存此文件？')}>
                          长期保存
                        </button>
                      )}
                      {!!active.length && <button onClick={() => pick(f)}>移动</button>}
                    </>
                  )}
                  <button
                    className="danger"
                    disabled={a.disabled}
                    onClick={() =>
                      change(f, 'delete', '删除文件「' + f.name + '」、原文片段和向量索引？', {
                        confirmed: true,
                      })
                    }
                  >
                    删除
                  </button>
                </Line>
              ))}
              {!d.items.length && <Empty title="当前项目没有文件" />}
              <Pager offset={offset} size={30} more={offset + 30 < d.total} move={move} />
            </section>
            <section className="panel">
              <div className="between">
                <h2>人物与设备</h2>
                <button disabled={!enabled || a.disabled} onClick={() => add(true)}>
                  记一条关系
                </button>
                <Link to={'/agent/library/memory/' + pid}>管理私人记忆</Link>
              </div>
              {adding && (
                <Modal title="新增关系" onClose={() => add(false)}>
                  <form
                    className="stack"
                    onSubmit={async (e) => {
                      e.preventDefault()
                      const fd = new FormData(e.currentTarget)
                      const text =
                        String(fd.get('subject')).trim() +
                        '的' +
                        fd.get('attribute') +
                        '是' +
                        String(fd.get('value')).trim()
                      if (
                        await a.send(
                          'memory/records',
                          { action: 'create', kind: 'semantic', project: pid, text },
                          { ask: '确认保存「' + text + '」？' },
                        )
                      )
                        add(false)
                    }}
                  >
                    <Field title="人物、设备或项目">
                      <input name="subject" required />
                    </Field>
                    <Field title="属性">
                      <select name="attribute">
                        {[
                          '显卡',
                          '处理器',
                          '内存',
                          '显存',
                          '硬盘',
                          '操作系统',
                          '设备',
                          '模型',
                          '框架',
                          '版本',
                          '用途',
                          '主人',
                          '负责人',
                          '所属项目',
                          '研究方向',
                          '职业',
                          '关系',
                        ].map((v) => (
                          <option key={v}>{v}</option>
                        ))}
                      </select>
                    </Field>
                    <Field title="当前值">
                      <input name="value" required />
                    </Field>
                    <button disabled={a.disabled || !enabled}>确认记录</button>
                  </form>
                </Modal>
              )}
              {d.facts.map((f: Row) => (
                <Line
                  key={f.memory}
                  title={f.subject + ' · ' + f.attribute + ' → ' + f.value}
                  detail={
                    '可信度 ' + Math.round(100 * f.confidence) + '% · 依据 #' + f.memory + ' · ' + f.text
                  }
                >
                  <span className="small muted">
                    {f.status === 'invalid'
                      ? '已失效 · ' + stamp(f.until_at)
                      : f.status === 'active'
                        ? '当前有效'
                        : '待核对'}
                  </span>
                  <button
                    disabled={a.disabled}
                    className="danger"
                    onClick={() =>
                      a.send(
                        'memory/records',
                        { action: 'forget', item: f.memory, project: pid, version: f.version },
                        { ask: '删除这条私人记忆及关联关系？' },
                      )
                    }
                  >
                    遗忘
                  </button>
                  {['candidate', 'pending'].includes(f.status) && (
                    <button
                      disabled={a.disabled}
                      onClick={() =>
                        a.send(
                          'memory/records',
                          { action: 'confirm', item: f.memory, project: pid, version: f.version },
                          { ask: '采用该值并使冲突旧记录失效？' },
                        )
                      }
                    >
                      确认采用
                    </button>
                  )}
                </Line>
              ))}
              {!d.facts.length && <Empty title="暂无关联" />}
            </section>
            {enabled && preview && <Preview key={preview.id} file={preview} close={() => show(undefined)} />}
            {moving && (
              <Modal key={moving.id} title={'移动「' + moving.name + '」'} onClose={() => pick(undefined)}>
                <form
                  className="stack"
                  onSubmit={async (e) => {
                    e.preventDefault()
                    const project = Number(new FormData(e.currentTarget).get('project'))
                    if (await change(moving, 'move', '确认将文件移动到所选项目？', { project }))
                      pick(undefined)
                  }}
                >
                  <Field title="目标项目">
                    <select name="project">
                      {[{ id: 0, name: '通用' }, ...active]
                        .filter((p) => p.id !== pid)
                        .map((p) => (
                          <option key={p.id} value={p.id}>
                            {p.name}
                          </option>
                        ))}
                    </select>
                  </Field>
                  <button disabled={a.disabled}>确认移动</button>
                </form>
              </Modal>
            )}
          </>
        )
      }}
    </View>
  )
}
