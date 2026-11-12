import type { ReactNode } from 'react'
import { Navigate, useLocation } from 'react-router-dom'
import { getToken } from '@/lib/auth'

/** 路由守卫:未登录访问受保护页面时,重定向到 /login,并记录原目标 */
export default function RequireAuth({ children }: { children: ReactNode }) {
  const token = getToken()
  const location = useLocation()

  if (!token) {
    return <Navigate to="/login" replace state={{ from: location.pathname }} />
  }
  return <>{children}</>
}
