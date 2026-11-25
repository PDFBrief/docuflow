import { useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { Icon } from '../common/Icon'
import { Sidebar } from './Sidebar'
import type { SidebarProps } from './Sidebar'

type Props = Omit<SidebarProps, 'onClose'> & {
  title: string
  children: ReactNode
}
export function AppLayout({ children, title, ...props }: Props) {
  const [drawer, setDrawer] = useState(false)
  // 넓은 화면에서 사이드바를 접어 본문을 넓게 씁니다. 선택은 브라우저에 기억합니다.
  const [collapsed, setCollapsed] = useState(() => {
    try { return localStorage.getItem('docuflow.sidebarCollapsed') === '1' } catch { return false }
  })
  const toggleSidebar = () => setCollapsed((value) => {
    try { localStorage.setItem('docuflow.sidebarCollapsed', value ? '0' : '1') } catch { /* Works without storage. */ }
    return !value
  })
  const drawerRef = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  useEffect(() => {
    if (!drawer) return
    const previous = document.activeElement as HTMLElement | null
    const oldOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
    const focusables = () =>
      Array.from(
        drawerRef.current?.querySelectorAll<HTMLElement>(
          'button:not(:disabled),a[href],input,[tabindex="0"]',
        ) || [],
      )
    focusables()[0]?.focus()
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        setDrawer(false)
        return
      }
      if (e.key !== 'Tab') return
      const elements = focusables(),
        first = elements[0],
        last = elements[elements.length - 1]
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault()
        last?.focus()
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault()
        first?.focus()
      }
    }
    document.addEventListener('keydown', onKey)
    return () => {
      document.body.style.overflow = oldOverflow
      document.removeEventListener('keydown', onKey)
      previous?.focus()
    }
  }, [drawer])
  return (
    <div className={'explorer-app' + (collapsed ? ' sidebar-collapsed' : '')}>
      <a href="#main-content" className="skip-link">
        본문 바로가기
      </a>
      {drawer && (
        <button
          className="drawer-backdrop"
          aria-label="탐색기 닫기"
          onClick={() => setDrawer(false)}
        />
      )}
      <div
        ref={drawerRef}
        className={'sidebar-holder' + (drawer ? ' drawer-open' : '')}
        role={drawer ? 'dialog' : undefined}
        aria-modal={drawer ? true : undefined}
        aria-label={drawer ? '개인 파일 탐색기' : undefined}
        id="explorer-sidebar"
        inert={collapsed && !drawer}
      >
        <Sidebar
          {...props}
          onClose={() => setDrawer(false)}
          onNoticeSelect={(notice) => {
            props.onNoticeSelect(notice)
            setDrawer(false)
          }}
          onFileSelect={(notice, doc) => {
            props.onFileSelect(notice, doc)
            setDrawer(false)
          }}
        />
      </div>
      <button
        className="sidebar-toggle"
        aria-controls="explorer-sidebar"
        aria-expanded={!collapsed}
        aria-label={collapsed ? '탐색기 펼치기' : '탐색기 접기'}
        title={collapsed ? '탐색기 펼치기' : '탐색기 접기'}
        onClick={toggleSidebar}
      >
        <Icon name="chevron" size={16} />
      </button>
      <main id="main-content" className="explorer-main" tabIndex={-1}>
        <div className="mobile-toolbar">
          <button
            ref={trigger}
            className="explorer-button"
            aria-expanded={drawer}
            aria-label="개인 파일 탐색기 열기"
            onClick={() => setDrawer(true)}
          >
            <Icon name="grid" size={16} />
            탐색기
          </button>
          <span>{title}</span>
        </div>
        {children}
        <footer className="explorer-footer">
          <strong>docuflow.</strong>
          <span>서류 정리부터 시작하는, 더 편한 신청 준비</span>
        </footer>
      </main>
    </div>
  )
}
