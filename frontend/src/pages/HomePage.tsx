import { getToken } from '@/lib/auth'

/**
 * 首页(登录后的落地页)。
 * 用户区/登出已由 TopBar 承担，这里只留一份轻量欢迎卡片与令牌摘要。
 */
export default function HomePage() {
  const token = getToken()

  return (
    <div className="mx-auto max-w-4xl p-8">
      <div className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm">
        <h1 className="text-2xl font-semibold text-gray-900">
          欢迎回来,{token?.username ?? '用户'} 👋
        </h1>
        <p className="mt-1 text-sm text-gray-500">
          从左侧栏选择一个功能开始使用。
        </p>

        <dl className="mt-6 grid grid-cols-1 gap-4 border-t border-gray-100 pt-4 text-sm sm:grid-cols-2">
          <div>
            <dt className="text-gray-500">登录时间</dt>
            <dd className="mt-0.5 font-medium text-gray-900">
              {token ? new Date(token.loginAt).toLocaleString() : '-'}
            </dd>
          </div>
          <div>
            <dt className="text-gray-500">Access Token</dt>
            <dd className="mt-0.5 font-mono text-gray-900">
              {token ? `${token.accessToken.slice(0, 12)}…` : '-'}
            </dd>
          </div>
        </dl>
      </div>
    </div>
  )
}
