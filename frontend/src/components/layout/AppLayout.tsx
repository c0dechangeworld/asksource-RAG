/**
 * 应用主骨架（双栏版，2026-11）：TopBar + 主导航窄条 + 会话栏 + 主内容。
 *
 * 侧栏语义从「一条可折叠导航栏」拆成两列：左列是定宽 56px 的主导航窄条（不再折叠），
 * 右列是会话栏，它的开合才是用户按 Logo 想切换的东西，故状态改名 drawerOpen。
 *
 * COLLAPSE_KEY 保留原字符串（老用户存过值），但语义取反：原来 '1'=收起，
 * 现在按 drawerOpen 解释，且无值时默认为展开。这只影响一个显示偏好，可接受。
 *
 * 会话栏只属于对话页：知识库/收藏/设置与「这一轮历史」无关，/history 更自带一份管理表，
 * 到处挂着这 260px 只会挤压正文，故按路由决定它出不出现（不是靠用户手动收起）。
 *
 * 全站页面对游客开放（2026-11），本骨架不内置登录门禁——登录引导下沉到页内。
 */
import { useState } from 'react'
import { Outlet, useLocation, useNavigate } from 'react-router-dom'
import ConversationSidebar from '@/components/chat/ConversationSidebar'
import Sidebar from '@/components/layout/Sidebar'
import TopBar from '@/components/layout/TopBar'

const COLLAPSE_KEY = 'asksource-sidebar-collapsed'

function readInitialDrawerOpen(): boolean {
  if (typeof window === 'undefined') return true
  const stored = localStorage.getItem(COLLAPSE_KEY)
  return stored === null ? true : stored === '1'
}

/** 会话栏只在对话页出现：/chat 与其任意子路径（/chat/123、/chat/local/{uuid}） */
function isChatPath(pathname: string): boolean {
  return pathname === '/chat' || pathname.startsWith('/chat/')
}

export default function AppLayout() {
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const [drawerOpen, setDrawerOpen] = useState<boolean>(readInitialDrawerOpen)
  // 偏好只在主动按 Logo 时落盘；选完会话/点遮罩这类自动收起不该被记成「用户想收起」
  function toggle() {
    setDrawerOpen((prev) => {
      const next = !prev
      localStorage.setItem(COLLAPSE_KEY, next ? '1' : '0')
      return next
    })
  }

  const sidebarVisible = isChatPath(pathname)
  // 非对话页压根没有可切的栏，所以那里它恒为收起态（w-0 + inert，DOM 仍常驻）
  const drawerShown = sidebarVisible && drawerOpen

  function handleLogo() {
    if (sidebarVisible) {
      toggle()
      return
    }
    // 在别的页面按它就是「去对话并把列表拉开」，否则按下毫无反应像是坏了
    setDrawerOpen(true)
    navigate('/chat')
  }

  return (
    <div className="flex h-screen w-full flex-col bg-gray-50">
      <TopBar onToggleSidebar={handleLogo} sidebarVisible={sidebarVisible} />
      <div className="relative flex min-h-0 flex-1">
        <Sidebar />
        <ConversationSidebar open={drawerShown} onClose={() => setDrawerOpen(false)} />
        {/* 窄屏时会话栏是浮层抽屉，遮罩负责"点别处即收回"；lg 起会话栏回到流里，遮罩随之消失。
            起点从 left-14 起，把主导航窄条留在可点区——抽屉开着也能直接切到知识库/历史 */}
        {drawerShown && (
          <button
            type="button"
            aria-label="收起会话栏"
            onClick={() => setDrawerOpen(false)}
            className="absolute bottom-0 left-14 top-0 right-0 z-20 bg-black/20 lg:hidden"
          />
        )}
        {/* flex-col 容器：让需要满屏的子页（对话页）用 flex-1 撑高，不靠百分比高度链 */}
        <main className="flex min-h-0 min-w-0 flex-1 flex-col overflow-y-auto">
          <Outlet />
        </main>
      </div>
    </div>
  )
}
