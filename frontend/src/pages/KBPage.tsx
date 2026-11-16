/**
 * 知识库页：展示"我的知识库"列表 + 新建入口。
 * 新建走弹窗（KbFormModal）；成功后关弹窗、乐观前置新库到列表并弹 Toast。
 * 列表接口 GET /api/kb/v1/bases；创建 POST 同名返回 409（弹窗内就地提示）。
 */
import { useCallback, useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { listKnowledgeBases } from '@/lib/kb'
import type { KnowledgeBase } from '@/lib/kb'
import KbFormModal from '@/components/kb/KbFormModal'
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
  const [kbs, setKbs] = useState<KnowledgeBase[]>([])
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [modalOpen, setModalOpen] = useState(false)
  const [toast, setToast] = useState<ToastState | null>(null)

  const refresh = useCallback(async () => {
    setLoading(true)
    setLoadError('')
    try {
      setKbs(await listKnowledgeBases())
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : '加载知识库失败')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    void refresh()
  }, [refresh])

  function handleCreated(kb: KnowledgeBase) {
    setModalOpen(false)
    setKbs((prev) => [kb, ...prev]) // 乐观前置，避免整表刷新闪烁
    setToast({ message: `知识库「${kb.name}」创建成功`, tone: 'success' })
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
          onClick={() => setModalOpen(true)}
          className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-indigo-500 active:scale-[.99]"
        >
          + 新建知识库
        </button>
      </div>

      {/* 主体状态区 */}
      <div className="mt-6">
        {loading ? (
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
              className="text-sm font-medium text-indigo-600 hover:text-indigo-500"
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
                onKeyDown={(e) => {
                  if (e.key === 'Enter' || e.key === ' ') {
                    e.preventDefault()
                    navigate(`/kb/${kb.id}`)
                  }
                }}
                className="flex cursor-pointer flex-col rounded-xl border border-gray-200 bg-white p-4 shadow-sm outline-none transition hover:shadow-md focus-visible:ring-2 focus-visible:ring-indigo-400"
              >
                <div className="flex items-start justify-between gap-2">
                  <h3 className="truncate text-base font-medium text-gray-900" title={kb.name}>
                    {kb.name}
                  </h3>
                  <span className="shrink-0 rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-500">
                    {kb.status}
                  </span>
                </div>
                <p className="mt-1.5 line-clamp-2 min-h-[2.5rem] text-sm text-gray-500">
                  {kb.description || '暂无描述'}
                </p>
                <div className="mt-3 flex items-center justify-between border-t border-gray-100 pt-2 text-xs text-gray-400">
                  <span>维度 {kb.embedding_dim}</span>
                  <span title={kb.create_time}>{formatDate(kb.create_time)}</span>
                </div>
              </li>
            ))}
          </ul>
        )}
      </div>

      <KbFormModal open={modalOpen} onClose={() => setModalOpen(false)} onCreated={handleCreated} />

      {toast && (
        <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />
      )}
    </div>
  )
}
