/**
 * 会话栏（双栏骨架的右栏，ChatGPT 式）：新对话 → 搜索 → 分组列表 → 底部。
 *
 * 三件事决定这里的形态：
 * 1. **URL 是唯一真相**：当前高亮项从 pathname 派生，不持有第二份 currentId，
 *    刷新/前进后退/从 /history 跳转都自然一致；
 * 2. 数据源在 `@/lib/chatHistory` 里按身份切换（服务端分页 vs 本地），这里只认接口；
 * 3. 收起用 CSS 级 w-0 + overflow-hidden，**不做条件卸载**——否则窄屏拖宽后 DOM 已丢，无法恢复。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { Link, useLocation, useNavigate } from 'react-router-dom'
import { chatPath, getConversationSource, subscribeChatChanged } from '@/lib/chatHistory'
import type { ConversationSummary } from '@/lib/chatHistory'
import { clearGuestConversations, listGuestConversations } from '@/lib/chatLocal'
import { getToken } from '@/lib/auth'
import { openLoginModal } from '@/lib/authModal'
import ConversationItem from '@/components/chat/ConversationItem'
import Toast from '@/components/ui/Toast'
import type { ToastTone } from '@/components/ui/Toast'

/** 每次翻一页的条数 */
const PAGE_SIZE = 20
/** 后端 page_size 的上限（Query(le=100)），重拉已翻页窗口时不能超 */
const MAX_PAGE_SIZE = 100

const GROUP_ORDER = ['今天', '昨天', '7 天内', '更早'] as const

/** 按最后活跃时间落到四个组；与列表的服务端排序（last_message_at desc）同向 */
function bucketLabel(iso: string): (typeof GROUP_ORDER)[number] {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '更早'
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const dayDiff = Math.floor((startOfToday - d.getTime()) / 86400000)
  if (dayDiff <= 0) return '今天'
  if (dayDiff === 1) return '昨天'
  if (dayDiff < 7) return '7 天内'
  return '更早'
}

function groupByRecency(items: ConversationSummary[]) {
  const groups = new Map<string, ConversationSummary[]>()
  for (const item of items) {
    const key = bucketLabel(item.updatedAt)
    const bucket = groups.get(key)
    if (bucket) bucket.push(item)
    else groups.set(key, [item])
  }
  return GROUP_ORDER.filter((label) => groups.has(label)).map((label) => ({
    label,
    items: groups.get(label)!,
  }))
}

interface Props {
  open: boolean
  onClose: () => void
}

