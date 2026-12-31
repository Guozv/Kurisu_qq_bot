import { useCallback, useEffect, useState, type FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import { HashRouter } from 'react-router-dom'
import { QueryClientProvider } from '@tanstack/react-query'
import { ArrowRight, Eye, EyeOff, ShieldCheck, TriangleAlert } from 'lucide-react'
import { Access, login, queryClient, session, useQueryPath, type Capabilities } from './api'
import { ErrorState, Loading, Toasts } from './ui'
import { resolveLegacy } from './navigation'
import Shell from './Shell'
import './theme.css'
import css from './shell.module.css'

function Login({ onLogin }: { onLogin: () => void }) {
  const [visible, show] = useState(false)
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [remember, setRemember] = useState(false)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (busy) return
    setBusy(true)
    setMessage('')
    const input = event.currentTarget.elements.namedItem('password') as HTMLInputElement
    try {
      await login(input.value, remember)
      onLogin()
    } catch (e) {
      setMessage(e instanceof Error ? e.message : '登录失败')
      input.select()
    } finally {
      setBusy(false)
    }
  }
  return (
    <main className={css.login}>
      <div className={css.loginFrame}>
        <div className={css.brand}>
          <img src="/console/kurisu.svg" alt="" />
          Kurisu
        </div>
        <h1>登录管理控制台</h1>
        <form id="login-form" onSubmit={submit} className="stack">
          <label className="field" htmlFor="password">
            管理密码
            <span className={css.password}>
              <input
                autoFocus
                required
                name="password"
                id="password"
                autoComplete="current-password"
                maxLength={256}
                placeholder="请输入管理密码"
                type={visible ? 'text' : 'password'}
              />
              <button
                type="button"
                className="quiet icon-btn"
                aria-label={visible ? '隐藏密码' : '显示密码'}
                onClick={() => show(!visible)}
              >
                {visible ? <EyeOff size={17} /> : <Eye size={17} />}
              </button>
            </span>
          </label>
          <label className="row">
            <input type="checkbox" checked={remember} onChange={(e) => setRemember(e.target.checked)} />
            在这台设备上记住登录 30 天
          </label>
          {message && (
            <div className="row danger-text" role="alert">
              <TriangleAlert size={16} />
              {message}
            </div>
          )}
          <button type="submit" className="primary" disabled={busy}>
            {busy ? '正在登录…' : '进入控制台'}
            <ArrowRight size={16} />
          </button>
        </form>
        <div className={css.loginNote}>
          <ShieldCheck size={15} />
          仅用于后台管理，QQ 登录仍需单独验证。
        </div>
        <div className="between">
          <a href="/classic/">打开旧版</a>
          <a href="/sports/">校园跑个人管理</a>
        </div>
      </div>
    </main>
  )
}

function Dashboard() {
  const rights = useQueryPath<Capabilities>('/api/console/capabilities', {
    staleTime: 0,
    refetchInterval: 60_000,
  })
  if (rights.isError) return <ErrorState error={rights.error} retry={rights.refetch} />
  if (!rights.data) return <Loading />
  return (
    <Access.Provider value={rights.data}>
      <HashRouter>
        <Shell />
      </HashRouter>
    </Access.Provider>
  )
}

function App() {
  const [active, setActive] = useState<boolean>()
  const [error, setError] = useState<unknown>()
  const start = useCallback(async () => {
    setError(undefined)
    try {
      setActive(Boolean((await session()).authenticated))
    } catch (e) {
      setError(e)
    }
  }, [])
  useEffect(() => {
    const expired = () => {
      setActive(false)
      document.title = '登录 · Kurisu'
    }
    window.addEventListener('kurisu-signout', expired)
    void start()
    return () => window.removeEventListener('kurisu-signout', expired)
  }, [start])
  if (error) return <ErrorState error={error} retry={start} />
  if (active === undefined) return <Loading />
  return active ? <Dashboard /> : <Login onLogin={() => setActive(true)} />
}

if (location.hash && !location.hash.startsWith('#/')) {
  history.replaceState(null, '', location.pathname + '#' + resolveLegacy(location.hash))
}
createRoot(document.getElementById('root')!).render(
  <QueryClientProvider client={queryClient}>
    <Toasts>
      <App />
    </Toasts>
  </QueryClientProvider>,
)
