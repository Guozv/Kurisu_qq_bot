import { Component, lazy, Suspense, useContext, useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, Navigate, NavLink, Routes, Route, useLocation } from 'react-router-dom'
import {
  ArrowUpRight,
  ChevronRight,
  ChevronsUpDown,
  CircleEllipsis,
  Eye,
  LogOut,
  Monitor,
  PanelLeftClose,
  PanelLeftOpen,
  Search as Magnify,
  UserRound,
} from 'lucide-react'
import { Access, logout, pendingJobs, useQueryPath } from './api'
import { navigation, resolveLegacy, titleFor } from './navigation'
import { Empty, Loading, Modal, useNotify } from './ui'
import Search from './Search'
import Home from './home'
import css from './shell.module.css'

const Groups = lazy(() => import('./groups'))
const Stickers = lazy(() => import('./stickers'))
const Relay = lazy(() => import('./relay'))
const Agent = lazy(() => import('./agent'))
const Accounts = lazy(() => import('./accounts'))
const System = lazy(() => import('./system'))

class Boundary extends Component<{ children: ReactNode }, { error: boolean }> {
  state = { error: false }
  static getDerivedStateFromError() {
    return { error: true }
  }
  render() {
    return this.state.error ? (
      <Empty
        title="页面暂时无法打开"
        detail="请刷新加载当前版本，或使用旧版继续管理。"
        action={
          <div className="row">
            <button onClick={() => location.reload()}>刷新页面</button>
            <a href="/classic/">旧版管理</a>
          </div>
        }
      />
    ) : (
      this.props.children
    )
  }
}

