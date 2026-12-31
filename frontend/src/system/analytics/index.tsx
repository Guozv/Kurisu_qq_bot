import { Link, useLocation } from 'react-router-dom'
import Runtime from './Runtime'
import Network from './Network'
import Performance from './Performance'
import Quality from './Quality'
import Vision from './Vision'
import css from './analytics.module.css'

const routes: Record<string, string> = {
  '': '运行监控',
  network: 'GPT 专线',
  performance: '性能分析',
  usage: '模型用量',
  quality: '质量与反馈',
  vision: '图片理解',
}
export default function Analytics() {
  const selected = useLocation().pathname.split('/').filter(Boolean)[2] || ''
  const page = Object.hasOwn(routes, selected) ? selected : ''
  return (
    <section className={'stack ' + css.analytics}>
      <nav aria-label="监控视图" className={css.nav}>
        {Object.entries(routes).map(([key, label]) => (
          <Link
            key={key}
            to={'/system/analytics' + (key ? '/' + key : '')}
            aria-current={page === key ? 'page' : undefined}
          >
            {label}
          </Link>
        ))}
      </nav>
      {!page && <Runtime />}
      {page === 'network' && <Network />}
      {['performance', 'usage'].includes(page) && <Performance usage={page === 'usage'} />}
      {page === 'quality' && <Quality />}
      {page === 'vision' && <Vision />}
    </section>
  )
}
