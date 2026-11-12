import { useState } from 'react'
import type { FormEvent } from 'react'
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom'
import {
  getRememberedUsername,
  getToken,
  login,
  saveToken,
  setRememberedUsername,
} from '@/lib/auth'

export default function LoginPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const from = (location.state as { from?: string } | null)?.from ?? '/'

  const [username, setUsername] = useState(getRememberedUsername())
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(() => getRememberedUsername() !== '')
  const [showPassword, setShowPassword] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [forgotHint, setForgotHint] = useState(false)

  // 已登录则直接进入首页,避免重复登录(渲染期不能调 navigate,用 <Navigate> 声明式重定向)
  if (getToken()) {
    return <Navigate to={from} replace />
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    setForgotHint(false)

    if(!username.trim()) {
      setError('请输入用户名')
      return
    }

    if (!password) {
      setError('请输入密码')
      return
    }

    setSubmitting(true)
    try {
      const token = await login(username.trim(), password)
      saveToken(token)
      setRememberedUsername(remember ? username.trim() : '')
      navigate(from, { replace: true })
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败,请重试')
      setPassword('')
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="flex min-h-screen bg-gray-50">
      {/* 左侧:品牌展示区,小屏隐藏 */}
      <div className="hidden w-1/2 flex-col justify-between bg-linear-to-br from-sky-700 via-blue-700 to-indigo-800 p-12 text-white lg:flex">
        <div className="text-xl font-semibold tracking-wide">知源 AskSource</div>
        <div>
          <h2 className="text-4xl leading-tight font-bold">
            让每一份文档
            <br />
            都成为可用的答案
          </h2>
          <p className="mt-4 text-lg text-indigo-100">
            连接企业知识资产,员工随口一问,即刻获得有据可查的回答。
          </p>
          <ul className="mt-8 space-y-3 text-sm text-indigo-100">
            <li>✓ 告别翻聊天记录,经验不再随人员流动流失</li>
            <li>✓ 每个答案标注出处,引用原文一键可验证</li>
            <li>✓ 支持私有化部署,核心资料永不出内网</li>
          </ul>
        </div>
        <div className="text-sm text-indigo-200">© 2026 知源 AskSource</div>
      </div>

      {/* 右侧:登录表单 */}
      <div className="flex flex-1 items-center justify-center p-6">
        <div className="w-full max-w-md">
          <h1 className="text-2xl font-bold text-gray-900">登录知源工作台</h1>
          <p className="mt-1 text-sm text-gray-500">登录后即可向企业知识随时提问</p>

          {error && (
            <div
              role="alert"
              className="mt-5 rounded-lg border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-600"
            >
              {error}
            </div>
          )}

          <form onSubmit={handleSubmit} className="mt-6 space-y-5" noValidate>
            <div>
              <label htmlFor="username" className="mb-1.5 block text-sm font-medium text-gray-700">
                用户名
              </label>
              <input
                id="username"
                type="text"
                autoComplete="username"
                placeholder="用户名 / 邮箱 / 手机号"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                className="w-full rounded-lg border border-gray-300 bg-white px-3.5 py-2.5 text-sm text-gray-900 placeholder:text-gray-400 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100 focus:outline-none"
              />
            </div>

            <div>
              <div className="mb-1.5 flex items-center justify-between">
                <label htmlFor="password" className="block text-sm font-medium text-gray-700">
                  密码
                </label>
                <button
                  type="button"
                  onClick={() => setForgotHint((v) => !v)}
                  className="text-sm text-indigo-600 hover:text-indigo-500"
                >
                  忘记密码?
                </button>
              </div>
              <div className="relative">
                <input
                  id="password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  placeholder="请输入密码"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  className="w-full rounded-lg border border-gray-300 bg-white px-3.5 py-2.5 pr-11 text-sm text-gray-900 placeholder:text-gray-400 focus:border-indigo-500 focus:ring-2 focus:ring-indigo-100 focus:outline-none"
                />
                {/* 密码可见性切换 */}
                <button
                  type="button"
                  aria-label={showPassword ? '隐藏密码' : '显示密码'}
                  onClick={() => setShowPassword((v) => !v)}
                  className="absolute inset-y-0 right-0 flex items-center pr-3.5 text-gray-400 hover:text-gray-600"
                >
                  {showPassword ? (
                    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-5 w-5">
                      <path d="M3 3l18 18M10.6 10.7a2.5 2.5 0 003.4 3.5M6.4 6.7C4 8.3 2.5 10.7 2 12c1.5 3.5 5 6.5 10 6.5 1.8 0 3.4-.4 4.8-1.1M12 5.5c5 0 8.5 3 10 6.5-.4.9-1.3 2.3-2.7 3.5M9.9 4.9A9.7 9.7 0 0112 4.5" strokeLinecap="round" strokeLinejoin="round" />
                    </svg>
                  ) : (
                    <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-5 w-5">
                      <path d="M2 12c1.5-3.5 5-6.5 10-6.5s8.5 3 10 6.5c-1.5 3.5-5 6.5-10 6.5S3.5 15.5 2 12z" strokeLinecap="round" strokeLinejoin="round" />
                      <circle cx="12" cy="12" r="2.5" />
                    </svg>
                  )}
                </button>
              </div>
              {forgotHint && (
                <p className="mt-2 text-sm text-amber-600">
                  演示环境没有真实邮件服务,忘记密码功能未实现 😉
                </p>
              )}
            </div>

            <label className="flex cursor-pointer items-center gap-2 text-sm text-gray-600 select-none">
              <input
                type="checkbox"
                checked={remember}
                onChange={(e) => setRemember(e.target.checked)}
                className="h-4 w-4 rounded border-gray-300 accent-indigo-600"
              />
              记住我
            </label>

            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded-lg bg-indigo-600 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-indigo-500 active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submitting ? '登录中…' : '登 录'}
            </button>
          </form>

          <p className="mt-6 text-center text-sm text-gray-500">
            还没有账号?{' '}
            <Link to="/register" className="font-medium text-indigo-600 hover:text-indigo-500">
              去注册
            </Link>
          </p>

          <div className="mt-6 rounded-lg bg-gray-100 px-4 py-3 text-center text-xs text-gray-500">
            账号由后端服务签发,没有账号请先<span className="font-medium">注册</span>
          </div>
        </div>
      </div>
    </div>
  )
}
