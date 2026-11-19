import { useState } from 'react'
import type { FormEvent } from 'react'
import { Link, Navigate, useLocation, useNavigate } from 'react-router-dom'
import { getToken, register, saveToken } from '@/lib/auth'

// 与后端 UserCreate 校验规则保持一致（schemas/user.py）
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
const PHONE_RE = /^1\d{10}$/

type FieldErrors = Partial<Record<'username' | 'email' | 'password' | 'phone' | 'nickname', string>>

export default function RegisterPage() {
  const navigate = useNavigate()
  const location = useLocation()
  const from = (location.state as { from?: string } | null)?.from ?? '/'

  const [username, setUsername] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [phone, setPhone] = useState('')
  const [nickname, setNickname] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [fieldErrors, setFieldErrors] = useState<FieldErrors>({})

  // 已登录则直接进入首页,避免重复注册(渲染期不能调 navigate,用 <Navigate> 声明式重定向)
  if (getToken()) {
    return <Navigate to={from} replace />
  }

  /** 前端校验：镜像后端规则，提交前逐字段拦截 */
  function validate(): FieldErrors {
    const errs: FieldErrors = {}
    const u = username.trim()
    const e = email.trim()
    const p = phone.trim()
    const n = nickname.trim()

    if (!u) errs.username = '请输入用户名'
    else if (u.length < 3 || u.length > 64) errs.username = '用户名需 3-64 个字符'

    if (!e) errs.email = '请输入邮箱'
    else if (!EMAIL_RE.test(e)) errs.email = '邮箱格式不正确'

    if (!password) errs.password = '请输入密码'
    else if (password.length < 8) errs.password = '密码至少 8 位'
    else if (!/[a-z]/.test(password)) errs.password = '密码需包含小写字母'
    else if (!/[A-Z]/.test(password)) errs.password = '密码需包含大写字母'
    else if (!/\d/.test(password)) errs.password = '密码需包含数字'

    if (p && !PHONE_RE.test(p)) errs.phone = '手机号需为 1 开头的 11 位数字'

    if (n.length > 64) errs.nickname = '昵称最多 64 个字符'

    return errs
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')

    const errs = validate()
    setFieldErrors(errs)
    if (Object.keys(errs).length > 0) return

    setSubmitting(true)
    try {
      const token = await register({
        username: username.trim(),
        email: email.trim(),
        password,
        phone: phone.trim() || undefined,
        nickname: nickname.trim() || undefined,
      })
      saveToken(token)
      navigate(from, { replace: true })
    } catch (err) {
      // 后端 AuthError / FastAPI detail 已被 http.ts 抛成 Error,这里透传文案
      setError(err instanceof Error ? err.message : '注册失败,请重试')
    } finally {
      setSubmitting(false)
    }
  }

  // 输入框统一样式;有错误时用红色描边提示
  const inputCls = (hasError?: string) =>
    `w-full rounded-lg border bg-white px-3.5 py-2.5 text-sm text-gray-900 placeholder:text-gray-400 focus:outline-none focus:ring-2 ${
      hasError
        ? 'border-red-300 focus:border-red-500 focus:ring-red-100'
        : 'border-gray-300 focus:border-gray-400 focus:ring-gray-100'
    }`

  return (
    <div className="flex min-h-screen bg-gray-50">
      {/* 左侧:品牌展示区,小屏隐藏 */}
      <div className="hidden w-1/2 flex-col justify-between bg-linear-to-br from-gray-900 via-gray-800 to-black p-12 text-white lg:flex">
        <div className="text-xl font-semibold tracking-wide">知源 AskSource</div>
        <div>
          <h2 className="text-4xl leading-tight font-bold">
            开启你的
            <br />
            企业知识之旅
          </h2>
          <p className="mt-4 text-lg text-gray-300">
            创建账号,把散落的文档变成随口可问、有据可查的答案。
          </p>
          <ul className="mt-8 space-y-3 text-sm text-gray-300">
            <li>✓ 一分钟注册,即刻体验智能问答</li>
            <li>✓ 每个答案标注出处,引用原文一键可验证</li>
            <li>✓ 支持私有化部署,核心资料永不出内网</li>
          </ul>
        </div>
        <div className="text-sm text-gray-500">© 2026 知源 AskSource</div>
      </div>

      {/* 右侧:注册表单 */}
      <div className="flex flex-1 items-center justify-center p-6">
        <div className="w-full max-w-md">
          <h1 className="text-2xl font-bold text-gray-900">注册知源账号</h1>
          <p className="mt-1 text-sm text-gray-500">填写以下信息,即可创建你的工作台账号</p>

          {error && (
            <div
              role="alert"
              className="mt-5 rounded-lg border border-red-200 bg-red-50 px-4 py-2.5 text-sm text-red-600"
            >
              {error}
            </div>
          )}

          <form onSubmit={handleSubmit} className="mt-6 space-y-5" noValidate>
            {/* 用户名 */}
            <div>
              <label htmlFor="username" className="mb-1.5 block text-sm font-medium text-gray-700">
                用户名 <span className="text-red-500">*</span>
              </label>
              <input
                id="username"
                type="text"
                autoComplete="username"
                placeholder="3-64 个字符"
                value={username}
                onChange={(e) => {
                  setUsername(e.target.value)
                  if (fieldErrors.username) setFieldErrors((f) => ({ ...f, username: undefined }))
                }}
                className={inputCls(fieldErrors.username)}
              />
              {fieldErrors.username && (
                <p className="mt-1 text-xs text-red-500">{fieldErrors.username}</p>
              )}
            </div>

            {/* 邮箱 */}
            <div>
              <label htmlFor="email" className="mb-1.5 block text-sm font-medium text-gray-700">
                邮箱 <span className="text-red-500">*</span>
              </label>
              <input
                id="email"
                type="email"
                autoComplete="email"
                placeholder="you@example.com"
                value={email}
                onChange={(e) => {
                  setEmail(e.target.value)
                  if (fieldErrors.email) setFieldErrors((f) => ({ ...f, email: undefined }))
                }}
                className={inputCls(fieldErrors.email)}
              />
              {fieldErrors.email && <p className="mt-1 text-xs text-red-500">{fieldErrors.email}</p>}
            </div>

            {/* 密码 */}
            <div>
              <label htmlFor="password" className="mb-1.5 block text-sm font-medium text-gray-700">
                密码 <span className="text-red-500">*</span>
              </label>
              <div className="relative">
                <input
                  id="password"
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="new-password"
                  placeholder="至少 8 位,含大小写字母和数字"
                  value={password}
                  onChange={(e) => {
                    setPassword(e.target.value)
                    if (fieldErrors.password) setFieldErrors((f) => ({ ...f, password: undefined }))
                  }}
                  className={`${inputCls(fieldErrors.password)} pr-11`}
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
              {fieldErrors.password && (
                <p className="mt-1 text-xs text-red-500">{fieldErrors.password}</p>
              )}
            </div>

            {/* 手机号(选填) */}
            <div>
              <label htmlFor="phone" className="mb-1.5 block text-sm font-medium text-gray-700">
                手机号<span className="ml-1 text-xs text-gray-400">选填</span>
              </label>
              <input
                id="phone"
                type="tel"
                autoComplete="tel"
                inputMode="numeric"
                placeholder="1 开头的 11 位手机号"
                value={phone}
                onChange={(e) => {
                  setPhone(e.target.value)
                  if (fieldErrors.phone) setFieldErrors((f) => ({ ...f, phone: undefined }))
                }}
                className={inputCls(fieldErrors.phone)}
              />
              {fieldErrors.phone && <p className="mt-1 text-xs text-red-500">{fieldErrors.phone}</p>}
            </div>

            {/* 昵称(选填) */}
            <div>
              <label htmlFor="nickname" className="mb-1.5 block text-sm font-medium text-gray-700">
                昵称<span className="ml-1 text-xs text-gray-400">选填</span>
              </label>
              <input
                id="nickname"
                type="text"
                autoComplete="nickname"
                placeholder="展示名称,不填默认用用户名"
                value={nickname}
                onChange={(e) => {
                  setNickname(e.target.value)
                  if (fieldErrors.nickname) setFieldErrors((f) => ({ ...f, nickname: undefined }))
                }}
                className={inputCls(fieldErrors.nickname)}
              />
              {fieldErrors.nickname && (
                <p className="mt-1 text-xs text-red-500">{fieldErrors.nickname}</p>
              )}
            </div>

            <button
              type="submit"
              disabled={submitting}
              className="w-full rounded-lg bg-gray-900 px-4 py-2.5 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submitting ? '注册中…' : '注 册'}
            </button>
          </form>

          <p className="mt-6 text-center text-sm text-gray-500">
            已有账号?{' '}
            <Link to="/login" className="font-medium text-gray-900 underline underline-offset-2 hover:text-gray-600">
              去登录
            </Link>
          </p>
        </div>
      </div>
    </div>
  )
}