export default function ConversationSidebar({ open, onClose }: Props) {
  const navigate = useNavigate()
  const { pathname } = useLocation()
  // 身份在一次挂载内不变（登录/登出都会经路由重挂载），进组件时快照即可
  const loggedIn = getToken() !== null
  const [input, setInput] = useState('')
  const [q, setQ] = useState('')
  const [items, setItems] = useState<ConversationSummary[]>([])
  const [total, setTotal] = useState(0)
  const [busy, setBusy] = useState(true)
  const [loadingMore, setLoadingMore] = useState(false)
  const [loadError, setLoadError] = useState('')
  const [toast, setToast] = useState<{ message: string; tone: ToastTone } | null>(null)
  // 已翻到的页数放在 ref：重拉时要按页数放大窗口，但不想让这个值参与 effect 依赖引发二次请求
  const pagesRef = useRef(1)

  // 搜索：登录走服务端 q（debounce 300ms 免每敲一个字打一次接口），游客同样交给 source 过滤
  useEffect(() => {
    const timer = setTimeout(() => setQ(input.trim()), 300)
    return () => clearTimeout(timer)
  }, [input])

  const refresh = useCallback(async () => {
    const pageSize = Math.min(PAGE_SIZE * pagesRef.current, MAX_PAGE_SIZE)
    setBusy(true)
    setLoadError('')
    try {
      const res = await getConversationSource().list({ q, page: 1, pageSize })
      setItems(res.items)
      setTotal(res.total)
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载会话失败')
    } finally {
      setBusy(false)
    }
  }, [q])

  // 只在真的露出来时拉列表：非对话页这栏被 w-0 藏着，白打一次接口没人会看；
  // 重新露出来再拉一次，顺带覆盖在别处（/history）改过的标题/删除行
  useEffect(() => {
    if (!open) return
    void refresh()
  }, [open, refresh])

  // 问答生成结束 / 会话增删后重拉：事件不带数据，重拉语义与服务端分页天然一致
  useEffect(() => subscribeChatChanged(() => void refresh()), [refresh])

  const hasMore = items.length < total

  async function handleLoadMore() {
    setLoadingMore(true)
    try {
      const res = await getConversationSource().list({ q, page: pagesRef.current + 1, pageSize: PAGE_SIZE })
      pagesRef.current += 1
      // 按 key 去重：新会话会顶进上一页，直接 append 可能出现重复行
      setItems((prev) => {
        const seen = new Set(prev.map((c) => c.id))
        return [...prev, ...res.items.filter((c) => !seen.has(c.id))]
      })
      setTotal(res.total)
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '加载更多失败', tone: 'error' })
    } finally {
      setLoadingMore(false)
    }
  }

  function handleSelect(id: string) {
    navigate(chatPath(id))
    // 窄屏下会话栏是抽屉，选完就该让位给正文
    if (window.matchMedia('(max-width: 1023px)').matches) onClose()
  }

  async function handleRename(id: string, title: string) {
    try {
      await getConversationSource().rename(id, title)
      setItems((prev) => prev.map((c) => (c.id === id ? { ...c, title } : c)))
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '重命名失败', tone: 'error' })
    }
  }

  async function handleDelete(id: string, title: string) {
    if (!window.confirm(`确定删除「${title}」？删除后不可恢复`)) return
    try {
      await getConversationSource().remove(id)
      setItems((prev) => prev.filter((c) => c.id !== id))
      setTotal((prev) => Math.max(0, prev - 1))
      // 删的正是当前打开的会话时必须离开它，否则 ChatPage 还挂在一个已不存在的 id 上
      if (pathname === chatPath(id)) navigate('/chat')
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '删除失败', tone: 'error' })
    }
  }

  /** 游客专属：清本地存储后重列；只动本地，服务端与令牌都不参与 */
  function handleClearLocal() {
    if (listGuestConversations().length === 0) return
    if (!window.confirm('确定清空本机保存的全部对话？此操作不可恢复')) return
    clearGuestConversations()
    pagesRef.current = 1
    void refresh()
    setToast({ message: '已清空本地对话', tone: 'success' })
  }

  const groups = groupByRecency(items)

  return (
    <aside
      // 收起时不只是看不见：inert 让整栏退出 tab 序列，否则键盘会一路跳进看不见的搜索框与会话行
      inert={!open}
      aria-hidden={!open}
      className={`absolute inset-y-0 left-14 z-30 shrink-0 overflow-hidden bg-white shadow-xl transition-[width] duration-200 lg:static lg:z-auto lg:shadow-none ${
        open ? 'w-[260px]' : 'w-0'
      }`}
    >
      {/* 内层定宽：外层宽度动画期间文字不被压扁，收起时随 overflow-hidden 一起裁掉 */}
      <div className="flex h-full w-[260px] flex-col border-r border-gray-200">
        <div className="px-2.5 pb-1 pt-2.5">
          <button
            type="button"
            // 已在空新会话上就不制造第二次：/chat 无 id = 尚未发问，再点还是它自己
            disabled={pathname === '/chat'}
            onClick={() => navigate('/chat')}
            className="flex w-full items-center gap-2 rounded-lg bg-gray-900 px-3 py-2 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:bg-gray-200 disabled:text-gray-400"
          >
            <svg width={15} height={15} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round">
              <line x1="12" y1="5" x2="12" y2="19" />
              <line x1="5" y1="12" x2="19" y2="12" />
            </svg>
            新对话
          </button>
        </div>

        <div className="px-2.5 pb-2">
          <div className="relative">
            <svg
              className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-gray-400"
              width={14}
              height={14}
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
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="搜索会话"
              className="w-full rounded-lg border border-gray-200 bg-gray-50 py-1.5 pl-8 pr-2.5 text-sm text-gray-800 placeholder:text-gray-400 focus:border-gray-300 focus:bg-white focus:outline-none"
            />
          </div>
        </div>

        <div className="min-h-0 flex-1 overflow-y-auto px-1.5 pb-2">
          {loadError ? (
            <div className="mx-1 rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-600">
              {loadError}
              <button
                type="button"
                onClick={() => void refresh()}
                className="ml-2 font-medium text-red-700 underline underline-offset-2"
              >
                重试
              </button>
            </div>
          ) : busy && items.length === 0 ? (
            <div className="animate-pulse space-y-1.5 px-1 pt-1">
              {[0, 1, 2, 3].map((i) => (
                <div key={i} className="h-8 rounded-md bg-gray-100" />
              ))}
            </div>
          ) : items.length === 0 ? (
            <p className="px-2 py-6 text-center text-xs text-gray-400">
              {q ? '没有匹配的会话' : '还没有对话，问点什么吧'}
            </p>
          ) : (
            groups.map((group) => (
              <section key={group.label} className="mb-1">
                <h3 className="px-2 pb-1 pt-2 text-[11px] text-gray-400">{group.label}</h3>
                <ul className="space-y-0.5">
                  {group.items.map((item) => (
                    <li key={item.id}>
                      <ConversationItem
                        item={item}
                        active={pathname === chatPath(item.id)}
                        onSelect={handleSelect}
                        onRename={(id, title) => void handleRename(id, title)}
                        onDelete={(id, title) => void handleDelete(id, title)}
                      />
                    </li>
                  ))}
                </ul>
              </section>
            ))
          )}

          {/* 登录态分页：不足一页即隐藏；游客的本地列表一次全给，没有这一行 */}
          {loggedIn && hasMore && (
            <button
              type="button"
              disabled={loadingMore}
              onClick={() => void handleLoadMore()}
              className="mt-1 w-full rounded-md py-1.5 text-xs text-gray-500 transition hover:bg-gray-100 disabled:opacity-60"
            >
              {loadingMore ? '加载中…' : '加载更多'}
            </button>
          )}
        </div>

        {/* 游客底部：一行轻量引导 + 清空本地，不放整页拦门卡 */}
        {!loggedIn && (
          <div className="space-y-2 border-t border-gray-200 px-2.5 py-2.5">
            <p className="text-[11px] leading-relaxed text-gray-400">
              对话保存在本机，登录后可跨设备回看。
            </p>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={openLoginModal}
                className="flex-1 rounded-md border border-gray-300 bg-white px-2 py-1.5 text-xs font-medium text-gray-700 transition hover:bg-gray-50"
              >
                去登录
              </button>
              <Link
                to="/register"
                state={{ from: '/chat' }}
                className="flex-1 rounded-md bg-gray-900 px-2 py-1.5 text-center text-xs font-medium text-white transition hover:bg-black"
              >
                免费注册
              </Link>
            </div>
            <button
              type="button"
              onClick={handleClearLocal}
              className="text-[11px] text-gray-400 underline underline-offset-2 transition hover:text-red-600"
            >
              清空本地对话
            </button>
          </div>
        )}
      </div>

      {toast && <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />}
    </aside>
  )
}
