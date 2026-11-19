import { useEffect } from 'react'
import { BrowserRouter, Navigate, Route, Routes, useNavigate } from 'react-router-dom'
import AppLayout from '@/components/layout/AppLayout'
import ChatPage from '@/pages/ChatPage'
import KBPage from '@/pages/KBPage'
import KBDetailPage from '@/pages/KBDetailPage'
import FavoritesPage from '@/pages/FavoritesPage'
import HistoryPage from '@/pages/HistoryPage'
import SettingsPage from '@/pages/SettingsPage'
import LoginPage from '@/pages/LoginPage'
import RegisterPage from '@/pages/RegisterPage'
import { scheduleAutoRefresh } from '@/lib/autoRefresh'
import { AUTH_EXPIRED_EVENT } from '@/lib/http'

/**
 * 认证后台接线(不渲染任何 UI)：
 * - 挂载时若已登录(刷新页面场景)恢复到期自动续期
 * - 监听 auth-expired(refresh 也失效) → 跳登录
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
      <Routes>
        {/* 公共路由：不带 AppLayout */}
        <Route path="/login" element={<LoginPage />} />
        <Route path="/register" element={<RegisterPage />} />

        {/* 共享 AppLayout(顶栏 + 侧栏)的公共区：全站页面均对游客开放（2026-11），
            个人数据类内容由页内 GuestLoginCard 引导登录，写操作接口失败时透出后端 detail */}
        <Route element={<AppLayout />}>
          <Route path="/" element={<Navigate to="/chat" replace />} />
          <Route path="/chat" element={<ChatPage />} />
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
