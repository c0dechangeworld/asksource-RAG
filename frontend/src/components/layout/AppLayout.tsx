/**
 * 应用主骨架：TopBar(顶栏) + Sidebar(可折叠侧栏) + 主内容(<Outlet />)。
 * 侧栏折叠状态持久化到 localStorage，刷新后保持。
 * 只用于 RequireAuth 保护下的路由。
 */
import { useState } from 'react'
import { Outlet } from 'react-router-dom'
import Sidebar from '@/components/layout/Sidebar'
import TopBar from '@/components/layout/TopBar'

const COLLAPSE_KEY = 'asksource-sidebar-collapsed'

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
        <main className="min-w-0 flex-1 overflow-y-auto">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
