/**
 * 知识库页：展示"我的知识库"列表 + 新建入口。
 * 游客可进页（全站开放）：列表接口需登录，未登录不发请求、主体区换 GuestLoginCard 引导。
 * 新建走弹窗（KbFormModal）；成功后关弹窗、乐观前置新库到列表并弹 Toast。
 * 列表接口 GET /api/kb/v1/bases；创建 POST 同名返回 409（弹窗内就地提示）。
 * 「共享」弹可见性选择对话框（KbShareModal），PATCH /bases/{id} 真实提交 visibility。
 */
import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { listKnowledgeBases, VISIBILITY_LABELS } from '@/lib/kb'
import type { KbVisibility, KnowledgeBase } from '@/lib/kb'
import { getToken } from '@/lib/auth'
import GuestLoginCard from '@/components/auth/GuestLoginCard'
import KbFormModal from '@/components/kb/KbFormModal'
import KbShareModal from '@/components/kb/KbShareModal'
import Toast from '@/components/ui/Toast'
import type { ToastTone } from '@/components/ui/Toast'

interface ToastState {
  message: string
  tone: ToastTone
}

function formatDate(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString()
}

export default function KBPage() {
  const navigate = useNavigate()
  // 本页取数全部依赖登录态，组件生命周期内不跨登录切换（登录后回跳会重挂载），进页时快照即可
  const loggedIn = getToken() !== null
  const [kbs, setKbs] = useState<KnowledgeBase[]>([])
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  // 共享弹窗的目标库；null = 关闭
  const [shareTarget, setShareTarget] = useState<KnowledgeBase | null>(null)
  const [toast, setToast] = useState<ToastState | null>(null)

  const refresh = useCallback(async () => {
    if (!loggedIn) return // 游客不发请求，避免裸 401 错误条
    setLoading(true)
    setLoadError('')
    try {
      setKbs(await listKnowledgeBases())
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载知识库失败')
    } finally {
      setLoading(false)
    }
  }, [loggedIn])

  useEffect(() => {
    void refresh()
  }, [refresh])

  function handleCreated(kb: KnowledgeBase) {
    setModalOpen(false)
    setKbs((prev) => [kb, ...prev]) // 乐观前置，避免整表刷新闪烁
    setToast({ message: `知识库「${kb.name}」创建成功`, tone: 'success' })
  }

  /** 打开共享弹窗。卡片整体 role=button，须截住 click 冒泡，否则误跳详情页 */
  function handleShare(e: React.MouseEvent, kb: KnowledgeBase) {
    e.stopPropagation()
    setShareTarget(kb)
  }

  /** 共享提交成功：用后端快照替换对应项（徽标随之刷新） */
  function handleShareUpdated(updated: KnowledgeBase) {
    setKbs((prev) => prev.map((k) => (k.id === updated.id ? updated : k)))
    setShareTarget(null)
    setToast({
      message: `知识库「${updated.name}」已设为${VISIBILITY_LABELS[updated.visibility]}`,
      tone: 'success',
    })
  }

  /** 键盘直达卡片时 Enter/空格会同时触发按钮 keydown 冒泡；在卡片层统一拦来自按钮的冒泡 */
  function cardKeyDown(e: React.KeyboardEvent, kb: KnowledgeBase) {
    if ((e.target as HTMLElement).closest('button')) return // 按钮自己的事件不触发导航
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      navigate(`/kb/${kb.id}`)
    }
  }

  return (
    <div className="mx-auto w-full max-w-5xl p-6">
      {/* 页头 */}
      <div className="flex items-center justify-between">
        <div>
          <h1 className="text-xl font-semibold text-gray-900">我的知识库</h1>
          <p className="mt-1 text-sm text-gray-500">管理你的私有知识库，用于文档问答。</p>
        </div>
        <button
          type="button"
          onClick={() => (loggedIn ? setModalOpen(true) : navigate('/login', { state: { from: '/kb' } }))}
          className="rounded-lg bg-gray-900 px-4 py-2 text-sm font-medium text-white transition hover:bg-black active:scale-[.99]"
        >
          + 新建知识库
        </button>
      </div>

      {/* 主体状态区：游客 → 登录引导；登录态 → 加载/错误/空/列表 */}
      <div className="mt-6">
        {!loggedIn ? (
          <GuestLoginCard description="知识库与你的账号绑定，登录或注册后即可创建、共享和管理。" />
        ) : loading ? (
          <p className="py-16 text-center text-sm text-gray-400">加载中…</p>
        ) : loadError ? (
          <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-600">
            {loadError}
            <button
              type="button"
              onClick={() => void refresh()}
              className="ml-3 font-medium text-red-700 underline underline-offset-2"
            >
              重试
            </button>
          </div>
        ) : kbs.length === 0 ? (
          <div className="flex flex-col items-center justify-center gap-2 rounded-xl border border-dashed border-gray-300 bg-gray-50 py-20 text-center">
            <p className="text-sm text-gray-500">还没有知识库</p>
            <button
              type="button"
              onClick={() => setModalOpen(true)}
              className="text-sm font-medium text-gray-900 underline underline-offset-2 hover:text-gray-600"
            >
              创建第一个知识库
            </button>
          </div>
        ) : (
          <ul className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {kbs.map((kb) => (
              <li
                key={kb.id}
                role="button"
                tabIndex={0}
                onClick={() => navigate(`/kb/${kb.id}`)}
                onKeyDown={(e) => cardKeyDown(e, kb)}
                className="flex cursor-pointer flex-col rounded-xl border border-gray-200 bg-white p-4 shadow-sm outline-none transition hover:shadow-md focus-visible:ring-2 focus-visible:ring-gray-400"
              >
                <div className="flex items-start justify-between gap-2">
                  <h3 className="truncate text-base font-medium text-gray-900" title={kb.name}>
                    {kb.name}
                  </h3>
                  <div className="flex shrink-0 items-center gap-1.5">
                    {/* 非私有时提示共享状态；private 不占位 */}
                    {kb.visibility !== 'private' && (
                      <span className="rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-600">
                        {VISIBILITY_LABELS[kb.visibility as KbVisibility] ?? kb.visibility}
                      </span>
                    )}
                    <span className="rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-500">
                      {kb.status}
                    </span>
                  </div>
                </div>
                <p className="mt-1.5 line-clamp-2 min-h-[2.5rem] text-sm text-gray-500">
                  {kb.description || '暂无描述'}
                </p>
                <div className="mt-3 flex items-center justify-between border-t border-gray-100 pt-2 text-xs text-gray-400">
                  <span>维度 {kb.embedding_dim}</span>
                  <span title={kb.create_time}>{formatDate(kb.create_time)}</span>
                </div>
                {/* 共享入口：弹可见性选择对话框，真实 PATCH 提交；onClick 拦冒泡防误触卡片导航 */}
                <button
                  type="button"
                  onClick={(e) => handleShare(e, kb)}
                  className="mt-2.5 self-start rounded-md border border-gray-300 px-2.5 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-50"
                >
                  共享
                </button>
              </li>
            ))}
          </ul>
        )}
      </div>

      <KbFormModal open={modalOpen} onClose={() => setModalOpen(false)} onCreated={handleCreated} />

      <KbShareModal
        open={shareTarget !== null}
        kb={shareTarget}
        onClose={() => setShareTarget(null)}
        onUpdated={handleShareUpdated}
      />

      {toast && (
        <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />
      )}
    </div>
  )
}
