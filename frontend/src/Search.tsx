import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import {
  ArrowUpRight,
  Hash,
  ListChecks,
  Search as SearchIcon,
  UserRound,
  Users,
  X,
  type LucideIcon,
} from 'lucide-react'
import { post, useQueryPath } from './api'
import { entries, groupPages, taskPath, titleFor, navigation } from './navigation'
import css from './shell.module.css'

type Entry = { title: string; category: string; to: string; icon: LucideIcon }
type Group = { name: string; id: string; allowed: boolean }
type Task = { title: string; id: string; kind: string }
export default function Search({ close, initialGroup = '' }: { close: () => void; initialGroup?: string }) {
  const [sub, setSub] = useState(initialGroup)
  const [query, update] = useState('')
  const [selected, select] = useState(0)
  const [tasks, setTasks] = useState<Task[]>([])
  const input = useRef<HTMLInputElement>(null)
  const dialog = useRef<HTMLDialogElement>(null)
  const go = useNavigate()
  const groups = useQueryPath<{ items: Group[] }>('/api/workspace/groups')
  const q = query.trim().toLowerCase()
  useEffect(() => {
    const d = dialog.current!
    d.showModal()
    input.current?.focus()
    return () => d.close()
  }, [])
  useEffect(() => {
    setTasks([])
    if (!q || sub) return
    const c = new AbortController()
    const timer = setTimeout(() => {
      post<{ items: Task[] }>('/api/workspace/find-tasks', { query: query.trim() }, { signal: c.signal })
        .then((data) => {
          if (!c.signal.aborted) setTasks(data.items)
        })
        .catch(() => {
          /* local destinations and group list remain available */
        })
    }, 260)
    return () => {
      clearTimeout(timer)
      c.abort()
    }
  }, [q, query, sub])

  const rows: Entry[] = []
  if (!sub) {
    const matches = entries.filter((e) =>
      [e.title, e.keywords, titleFor(e.path).title].join(' ').toLowerCase().includes(q),
    )
    if (q) {
      for (const [key, label] of Object.entries(groupPages)) {
        if ((label + (key === 'chat' ? ' 聊天 接话频率 自动接话 链接' : '')).includes(q))
          rows.push({ title: label, to: 'group:' + key, category: '选择群聊', icon: UserRound })
      }
      for (const area of navigation.filter((x) => x.title === q))
        rows.push({ title: area.title, to: area.path, category: '主导航', icon: area.icon })
      for (const task of tasks)
        rows.push({ title: task.title, to: taskPath(task), category: '任务 · ' + task.id, icon: ListChecks })
    }
    for (const m of q ? matches : matches.slice(0, 6))
      rows.push({ title: m.title, to: m.path, icon: m.icon, category: titleFor(m.path).title })
  }
  for (const g of groups.data?.items || []) {
    if ((!sub || g.allowed) && (g.name + ' ' + g.id).toLowerCase().includes(q))
      rows.push({
        title: g.name,
        to: '/groups/' + g.id + '/' + (sub || 'chat'),
        category: '群 · ' + g.id,
        icon: g.allowed ? Users : Hash,
      })
  }
  const choose = (row: Entry) => {
    if (row.to.startsWith('group:')) {
      setSub(row.to.slice(6))
      update('')
      select(0)
      input.current?.focus()
      return
    }
    close()
    go(row.to)
  }
  useEffect(() => {
    dialog.current?.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' })
  }, [selected])
  return (
    <dialog
      className={css.search}
      ref={dialog}
      aria-label={sub ? '选择群聊' : '全局搜索'}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      onKeyDown={(e) => {
        if (e.nativeEvent.isComposing || !rows.length) return
        if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
          e.preventDefault()
          select((i) => (i + (e.key === 'ArrowDown' ? 1 : rows.length - 1)) % rows.length)
        }
        if (e.key === 'Enter' && e.target === input.current) {
          e.preventDefault()
          choose(rows[selected] || rows[0])
        }
      }}
    >
      <div className={css.find}>
        <SearchIcon size={19} />
        <input
          ref={input}
          aria-label={sub ? '选择群聊' : '搜索功能、群和任务'}
          autoComplete="off"
          maxLength={80}
          placeholder={sub ? '搜索群名或群号' : '搜索功能、群名或任务编号…'}
          value={query}
          onChange={(e) => {
            update(e.target.value)
            select(0)
          }}
        />
        <button className="quiet icon-btn" aria-label="关闭" onClick={close}>
          <X size={17} />
        </button>
      </div>
      <p>{sub ? groupPages[sub] + ' · 选择已授权群' : q ? '搜索结果' : '常用入口'}</p>
      <div role="listbox" aria-label="可前往的页面" className={css.searchMatches}>
        {rows.map(({ icon: Icon, ...row }, i) => (
          <button
            key={row.to + i}
            role="option"
            aria-selected={i === selected}
            onMouseMove={() => select(i)}
            onClick={() => choose(rows[i])}
          >
            <Icon size={17} />
            <span className="truncate">{row.title}</span>
            <small>{row.category}</small>
            <ArrowUpRight size={14} />
          </button>
        ))}
        {!rows.length && (
          <div className="empty">{groups.isPending ? '正在读取群目录…' : '没有找到相关项目'}</div>
        )}
      </div>
      <footer>↑ ↓ 选择　 Enter 打开　 Esc 关闭</footer>
    </dialog>
  )
}
