import { EffectiveModels } from './modelCenter/EffectiveModels'
import { useState } from 'react'
import { useSearchParams, Link } from 'react-router-dom'
import { Copy, Download, ExternalLink, RefreshCw } from 'lucide-react'
import { apiUrl, recordedPost, request, useQueryPath } from '../api'
import { Badge, Empty, ErrorState, Loading, Switch, useNotify } from '../ui'
import { GroupSelect, Load, Line, workspace, useAction, type Data, type Group } from './common'
import css from './system.module.css'

const path = workspace + 'top20-posters'
const descriptions: Record<string, string> = {
  ready: '已生成',
  preview: '已合成 · 仅预览',
  archived: '已归档',
  fetch: '抓取中',
  manual: '生成中',
  generate: '等待自动生成',
  failed: '处理失败',
  config: '待配置或上传底图',
}
function Editor({
  entry: r,
  data,
  group: g,
  groups,
}: {
  entry: Data
  data: Data
  group: Group
  groups: Group[]
}) {
  const a = useAction()
  const notify = useNotify()
  const [file, choose] = useState<File>()
  const id = path + '/' + r.year + '/' + r.rank
  const ids: number[] = data.broadcast_groups || []
  const titles = ids.map((id) => (groups.find((x) => x.id === String(id))?.name || '已授权群') + ' · ' + id)
  const scope = { year: r.year, rank: r.rank, version: r.version || 0, group: g.id }
  const send = (body: Data, confirm: string, success: string) =>
    a.run(() => recordedPost(path, { ...scope, ...body }), success, confirm)
  const generate = r.info?.layout === 'left65' && r.info?.alias?.trim() && r.info?.comment?.trim()
  return (
    <div className="stack">
      <div className="between">
        <p className="muted">{[r.model, r.prompt_version].filter(Boolean).join(' · ')}</p>
        <Badge tone={r.error ? 'warn' : r.fan ? 'ok' : 'muted'}>{descriptions[r.state] || '尚未抓取'}</Badge>
      </div>
      {r.error && <p className="warn-text">{r.error}</p>}
      <div className={css.preview}>
        {['original', 'fan'].map((kind, i) => {
          const url = apiUrl(id + '/' + kind + '?v=' + scope.version)
          const label = i ? '偷谱榜' : 'HLTV 官方图'
          return (
            <div className="stack" key={kind}>
              <h3>{label}</h3>
              {r[kind] ? (
                <>
                  <a href={url} target="_blank" rel="noreferrer">
                    <img className={css.image} alt={label} src={url} />
                  </a>
                  <div className="row">
                    <a className="btn" download href={url + '&download=1'}>
                      <Download size={14} />
                      下载
                    </a>
                    <button
                      disabled={a.disabled}
                      onClick={() =>
                        send(
                          { action: 'send', kind },
                          '将 ' + r.player + ' 的' + label + '仅发到「' + g.name + ' · ' + g.id + '」？',
                          '已加入发送队列',
                        )
                      }
                    >
                      仅补发本群
                    </button>
                    {i === 1 && (
                      <button
                        className="danger"
                        disabled={!ids.length || a.disabled}
                        onClick={() =>
                          send(
                            { action: 'broadcast', kind, expected_groups: ids },
                            '确认将 ' +
                              r.player +
                              ' 的偷谱榜发到以下 ' +
                              ids.length +
                              ' 个群？\n' +
                              titles.join('\n'),
                            '已加入广播队列',
                          )
                        }
                      >
                        推送给 {ids.length} 个订阅群
                      </button>
                    )}
                  </div>
                </>
              ) : (
                <Empty title="暂无图片" />
              )}
            </div>
          )
        })}
      </div>
      {r.original && (
        <details className={css.additional}>
          <summary>手动合成偷谱榜海报</summary>
          {generate ? (
            <div className="stack">
              <p className="muted">
                下载官方图，配合提示词制作正方形无字底图。上传只生成预览，不会自动发群。
              </p>
              <textarea rows={4} readOnly aria-label="底图提示词" value={data.prompt || ''} />
              <div className="row">
                <button
                  onClick={async () => {
                    try {
                      await navigator.clipboard.writeText(data.prompt)
                      notify('已复制提示词')
                    } catch {
                      notify('复制失败，可手动选中上方提示词。', 'error')
                    }
                  }}
                >
                  <Copy size={14} />
                  复制提示词
                </button>
                <input
                  disabled={a.disabled}
                  aria-label="底图文件"
                  type="file"
                  accept="image/png,image/jpeg,image/webp,image/avif"
                  onChange={(e) => choose(e.target.files?.[0])}
                />
                <button
                  disabled={a.disabled || !file}
                  onClick={() => {
                    if (!file) return
                    if (file.size > 12 * 1024 * 1024) return notify('图片不能超过 12 MiB。', 'error')
                    a.run(
                      () =>
                        request(id + '/background?group=' + g.id + '&version=' + scope.version, {
                          method: 'POST',
                          headers: { 'Content-Type': file.type || 'application/octet-stream' },
                          body: file,
                          timeout: 60000,
                        }),
                      '已合成预览，未自动广播。',
                      '使用此底图重新合成预览？',
                    )
                  }}
                >
                  上传并合成预览
                </button>
              </div>
            </div>
          ) : (
            <p className="small muted">当前原图的版式或信息不支持合成。</p>
          )}
        </details>
      )}
      {r.fan && (
        <form
          className="toolbar"
          onSubmit={(e) => {
            e.preventDefault()
            const form = new FormData(e.currentTarget)
            a.send(
              path,
              { ...scope, action: 'edit', alias: form.get('alias'), comment: form.get('comment') },
              '更新海报并替换尚未发送的版本？',
              '海报已重新排版',
            )
          }}
        >
          <label className="field">
            外号
            <input name="alias" maxLength={10} required disabled={a.disabled} defaultValue={r.info?.alias} />
          </label>
          <label className="field">
            点评
            <input
              name="comment"
              maxLength={40}
              required
              disabled={a.disabled}
              defaultValue={r.info?.comment}
            />
          </label>
          <button disabled={a.disabled}>保存并排版</button>
        </form>
      )}
      {(!r.original || data.has_api_key) && (
        <div className="row">
          <button
            disabled={a.disabled}
            onClick={() =>
              a.send(
                path,
                { ...scope, action: 'retry' },
                r.original ? '重新生图将消耗图片 API 额度，继续？' : '现在抓取官方海报？',
                '已提交处理',
              )
            }
          >
            {r.original ? '重新生图' : '抓取官方图'}
          </button>
        </div>
      )}
    </div>
  )
}
function Posters({ group, groups }: { group: Group; groups: Group[] }) {
  const q = useQueryPath(path + '?group=' + group.id)
  const [chosen, select] = useState('')
  const a = useAction()
  if (q.isError) return <ErrorState error={q.error} retry={q.refetch} />
  if (!q.data) return <Loading />
  const d = q.data
  const selected = d.entries.find((r: Data) => r.year + '-' + r.rank === chosen) || d.entries[0]
  return (
    <section className="panel stack">
      <div className="between">
        <h2>HLTV Top 20 与偷谱榜</h2>
        <button onClick={() => q.refetch()}>
          <RefreshCw size={14} />
          刷新状态
        </button>
      </div>
      <EffectiveModels tasks={['cs.poster', 'cs.inspect']} />
      <Line title={'本群接收海报 · ' + group.name} detail="需同时开启本群的年度 Top 20 订阅。">
        <Switch
          disabled={a.disabled}
          label="本群接收海报"
          checked={d.group}
          onChange={(value) =>
            a.send(
              path,
              { group: group.id, action: 'group', value },
              (value ? '启用' : '暂停') + '「' + group.name + '」海报接收？',
            )
          }
        />
      </Line>
      <Line
        title="全局自动生成偷谱榜"
        detail={
          d.has_api_key
            ? '会调用图片 API，成图后自动广播到符合条件的订阅群。'
            : '尚未配置图片 API，可手动上传底图。'
        }
      >
        <Switch
          disabled={a.disabled}
          label="全局自动生成偷谱榜"
          checked={d.auto}
          onChange={(value) =>
            a.send(
              path,
              { group: group.id, action: 'auto', value },
              value ? '对所有订阅群启用自动生图和广播？' : '暂停所有订阅群自动生图？',
            )
          }
        />
      </Line>
      {selected ? (
        <>
          <select
            aria-label="年度与选手"
            value={selected.year + '-' + selected.rank}
            disabled={a.busy}
            onChange={(e) => select(e.target.value)}
          >
            {d.entries.map((r: Data) => (
              <option key={r.year + '-' + r.rank} value={r.year + '-' + r.rank}>
                {r.year} · #{r.rank} · {r.player}
              </option>
            ))}
          </select>
          <Editor
            key={selected.year + '-' + selected.rank + '-' + selected.version}
            group={group}
            entry={selected}
            data={d}
            groups={groups}
          />
        </>
      ) : (
        <Empty title="尚无排名" />
      )}
    </section>
  )
}
export default function Poster() {
  const [params, change] = useSearchParams()
  const id = params.get('group') || ''
  return (
    <Load path={workspace + 'groups'}>
      {({ items }) => {
        const group = (items as Group[]).find((g) => g.allowed && g.id === id)
        return (
          <div className="stack">
            <div className="between">
              <GroupSelect value={id} groups={items} onChange={(v) => change(v ? { group: v } : {})} />
              {group && (
                <Link to={'/groups/' + id + '/subscriptions'}>
                  本群订阅 <ExternalLink size={14} />
                </Link>
              )}
            </div>
            {group ? (
              <Posters key={id} group={group} groups={items} />
            ) : (
              <Empty title="先选择一个已授权的群" />
            )}
          </div>
        )
      }}
    </Load>
  )
}