export default function Shell() {
  const here = useLocation()
  const active = titleFor(here.pathname)
  const rights = useContext(Access)
  const status = useQueryPath('/api/status', { refetchInterval: 15000 })
  const [picker, setPicker] = useState<string>()
  const [more, setMore] = useState(false)
  const [user, setUser] = useState(false)
  const [fold, setFold] = useState(false)
  const [waiting, setWaiting] = useState(() => pendingJobs().length)
  const userRef = useRef<HTMLDivElement>(null)
  const notify = useNotify()
  const readOnly = active.id === 'home' ? !rights.writable.length : !rights.writable.includes(active.id)
  const online = status.data?.ready && !status.isError
  const offline = status.isPending
    ? '检测中'
    : status.isError
      ? '状态未知'
      : status.data?.status === 'reauth_required'
        ? '待登录'
        : '需检查'
  useEffect(() => {
    document.title = active.title + ' · Kurisu'
    setUser(false)
    setMore(false)
    setPicker(undefined)
    window.scrollTo(0, 0)
  }, [here.pathname, active])
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if (
        (e.ctrlKey || e.metaKey) &&
        e.key.toLowerCase() === 'k' &&
        !document.querySelector('dialog[open]')
      ) {
        e.preventDefault()
        if (!e.repeat) setPicker('')
      } else if (e.key === 'Escape') setUser(false)
    }
    const click = (e: Event) => {
      if (!userRef.current?.contains(e.target as Node)) setUser(false)
    }
    const pending = () => setWaiting(pendingJobs().length)
    window.addEventListener('keydown', key)
    window.addEventListener('pointerdown', click)
    window.addEventListener('kurisu-pending', pending)
    return () => {
      window.removeEventListener('keydown', key)
      window.removeEventListener('pointerdown', click)
      window.removeEventListener('kurisu-pending', pending)
    }
  }, [])
  const goClassic = (
    <a href="/classic/">
      <ArrowUpRight size={16} />
      旧版管理
    </a>
  )
  const signOut = (
    <button
      className="quiet"
      onClick={async () => {
        try {
          await logout()
        } catch {
          notify('未能确认服务器已退出，请检查网络后重新核对登录。', 'error')
        }
      }}
    >
      <LogOut size={16} />
      退出登录
    </button>
  )
  const navLink = ({ id, title, path, icon: Icon }: (typeof navigation)[number]) => (
    <NavLink end={id === 'home'} key={id} to={path} title={title} aria-label={title}>
      <Icon size={18} />
      <span>{title}</span>
    </NavLink>
  )
  return (
    <div className={css.shell + ' ' + (fold ? css.fold : '')}>
      <a
        href="#content"
        className={css.jump}
        onClick={(e) => {
          e.preventDefault()
          document.getElementById('content')?.focus()
        }}
      >
        跳到主内容
      </a>
      <aside className={css.rail}>
        <Link to="/" className={css.brand} aria-label="Kurisu 工作台">
          <img src="/console/kurisu.svg" alt="" />
          <span>Kurisu</span>
        </Link>
        <nav aria-label="主导航" className={css.nav}>
          {navLink(navigation[0])}
          <small>工作空间</small>
          {navigation.slice(1, 5).map(navLink)}
          <small>管理</small>
          {navigation.slice(5).map(navLink)}
        </nav>
        <div className={css.railFoot}>
          <a href="/classic/" title="返回旧版">
            <ArrowUpRight size={16} />
            <span>旧版管理</span>
          </a>
          <div className={css.user} ref={userRef}>
            <button
              className="quiet"
              aria-label="管理员菜单"
              aria-expanded={user}
              onClick={() => setUser((v) => !v)}
            >
              <i>
                <UserRound size={17} />
              </i>
              <span>
                管理员<small>Kurisu Console {rights.version}</small>
              </span>
              <ChevronsUpDown size={15} />
            </button>
            {user && (
              <div className={css.userMenu}>
                <Link to="/accounts/devices">
                  <Monitor size={16} />
                  登录设备
                </Link>
                <a href="/sports/">
                  <ArrowUpRight size={16} />
                  校园跑个人管理
                </a>
                {signOut}
              </div>
            )}
          </div>
        </div>
      </aside>
      <div className={css.main}>
        <header className={css.top}>
          <button
            type="button"
            aria-label={fold ? '展开侧栏' : '收起侧栏'}
            className={'icon-btn quiet ' + css.foldButton}
            onClick={() => setFold((v) => !v)}
          >
            {fold ? <PanelLeftOpen size={17} /> : <PanelLeftClose size={17} />}
          </button>
          <Link to="/" className={css.mobileBrand}>
            <img src="/console/kurisu.svg" alt="Kurisu" />
          </Link>
          <div className={css.breadcrumb}>
            <Link to="/">控制台</Link>
            <ChevronRight size={14} />
            <strong>{active.title}</strong>
          </div>
          <button
            className={css.findButton}
            aria-label="搜索功能、群和任务"
            aria-keyshortcuts="Control+k Meta+k"
            onClick={() => setPicker('')}
          >
            <Magnify size={16} />
            <span>搜索功能、群和任务</span>
            <kbd>Ctrl K</kbd>
          </button>
          {readOnly && (
            <span className={css.preview} title="当前页面仅供查看，不会修改业务数据">
              <Eye size={14} />
              只读预览
            </span>
          )}
          <Link className={css.qq} to="/accounts/qq" data-online={!!online}>
            <i />
            QQ {online ? '在线' : offline}
          </Link>
        </header>
        <main className={css.workspace} id="content" tabIndex={-1}>
          {waiting > 0 && (
            <Link to="/system/activity" className={css.pending}>
              {waiting} 项操作正在处理或等待核对
              <ChevronRight size={15} />
            </Link>
          )}
          <Boundary key={active.id}>
            <Suspense fallback={<Loading />}>
              {location.hash && !location.hash.startsWith('#/') ? (
                <Navigate replace to={resolveLegacy(location.hash)} />
              ) : (
                <Routes>
                  <Route path="/" element={<Home chooseGroup={setPicker} />} />
                  <Route path="/groups/*" element={<Groups />} />
                  <Route path="/stickers/*" element={<Stickers />} />
                  <Route path="/relay/*" element={<Relay />} />
                  <Route path="/agent/*" element={<Agent />} />
                  <Route path="/accounts/*" element={<Accounts />} />
                  <Route path="/system/*" element={<System />} />
                  <Route
                    path="*"
                    element={<Empty title="未找到页面" action={<Link to="/">返回工作台</Link>} />}
                  />
                </Routes>
              )}
            </Suspense>
          </Boundary>
        </main>
      </div>
      <nav className={css.mobile} aria-label="移动导航">
        {navigation.slice(0, 4).map(navLink)}
        <button
          aria-expanded={more}
          data-selected={['stickers', 'accounts', 'system'].includes(active.id)}
          onClick={() => setMore(true)}
        >
          <CircleEllipsis size={19} />
          更多
        </button>
      </nav>
      {more && (
        <Modal title="更多功能" onClose={() => setMore(false)}>
          <div className={css.menu} onClick={() => setMore(false)}>
            {navigation.slice(4).map(navLink)}
            {goClassic}
            <a href="/sports/">
              <ArrowUpRight size={16} />
              校园跑个人管理
            </a>
            {signOut}
          </div>
        </Modal>
      )}
      {picker !== undefined && <Search initialGroup={picker} close={() => setPicker(undefined)} />}
    </div>
  )
}
