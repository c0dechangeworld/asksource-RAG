/**
 * /login 兼容入口：登录已改为全局弹窗，不再跳独立页面——
 * 任何落到 /login 的路径（AuthGate 过期重定向、外部旧链接、"去登录"残留）
 * 在这里统一转为：拉起登录弹窗 + 回对话页。
 * 必须在 AppLayout 子树之外也能工作，故弹窗本体挂在 App 根而非布局内。
 */
import { useEffect } from 'react'
import { Navigate } from 'react-router-dom'
import { openLoginModal } from '@/lib/authModal'

export default function LoginRedirect() {
  useEffect(() => {
    openLoginModal()
  }, [])
  return <Navigate to="/chat" replace />
}
