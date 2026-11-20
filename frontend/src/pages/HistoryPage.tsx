/**
 * 历史页：会话的批量管理入口（表格 + 服务端分页 + 标题搜索 + 行内重命名/删除）。
 * 侧栏只做轻量导航，这里做全量管理，二者共用 @/lib/chatHistory 的数据源，各取所需、不共享逻辑。
 * 游客态展示本机保存的会话（localStorage 全量）并给登录引导——登录只换数据源，
 * 游客历史不回溯迁移，所以在这里游客看到的与服务端列表永远是两回事。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { chatPath, emitChatChanged, getConversationSource, subscribeChatChanged } from '@/lib/chatHistory'
import type { ConversationSummary } from '@/lib/chatHistory'
import { getToken } from '@/lib/auth'
import { openLoginModal } from '@/lib/authModal'
import Toast from '@/components/ui/Toast'
import type { ToastTone } from '@/components/ui/Toast'

const PAGE_SIZE = 20

function formatDateTime(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString()
}

export default function HistoryPage() {
  const navigate = useNavigate()
  const loggedIn = getToken() !== null
  const [rows, setRows] = useState<ConversationSummary[]>([])
  const [total, setTotal] = useState(0)
  const [page, setPage] = useState(1)
  const [input, setInput] = useState('')
  const [q, setQ] = useState('')
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  // 正在改名的行 id 与草稿；null = 没有行在编辑
  const [editingId, setEditingId] = useState<string | null>(null)
  const [draft, setDraft] = useState('')
  // Esc 退出后可能紧跟着一个 blur，用它把那次 blur 的提交拦掉
  const canceledRef = useRef(false)
  const [toast, setToast] = useState<{ message: string; tone: ToastTone } | null>(null)

  // 搜索：服务端标题模糊匹配（游客由本地源就地过滤），debounce 免每敲一字打一次接口
  useEffect(() => {
    const timer = setTimeout(() => setQ(input.trim()), 300)
    return () => clearTimeout(timer)
  }, [input])

  // 换了搜索词就回第一页，否则停在一个必然为空的页码上
  useEffect(() => setPage(1), [q])

  const refresh = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const res = await getConversationSource().list({ q, page, pageSize: PAGE_SIZE })
      setRows(res.items)
      setTotal(res.total)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载会话失败')
    } finally {
      setLoading(false)
    }
  }, [q, page])

  useEffect(() => {
    void refresh()
  }, [refresh])

  // 侧栏/对话页增删改过会话，这里跟着重拉一次，两份视图不会各说各话
  useEffect(() => subscribeChatChanged(() => void refresh()), [refresh])

  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE))

  async function handleRename(id: string, title: string) {
    setEditingId(null)
    const current = rows.find((r) => r.id === id)
    // 空标题与未改动都不提交：blur 退出同样走这里，免得把 PATCH 当默认动作打出去
    if (!current || !title || current.title === title) return
    try {
      await getConversationSource().rename(id, title)
      setRows((prev) => prev.map((r) => (r.id === id ? { ...r, title } : r)))
      // 会话栏常驻但此刻被路由藏着，不广播的话回到 /chat 会看到旧标题
      emitChatChanged()
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '重命名失败', tone: 'error' })
    }
  }

  async function handleDelete(row: ConversationSummary) {
    if (!window.confirm(`确定删除「${row.title}」？删除后不可恢复`)) return
    try {
      await getConversationSource().remove(row.id)
      setRows((prev) => prev.filter((r) => r.id !== row.id))
      setTotal((prev) => Math.max(0, prev - 1))
      emitChatChanged()
      setToast({ message: '会话已删除', tone: 'success' })
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '删除失败', tone: 'error' })
    }
  }

  return (
    <div className="mx-auto w-full max-w-5xl p-6">
      <div className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold text-gray-900">历史会话</h1>
          <p className="mt-1 text-sm text-gray-500">
            {loggedIn ? '按最后活动排序，可搜索标题、改名或删除。' : '以下对话保存在本机，登录后可跨设备回看。'}
          </p>
        </div>
        <div className="relative w-full max-w-xs">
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
            value={input}
            onChange={(e) => setInput(e.target.value)}
            placeholder="按标题搜索"
            className="w-full rounded-lg border border-gray-200 bg-white py-1.5 pl-8 pr-3 text-sm text-gray-800 placeholder:text-gray-400 focus:border-gray-300 focus:outline-none"
          />
        </div>
      </div>

      {!loggedIn && (
        <div className="mt-4 flex flex-wrap items-center gap-3 rounded-lg border border-gray-200 bg-white px-4 py-3 text-sm text-gray-600">
          登录后会话会存到你的账号下，换设备也能接着问。
          <div className="ml-auto flex items-center gap-2">
            <button
              type="button"
              onClick={openLoginModal}
              className="rounded-lg border border-gray-300 bg-white px-4 py-1.5 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
            >
              去登录
            </button>
            <button
              type="button"
              onClick={() => navigate('/register', { state: { from: '/history' } })}
              className="rounded-lg bg-gray-900 px-4 py-1.5 text-sm font-medium text-white transition hover:bg-black"
            >
              免费注册
            </button>
          </div>
        </div>
      )}

      <div className="mt-4 overflow-hidden rounded-xl border border-gray-200 bg-white">
        {error ? (
          <div className="px-4 py-10 text-center text-sm text-red-600">
            {error}
            <button
              type="button"
              onClick={() => void refresh()}
              className="ml-3 font-medium underline underline-offset-2"
            >
              重试
            </button>
          </div>
        ) : loading && rows.length === 0 ? (
          <div className="animate-pulse space-y-2 p-4">
            {[0, 1, 2].map((i) => (
              <div key={i} className="h-9 rounded-md bg-gray-100" />
            ))}
          </div>
        ) : rows.length === 0 ? (
          <div className="px-4 py-16 text-center text-sm text-gray-400">
            {q ? '没有匹配的会话' : '还没有历史会话'}
          </div>
        ) : (
          <table className="w-full text-sm">
            <thead className="border-b border-gray-200 bg-gray-50 text-left text-xs text-gray-500">
              <tr>
                <th className="px-4 py-2.5 font-medium">标题</th>
                <th className="w-20 px-4 py-2.5 text-right font-medium">消息数</th>
                <th className="w-44 px-4 py-2.5 font-medium">创建时间</th>
                <th className="w-44 px-4 py-2.5 font-medium">最后活动</th>
                <th className="w-40 px-4 py-2.5 text-right font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {rows.map((row) => (
                <tr key={row.id} className="transition hover:bg-gray-50/80">
                  <td className="max-w-0 px-4 py-2.5">
                    {editingId === row.id ? (
                      <input
                        autoFocus
                        value={draft}
                        onChange={(e) => setDraft(e.target.value)}
                        onBlur={() => {
                          if (canceledRef.current) {
                            canceledRef.current = false
                            return
                          }
                          void handleRename(row.id, draft.trim())
                        }}
                        onKeyDown={(e) => {
                          // 提交只走 blur 一条路：Enter 直接交还焦点，否则 Enter+blur 会发出两次 PATCH
                          if (e.key === 'Enter') {
                            e.preventDefault()
                            e.currentTarget.blur()
                          } else if (e.key === 'Escape') {
                            canceledRef.current = true
                            setEditingId(null)
                          }
                        }}
                        className="w-full rounded-md border border-gray-300 px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-gray-300"
                      />
                    ) : (
                      <button
                        type="button"
                        onClick={() => navigate(chatPath(row.id))}
                        title={row.title}
                        className="block w-full truncate text-left text-gray-900 hover:underline"
                      >
                        {row.title}
                      </button>
                    )}
                  </td>
                  <td className="px-4 py-2.5 text-right text-gray-500">{row.messageCount}</td>
                  <td className="px-4 py-2.5 text-gray-500">{formatDateTime(row.createdAt)}</td>
                  <td className="px-4 py-2.5 text-gray-500">{formatDateTime(row.updatedAt)}</td>
                  <td className="px-4 py-2.5 text-right">
                    <div className="inline-flex items-center gap-2">
                      <button
                        type="button"
                        onClick={() => {
                          canceledRef.current = false
                          setEditingId(row.id)
                          setDraft(row.title)
                        }}
                        className="rounded-md border border-gray-300 px-2.5 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-100"
                      >
                        重命名
                      </button>
                      <button
                        type="button"
                        onClick={() => void handleDelete(row)}
                        className="rounded-md border border-red-200 px-2.5 py-1 text-xs font-medium text-red-600 transition hover:bg-red-50"
                      >
                        删除
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        )}

        {/* 分页：后端信封给 total，游客源同样返回 total（本地条数） */}
        {!error && total > PAGE_SIZE && (
          <div className="flex items-center justify-between border-t border-gray-200 px-4 py-2.5 text-sm text-gray-500">
            <span>
              共 {total} 条 · 第 {page} / {pageCount} 页
            </span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                className="rounded-md border border-gray-300 px-3 py-1 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
              >
                上一页
              </button>
              <button
                type="button"
                disabled={page >= pageCount}
                onClick={() => setPage((p) => Math.min(pageCount, p + 1))}
                className="rounded-md border border-gray-300 px-3 py-1 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-40"
              >
                下一页
              </button>
            </div>
          </div>
        )}
      </div>

      {toast && <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />}
    </div>
  )
}
