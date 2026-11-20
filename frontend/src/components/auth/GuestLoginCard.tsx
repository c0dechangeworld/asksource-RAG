/**
 * 游客登录引导卡：全站页面已对游客开放（2026-11），但个人数据类内容
 * （知识库列表/详情等）接口需登录才能取——此时不渲染裸 401 错误，
 * 而是以此卡片替代主体区，说明登录后能看到什么。
 * 双按钮对齐顶栏游客态样式（登录白底描边 / 免费注册黑实心）；
 * "去登录"拉全局登录弹窗（当前页盖层，不跳转），注册仍为独立页并携带 state.from 供回跳。
 */
import { Link, useLocation } from 'react-router-dom'
import { openLoginModal } from '@/lib/authModal'

interface Props {
  description: string
}

export default function GuestLoginCard({ description }: Props) {
  const { pathname } = useLocation()
  const from = { from: pathname }
  return (
    <div className="flex flex-col items-center justify-center gap-4 rounded-xl border border-dashed border-gray-300 bg-gray-50 px-6 py-20 text-center">
      <span className="grid h-12 w-12 place-items-center rounded-2xl bg-gray-100 text-gray-700">
        <svg
          width={22}
          height={22}
          viewBox="0 0 24 24"
          fill="none"
          stroke="currentColor"
          strokeWidth={2}
          strokeLinecap="round"
          strokeLinejoin="round"
        >
          <rect x="3" y="11" width="18" height="11" rx="2" />
          <path d="M7 11V7a5 5 0 0 1 10 0v4" />
        </svg>
      </span>
      <p className="max-w-sm text-sm text-gray-600">{description}</p>
      <div className="mt-1 flex items-center gap-3">
        <button
          type="button"
          onClick={openLoginModal}
          className="rounded-lg border border-gray-300 bg-white px-5 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
        >
          去登录
        </button>
        <Link
          to="/register"
          state={from}
          className="rounded-lg bg-gray-900 px-5 py-2 text-sm font-medium text-white transition hover:bg-black active:scale-[.99]"
        >
          免费注册
        </Link>
      </div>
    </div>
  )
}
