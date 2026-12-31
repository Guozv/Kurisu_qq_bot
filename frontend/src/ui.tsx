import {
  type ReactNode,
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useRef,
  useState,
} from 'react'
import { createPortal } from 'react-dom'
import { Link } from 'react-router-dom'
import { AlertCircle, ArrowUpRight, CheckCircle2, Inbox, Info, LoaderCircle, RotateCw, X } from 'lucide-react'

type Tone = 'muted' | 'ok' | 'warn' | 'danger' | 'accent' | 'info'

export function PageHeader({
  title,
  subtitle,
  actions,
}: {
  title: ReactNode
  subtitle?: ReactNode
  actions?: ReactNode
}) {
  return (
    <header className="page-title">
      <div>
        <h1>{title}</h1>
        {subtitle && <div className="muted subtitle">{subtitle}</div>}
      </div>
      {actions && <div className="row page-actions">{actions}</div>}
    </header>
  )
}
export function Tabs({
  items,
  active,
  label,
}: {
  items: ReadonlyArray<{ to: string; key: string; label: ReactNode }>
  active: string
  label: string
}) {
  const nav = useRef<HTMLElement>(null)
  useEffect(() => {
    const container = nav.current
    const a = container?.querySelector<HTMLElement>('[aria-current=page]')
    if (container && a) {
      const start = a.offsetLeft,
        end = start + a.offsetWidth
      if (start < container.scrollLeft || end > container.clientWidth + container.scrollLeft) {
        container.scrollLeft = Math.max(0, start - 15)
      }
    }
  }, [active])
  return (
    <nav className="tabs" ref={nav} aria-label={label}>
      {items.map((item) => (
        <Link to={item.to} key={item.key} aria-current={active === item.key ? 'page' : undefined}>
          {item.label}
        </Link>
      ))}
    </nav>
  )
}
export function Badge({ tone = 'muted', children }: { tone?: Tone; children: ReactNode }) {
  return <span className={'badge tone-' + tone}>{children}</span>
}
export function Empty({
  title,
  detail,
  action,
}: {
  title: ReactNode
  detail?: ReactNode
  action?: ReactNode
}) {
  return (
    <div className="empty">
      <Inbox aria-hidden="true" size={24} />
      <strong>{title}</strong>
      {detail && <div className="muted">{detail}</div>}
      {action}
    </div>
  )
}
export function Switch({
  checked,
  onChange,
  label,
  disabled = false,
}: {
  checked: boolean
  onChange: (next: boolean) => void
  label: string
  disabled?: boolean
}) {
  const [busy, setBusy] = useState(false)
  const notify = useNotify()
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      className="toggle"
      disabled={disabled || busy}
      onClick={async () => {
        setBusy(true)
        try {
          await onChange(!checked)
        } catch (e) {
          notify(e instanceof Error ? e.message : '操作失败', 'error')
        } finally {
          setBusy(false)
        }
      }}
    >
      <span />
    </button>
  )
}
type DetailProps = { title: ReactNode; children: ReactNode; onClose: () => void; actions?: ReactNode }
export function Modal({
  title,
  onClose,
  children,
  footer,
  wide,
  drawer,
}: Omit<DetailProps, 'actions'> & { footer?: ReactNode; wide?: boolean; drawer?: boolean }) {
  const titleId = useId()
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const el = ref.current!
    el.showModal()
    return () => el.close()
  }, [])
  return (
    <dialog
      ref={ref}
      aria-labelledby={titleId}
      className={drawer ? 'modal drawer' : wide ? 'modal wide' : 'modal'}
      onCancel={(e) => {
        e.preventDefault()
        onClose()
      }}
    >
      <header>
        <h2 id={titleId}>{title}</h2>
        <CloseButton onClose={onClose} />
      </header>
      <div className="modal-body">{children}</div>
      {footer && <footer>{footer}</footer>}
    </dialog>
  )
}
function CloseButton({ onClose }: { onClose: () => void }) {
  return (
    <button type="button" aria-label="关闭" className="icon-btn quiet" onClick={onClose}>
      <X size={18} />
    </button>
  )
}
export function Split({ children, detail }: { children: ReactNode; detail?: ReactNode }) {
  return (
    <div className={'split' + (detail ? ' split-open' : '')}>
      <div className="split-list">{children}</div>
      {detail}
    </div>
  )
}
export function Detail({ title, onClose, children, actions }: DetailProps) {
  const id = useId()
  const [small, setSmall] = useState(() => matchMedia('(max-width:1119px)').matches)
  useEffect(() => {
    const mq = matchMedia('(max-width:1119px)')
    function resize() {
      setSmall(mq.matches)
    }
    mq.addEventListener('change', resize)
    return () => mq.removeEventListener('change', resize)
  }, [])
  useEffect(() => {
    if (small) return
    const close = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !document.querySelector('dialog[open]') && !event.defaultPrevented)
        onClose()
    }
    document.addEventListener('keydown', close)
    return () => document.removeEventListener('keydown', close)
  }, [onClose, small])
  if (small)
    return (
      <Modal title={title} footer={actions} onClose={onClose}>
        {children}
      </Modal>
    )
  return (
    <aside className="detail" aria-labelledby={id}>
      <header>
        <h2 id={id}>{title}</h2>
        <CloseButton onClose={onClose} />
      </header>
      <div className="detail-body">{children}</div>
      {actions && <footer>{actions}</footer>}
    </aside>
  )
}
export function LegacyLink({ hash, children }: { hash: string; children?: ReactNode }) {
  return (
    <a className="legacy-link" href={'/classic/' + (hash.startsWith('#') ? hash : '#' + hash)}>
      {children || '在旧版打开'}
      <ArrowUpRight size={14} />
    </a>
  )
}
export function Loading() {
  return (
    <div role="status" className="empty">
      <LoaderCircle size={20} className="spin" />
      正在读取…
    </div>
  )
}
export function ErrorState({ error, retry }: { error: unknown; retry?: () => void }) {
  return (
    <div role="alert" className="empty">
      <AlertCircle className="warn-text" size={20} />
      <span>
        {error instanceof Error ? error.message : typeof error === 'string' ? error : '暂时无法读取'}
      </span>
      {retry && (
        <button type="button" onClick={retry}>
          <RotateCw size={14} />
          重新读取
        </button>
      )}
    </div>
  )
}

type Level = 'ok' | 'error' | 'info'
type Notify = (message: string, level?: Level) => void
const Notifications = createContext<Notify>(() => {})
export const useNotify = () => useContext(Notifications)
export function Toasts({ children }: { children: ReactNode }) {
  const [toast, set] = useState<{ message: string; level: Level } | null>(null)
  const notify = useCallback<Notify>((message, level = 'ok') => set({ message, level }), [])
  useEffect(() => {
    if (!toast) return
    const timer = setTimeout(() => set(null), toast.level === 'error' ? 8500 : 3900)
    return () => clearTimeout(timer)
  }, [toast])
  const Icon = toast?.level === 'error' ? AlertCircle : toast?.level === 'info' ? Info : CheckCircle2
  return (
    <Notifications.Provider value={notify}>
      {children}
      {toast &&
        createPortal(
          <div role={toast.level === 'error' ? 'alert' : 'status'} className={'toast ' + toast.level}>
            <Icon size={17} />
            <span>{toast.message}</span>
            <CloseButton onClose={() => set(null)} />
          </div>,
          Array.from(document.querySelectorAll('dialog[open]')).at(-1) || document.body,
        )}
    </Notifications.Provider>
  )
}
