import { useEffect } from 'react'
import { BrowserRouter, Navigate, Route, Routes, useNavigate } from 'react-router-dom'
import AppLayout from '@/components/layout/AppLayout'
import LoginModal from '@/components/auth/LoginModal'
import LoginRedirect from '@/components/auth/LoginRedirect'
import ChatPage from '@/pages/ChatPage'
import KBPage from '@/pages/KBPage'
import KBDetailPage from '@/pages/KBDetailPage'
import FavoritesPage from '@/pages/FavoritesPage'
import HistoryPage from '@/pages/HistoryPage'
import SettingsPage from '@/pages/SettingsPage'
import RegisterPage from '@/pages/RegisterPage'
import { scheduleAutoRefresh } from '@/lib/autoRefresh'
import { AUTH_EXPIRED_EVENT } from '@/lib/http'

/**
 * 认证后台接线(不渲染任何 UI)：
 * - 挂载时若已登录(刷新页面场景)恢复到期自动续期
 * - 监听 auth-expired(refresh 也失效) → 跳 /login（现为 LoginRedirect：弹全局登录框并回对话页）
 */
function AuthGate() {
  const navigate = useNavigate()

  useEffect(() => {
    scheduleAutoRefresh()
    const onExpired = () => navigate('/login', { replace: true })
    window.addEventListener(AUTH_EXPIRED_EVENT, onExpired)
    return () => window.removeEventListener(AUTH_EXPIRED_EVENT, onExpired)
  }, [navigate])

  return null
}

export default function App() {
  return (
    <BrowserRouter>
      <AuthGate />
      {/* 全局登录弹窗（ChatGPT 式）：挂在路由层之外，任何页面上都能盖住；
          触发入口：顶栏登录钮/页内引导卡/对话发送拦截/LoginRedirect */}
      <LoginModal />
      <Routes>
        {/* /login 不再是独立页面：落到这里一律弹登录框并回对话页；注册仍是独立页 */}
        <Route path="/login" element={<LoginRedirect />} />
        <Route path="/register" element={<RegisterPage />} />

        {/* 共享 AppLayout(顶栏 + 侧栏)的公共区：全站页面均对游客开放（2026-11），
            个人数据类内容由页内 GuestLoginCard 引导登录，写操作接口失败时透出后端 detail */}
        <Route element={<AppLayout />}>
          <Route path="/" element={<Navigate to="/chat" replace />} />
          {/* 会话 id 进 URL 是唯一真相：登录态是服务端自增 id，游客是本机 uuid。
              子路径折进一个通配路由而不是三条独立路由：同一 Route 对象下的子路径变化不会重挂载页面，
              首轮结束把 URL 从 /chat 换成 /chat/123 时才不会打断已有流（/chat 本身也由空 splat 命中） */}
          <Route path="/chat/*" element={<ChatPage />} />
          <Route path="/kb" element={<KBPage />} />
          <Route path="/kb/:id" element={<KBDetailPage />} />
          <Route path="/fav" element={<FavoritesPage />} />
          <Route path="/history" element={<HistoryPage />} />
          <Route path="/settings" element={<SettingsPage />} />
        </Route>

        {/* 未匹配路径统一回首页 */}
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
    </BrowserRouter>
  )
}
