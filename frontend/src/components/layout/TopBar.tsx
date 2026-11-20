/**
 * 顶部横栏：品牌徽标即折叠钮(ChatGPT 左上角同形) · 字标 · 全局搜索(占位) · 通知(占位) · 用户区。
 * 骨架对游客开放（对话页），游客态右上角直给"登录 / 免费注册"双按钮（登录弹全局弹窗），登录后换成头像下拉。
 */
import { useEffect, useRef, useState } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { getToken, logout } from '@/lib/auth'
import { openLoginModal } from '@/lib/authModal'

interface Props {
  onToggleSidebar: () => void
  /** 会话栏只在对话页存在；别的页面这颗 Logo 的语义就从「切换侧栏」换成「去对话并展开列表」 */
  sidebarVisible: boolean
}

export default function TopBar({ onToggleSidebar, sidebarVisible }: Props) {
  const navigate = useNavigate()
  const token = getToken()
  const [menuOpen, setMenuOpen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  // 点击外部关闭下拉
  useEffect(() => {
    if (!menuOpen) return
    const onDocClick = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setMenuOpen(false)
      }
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [menuOpen])

  async function handleLogout() {
    setMenuOpen(false)
    await logout(token)
    navigate('/login', { replace: true })
  }

  const initial = (token?.username ?? 'U').charAt(0).toUpperCase()

  return (
    <header className="flex h-14 shrink-0 items-center gap-4 border-b border-gray-200 bg-white px-4">
      {/* 左上角：ChatGPT 同款——品牌图标本身就是侧栏折叠开关（不另设汉堡钮） */}
      <button
        type="button"
        onClick={onToggleSidebar}
        aria-label={sidebarVisible ? '切换侧栏' : '回到对话'}
        title={sidebarVisible ? '切换侧栏' : '回到对话'}
        className="grid h-7 w-7 shrink-0 place-items-center rounded-full bg-black text-sm font-bold text-white transition hover:opacity-80 active:scale-[.96]"
      >
        A
      </button>

      {/* 字标：中量字重紧字距，点击回首页 */}
      <Link to="/" className="text-[17px] font-medium tracking-tight text-gray-900">
        AskSource
      </Link>

      {/* 全局搜索(占位) */}
      <div className="ml-6 hidden min-w-0 flex-1 md:block">
        <div className="relative max-w-md">
          <svg
            className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-400"
            width={16}
            height={16}
            viewBox="0 0 24 24"
            fill="none"
            stroke="currentColor"
            strokeWidth={2}
            strokeLinecap="round"
          >
            <circle cx="11" cy="11" r="8" />
            <line x1="21" y1="21" x2="16.65" y2="16.65" />
          </svg>
          <input
            type="search"
            disabled
            placeholder="全局搜索(即将上线)"
            className="w-full rounded-md border border-gray-200 bg-gray-50 py-1.5 pl-8 pr-3 text-sm text-gray-500 placeholder:text-gray-400"
          />
        </div>
      </div>

      <div className="ml-auto flex items-center gap-2">
        {/* 通知铃(占位)：未登录不展示——消息属于会话数据，游客无此上下文 */}
        {token && (
          <button
            type="button"
            aria-label="通知"
            className="relative rounded-md p-2.5 text-gray-600 transition hover:bg-gray-100"
          >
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
              <path d="M18 8A6 6 0 0 0 6 8c0 7-3 9-3 9h18s-3-2-3-9" />
              <path d="M13.73 21a2 2 0 0 1-3.46 0" />
            </svg>
            <span className="absolute right-1.5 top-1.5 h-2 w-2 rounded-full bg-red-500" />
          </button>
        )}

        {/* 登录态：头像 + 下拉；游客态：登录/免费注册双按钮（主 CTA 直接暴露，字号留白加大） */}
        {token ? (
          <div className="relative" ref={menuRef}>
            <button
              type="button"
              onClick={() => setMenuOpen((v) => !v)}
              className="flex items-center gap-2 rounded-full py-1 pl-1 pr-2 transition hover:bg-gray-100"
              aria-haspopup="menu"
              aria-expanded={menuOpen}
            >
              <span className="grid h-7 w-7 place-items-center rounded-full bg-gray-900 text-sm font-semibold text-white">
                {initial}
              </span>
              <span className="hidden text-sm text-gray-700 sm:inline">{token.username}</span>
              <svg
                width={12}
                height={12}
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth={2}
                strokeLinecap="round"
                strokeLinejoin="round"
                className={`text-gray-500 transition-transform ${menuOpen ? 'rotate-180' : ''}`}
              >
                <polyline points="6 9 12 15 18 9" />
              </svg>
            </button>

            {menuOpen && (
              <div className="absolute right-0 top-full z-20 mt-1.5 w-56 overflow-hidden rounded-lg border border-gray-200 bg-white shadow-lg">
                <div className="border-b border-gray-100 px-3 py-2.5">
                  <div className="text-sm font-medium text-gray-900">{token.username}</div>
                  <div className="mt-0.5 text-xs text-gray-500">登录于 {new Date(token.loginAt).toLocaleString()}</div>
                </div>
                <button
                  type="button"
                  onClick={handleLogout}
                  className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm text-red-600 transition hover:bg-red-50"
                >
                  <svg
                    width={16}
                    height={16}
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth={2}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                  >
                    <path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4" />
                    <polyline points="16 17 21 12 16 7" />
                    <line x1="21" y1="12" x2="9" y2="12" />
                  </svg>
                  退出登录
                </button>
              </div>
            )}
          </div>
        ) : (
          <div className="flex items-center gap-3">
            {/* 登录改为全局弹窗（ChatGPT 式），不再跳独立页 */}
            <button
              type="button"
              onClick={openLoginModal}
              className="rounded-lg border border-gray-300 bg-white px-5 py-2 text-base font-medium text-gray-700 transition hover:border-gray-400 hover:bg-gray-50 hover:text-gray-900"
            >
              登录
            </button>
            <Link
              to="/register"
              className="rounded-lg bg-gray-900 px-5 py-2 text-base font-medium text-white shadow-sm transition hover:bg-black active:scale-[.99]"
            >
              免费注册
            </Link>
          </div>
        )}
      </div>
    </header>
  )
}
