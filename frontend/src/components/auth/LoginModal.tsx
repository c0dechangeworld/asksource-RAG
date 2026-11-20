/**
 * 全局登录弹窗：ChatGPT 登录弹层同款——遮罩 + 居中白卡（max-w-sm、rounded-2xl、轻投影），
 * 黑圆徽标 + 短标题 + 堆叠字段 + 黑色主按钮，右上角 × 与遮罩点击、Esc 均可关闭。
 *
 * 登录成功不走路由跳转：closeLoginModal + location.reload()——
 * 业务页的登录态是进页快照（getToken() !== null），原地刷新才能拉取登录后的数据，
 * 且用户停留原路径，语义与 ChatGPT 弹窗登录一致。
 * 表单校验/记住我/密码可见性等逻辑平移自退役的独立登录页。
 */
import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { Link } from 'react-router-dom'
import {
  getRememberedUsername,
  login,
  saveToken,
  setRememberedUsername,
} from '@/lib/auth'
import { closeLoginModal, useLoginModalOpen } from '@/lib/authModal'

export default function LoginModal() {
  const open = useLoginModalOpen()
  const [username, setUsername] = useState(getRememberedUsername())
  const [password, setPassword] = useState('')
  const [remember, setRemember] = useState(() => getRememberedUsername() !== '')
  const [showPassword, setShowPassword] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const userRef = useRef<HTMLInputElement>(null)

  // Esc 关闭 + 打开瞬间聚焦用户名（只在弹窗存在期间挂键监听）
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') closeLoginModal()
    }
    window.addEventListener('keydown', onKey)
    userRef.current?.focus()
    return () => window.removeEventListener('keydown', onKey)
  }, [open])

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')

    if (!username.trim()) {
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
      closeLoginModal()
      // 原地刷新：当前页按登录态重新取数（各页 loggedIn 为进页快照）
      window.location.reload()
    } catch (err) {
      setError(err instanceof Error ? err.message : '登录失败，请重试')
      setPassword('')
    } finally {
      setSubmitting(false)
    }
  }

  if (!open) return null

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center p-4">
      <div className="absolute inset-0 bg-black/50" aria-hidden onClick={closeLoginModal} />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="login-modal-title"
        className="relative w-full max-w-sm rounded-2xl border border-gray-200 bg-white p-8 shadow-[0_8px_40px_rgba(0,0,0,0.12)]"
      >
        {/* 关闭 ×：ChatGPT 弹层右上钮，灰圆底 hover 加深 */}
        <button
          type="button"
          onClick={closeLoginModal}
          aria-label="关闭"
          className="absolute right-3 top-3 grid h-8 w-8 place-items-center rounded-full text-gray-500 transition hover:bg-gray-100 hover:text-gray-900"
        >
          <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round">
            <line x1="18" y1="6" x2="6" y2="18" />
            <line x1="6" y1="6" x2="18" y2="18" />
          </svg>
        </button>

        {/* 品牌徽标 + 短标题 */}
        <div className="flex flex-col items-center gap-3">
          <span className="grid h-9 w-9 place-items-center rounded-full bg-black text-base font-bold text-white">
            A
          </span>
          <h2 id="login-modal-title" className="text-lg font-semibold text-gray-900">
            登录 AskSource
          </h2>
        </div>

        {error && (
          <p role="alert" className="mt-4 text-sm text-red-600">
            {error}
          </p>
        )}

        <form onSubmit={handleSubmit} className="mt-6 space-y-5" noValidate>
          <div>
            <label htmlFor="lm-username" className="mb-1.5 block text-sm font-medium text-gray-700">
              用户名
            </label>
            <input
              id="lm-username"
              ref={userRef}
              type="text"
              autoComplete="username"
              placeholder="用户名 / 邮箱 / 手机号"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              className="w-full rounded-lg border border-gray-300 bg-white px-3.5 py-2.5 text-sm text-gray-900 placeholder:text-gray-400 focus:border-gray-400 focus:ring-2 focus:ring-gray-100 focus:outline-none"
            />
          </div>

          <div>
            <label htmlFor="lm-password" className="mb-1.5 block text-sm font-medium text-gray-700">
              密码
            </label>
            <div className="relative">
              <input
                id="lm-password"
                type={showPassword ? 'text' : 'password'}
                autoComplete="current-password"
                placeholder="请输入密码"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                className="w-full rounded-lg border border-gray-300 bg-white px-3.5 py-2.5 pr-11 text-sm text-gray-900 placeholder:text-gray-400 focus:border-gray-400 focus:ring-2 focus:ring-gray-100 focus:outline-none"
              />
              {/* 密码可见性切换 */}
              <button
                type="button"
                aria-label={showPassword ? '隐藏密码' : '显示密码'}
                onClick={() => setShowPassword((v) => !v)}
                className="absolute inset-y-0 right-0 flex items-center pr-3.5 text-gray-400 hover:text-gray-600"
              >
                {showPassword ? (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-5 w-5">
                    <path d="M3 3l18 18M10.6 10.7a2.5 2.5 0 003.4 3.5M6.4 6.7C4 8.3 2.5 10.7 2 12c1.5 3.5 5 6.5 10 6.5 1.8 0 3.4-.4 4.8-1.1M12 5.5c5 0 8.5 3 10 6.5-.4.9-1.3 2.3-2.7 3.5M9.9 4.9A9.7 9.7 0 0112 4.5" strokeLinecap="round" strokeLinejoin="round" />
                  </svg>
                ) : (
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.8" className="h-5 w-5">
                    <path d="M2 12c1.5-3.5 5-6.5 10-6.5s8.5 3 10 6.5c-1.5 3.5-5 6.5-10 6.5S3.5 15.5 2 12z" strokeLinecap="round" strokeLinejoin="round" />
                    <circle cx="12" cy="12" r="2.5" />
                  </svg>
                )}
              </button>
            </div>
          </div>

          <label className="flex cursor-pointer items-center gap-2 text-sm text-gray-600 select-none">
            <input
              type="checkbox"
              checked={remember}
              onChange={(e) => setRemember(e.target.checked)}
              className="h-4 w-4 rounded border-gray-300 accent-gray-900"
            />
            记住我
          </label>

          <button
            type="submit"
            disabled={submitting}
            className="w-full rounded-lg bg-gray-900 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
          >
            {submitting ? '登录中…' : '登录'}
          </button>
        </form>

        <p className="mt-6 text-center text-sm text-gray-500">
          还没有账号?{' '}
          <Link
            to="/register"
            state={{ from: window.location.pathname }}
            onClick={closeLoginModal}
            className="font-medium text-gray-900 underline underline-offset-2 hover:text-gray-600"
          >
            注册账号
          </Link>
        </p>
      </div>
    </div>
  )
}
