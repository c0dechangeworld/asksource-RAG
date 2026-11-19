/**
 * 应用主骨架：TopBar(顶栏) + Sidebar(可折叠侧栏) + 主内容(<Outlet />)。
 * 侧栏折叠状态持久化到 localStorage，刷新后保持。
 * 全站页面对游客开放（2026-11），本骨架不内置登录门禁——登录引导下沉到页内（GuestLoginCard）。
 */
import { useState } from 'react'
import { Outlet } from 'react-router-dom'
import Sidebar from '@/components/layout/Sidebar'
import TopBar from '@/components/layout/TopBar'

const COLLAPSE_KEY = 'asksource-sidebar-collapsed'

/** Outlet context：子页若需感知骨架布局（如对话页按侧栏宽补偿视觉居中）从这里取 */
export interface AppLayoutContext {
  collapsed: boolean
}

function readInitialCollapsed(): boolean {
  if (typeof window === 'undefined') return false
  return localStorage.getItem(COLLAPSE_KEY) === '1'
}

export default function AppLayout() {
  const [collapsed, setCollapsed] = useState<boolean>(readInitialCollapsed)

  function toggle() {
    setCollapsed((prev) => {
      const next = !prev
      localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0')
      return next
    })
  }

  return (
    <div className="flex h-screen w-full flex-col bg-gray-50">
      <TopBar onToggleSidebar={toggle} />
      <div className="flex min-h-0 flex-1">
        <Sidebar collapsed={collapsed} />
        {/* flex-col 容器：让需要满屏的子页（对话页）用 flex-1 撑高，不靠百分比高度链 */}
        <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto">
          <Outlet context={{ collapsed } satisfies AppLayoutContext} />
        </main>
      </div>
    </div>
  )
}
