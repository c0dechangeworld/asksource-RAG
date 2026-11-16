/**
 * 知识库详情页（左右布局）：桌面 lg+ 左库信息(1/3、可收起) + 右库内文档列表(2/3)；窄屏自动回退为上下堆叠。
 * 数据来自 GET /api/kb/v1/bases/{id} 与 GET /api/kb/v1/bases/{id}/documents；
 * 非本人库(403)/不存在(404) 由 http 抛出后在页面内提示。
 * 「上传文档」为真实上传：选文件即 POST /api/kb/v1/bases/{id}/documents/upload（multipart），成功后刷新文档列表。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ChangeEvent, ReactNode } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { getKnowledgeBase, listDocuments, uploadDocument } from '@/lib/kb'
import type { KbDocument, KnowledgeBase } from '@/lib/kb'
import Toast from '@/components/ui/Toast'

function formatDate(iso: string): string {
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString()
}

/** 字节数转可读大小：B / KB / MB / GB，保留一位小数 */
function formatBytes(n: number): string {
  if (!Number.isFinite(n) || n < 0) return '—'
  const units = ['B', 'KB', 'MB', 'GB']
  let val = n
  let i = 0
  while (val >= 1024 && i < units.length - 1) {
    val /= 1024
    i++
  }
  return `${i === 0 ? val : val.toFixed(1)} ${units[i]}`
}

/** 元信息行：左标签右值，值缺省显示占位破折号 */
function Field({ label, children }: { label: string; children?: ReactNode }) {
  return (
    <div className="flex flex-col gap-1 border-b border-gray-100 py-3 sm:flex-row sm:items-center sm:justify-between">
      <dt className="text-sm text-gray-500">{label}</dt>
      <dd className="text-sm text-gray-900 sm:text-right">{children ?? '—'}</dd>
    </div>
  )
}

export default function KBDetailPage() {
  const { id } = useParams<{ id: string }>()
  const navigate = useNavigate()
  const kbId = Number(id)

  const [kb, setKb] = useState<KnowledgeBase | null>(null)
  const [docs, setDocs] = useState<KbDocument[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [toast, setToast] = useState<{ message: string; tone: 'success' | 'error' } | null>(null)
  const [uploading, setUploading] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)
  // 左栏（库信息）开关：仅桌面生效（收起时仅 lg+ 隐藏，窄屏恒显，避免移动端无法重开）
  const [infoOpen, setInfoOpen] = useState(true)

  const load = useCallback(async () => {
    if (!Number.isInteger(kbId) || kbId <= 0) {
      setError('知识库 ID 无效')
      setLoading(false)
      return
    }
    setLoading(true)
    setError('')
    try {
      const [info, list] = await Promise.all([getKnowledgeBase(kbId), listDocuments(kbId)])
      setKb(info)
      setDocs(list)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载知识库详情失败')
    } finally {
      setLoading(false)
    }
  }, [kbId])

  useEffect(() => {
    void load()
  }, [load])

  /** 选定文件即上传：成功后用返回的 doc 乐观前置到列表；失败以 Toast 呈现后端 detail */
  const onFileChosen = useCallback(
    async (e: ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0]
      e.target.value = '' // 允许连续选同一文件仍触发 change
      if (!file) return
      setUploading(true)
      try {
        const doc = await uploadDocument(kbId, file)
        // 用后端返回的 doc 直接前置（与 KBPage 创建同法）：
        // get_db 在响应发出后才 commit，紧随其后的 GET 会读不到新行，故不靠重拉。
        // 后端列表按 create_time 倒序，新文档置首与重拉结果一致。
        setDocs((prev) => [doc, ...prev])
        setToast({ message: `已上传：${doc.name}`, tone: 'success' })
      } catch (err) {
        setToast({ message: err instanceof Error ? err.message : '上传失败', tone: 'error' })
      } finally {
        setUploading(false)
      }
    },
    [kbId],
  )

  return (
    <div className="mx-auto w-full max-w-6xl p-6">
      {/* 返回 + 库信息面板开关（开关仅桌面显示；窄屏恒为上下堆叠） */}
      <div className="mb-4 flex items-center justify-between gap-3">
        <button
          type="button"
          onClick={() => navigate('/kb')}
          className="inline-flex items-center gap-1 text-sm text-gray-500 transition hover:text-gray-800"
        >
          ← 返回知识库列表
        </button>
        <button
          type="button"
          onClick={() => setInfoOpen((v) => !v)}
          className="hidden shrink-0 items-center gap-1 rounded-lg border border-gray-200 bg-white px-3 py-1.5 text-sm text-gray-600 transition hover:bg-gray-50 lg:inline-flex"
        >
          {infoOpen ? '收起库信息' : '展开库信息'}
        </button>
      </div>

      {loading ? (
        <p className="py-16 text-center text-sm text-gray-400">加载中…</p>
      ) : error ? (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-600">
          {error}
          <button
            type="button"
            onClick={() => void load()}
            className="ml-3 font-medium text-red-700 underline underline-offset-2"
          >
            重试
          </button>
        </div>
      ) : kb ? (
        <div className="flex flex-col gap-6 lg:flex-row lg:items-start">
          {/* 左：库元信息（桌面 lg+ 占 1/3、可收起；收起时仅 lg+ 隐藏，窄屏仍显示于上方） */}
          <div
            className={`rounded-xl border border-gray-200 bg-white p-6 shadow-sm ${
              infoOpen ? 'lg:w-1/3 lg:shrink-0' : 'lg:hidden'
            }`}
          >
            <div className="flex items-start justify-between gap-3">
              <h1 className="break-all text-xl font-semibold text-gray-900">{kb.name}</h1>
              <span className="shrink-0 rounded-full bg-gray-100 px-2.5 py-1 text-xs text-gray-500">
                {kb.status}
              </span>
            </div>
            <p className="mt-2 whitespace-pre-wrap text-sm text-gray-600">
              {kb.description || '暂无描述'}
            </p>

            <dl className="mt-6">
              <Field label="可见性">{kb.visibility}</Field>
              <Field label="Embedding 模型">{kb.embedding_model}</Field>
              <Field label="向量维度">{kb.embedding_dim}</Field>
              <Field label="创建时间">{formatDate(kb.create_time)}</Field>
              <Field label="更新时间">{formatDate(kb.update_time)}</Field>
            </dl>
          </div>

          {/* 右：库内文档列表（只读；lg+ 占 flex-1，左栏收起时自动占满） */}
          <div className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm lg:flex-1">
            <div className="flex items-center justify-between gap-3">
              <h2 className="text-base font-semibold text-gray-900">库内文档</h2>
              {/* 上传文档：触发隐藏 input；上传中禁用并改文案。accept 仅为选择器友好提示，以后端白名单为准 */}
              <button
                type="button"
                disabled={uploading}
                onClick={() => fileInputRef.current?.click()}
                className="shrink-0 rounded-lg bg-indigo-600 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-indigo-500 active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
              >
                {uploading ? '上传中…' : '+ 上传文档'}
              </button>
              <input
                ref={fileInputRef}
                type="file"
                className="hidden"
                accept=".pdf,.doc,.docx,.ppt,.pptx,.xls,.xlsx,.csv,.tsv,.txt,.md,.html,.htm,.json"
                onChange={(e) => void onFileChosen(e)}
              />
            </div>

            {docs.length === 0 ? (
              <div className="mt-4 flex flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-gray-300 bg-gray-50 py-14 text-center">
                <p className="text-sm text-gray-500">该知识库还没有文档</p>
              </div>
            ) : (
              <div className="mt-4 overflow-x-auto rounded-lg border border-gray-200">
                <table className="w-full text-left text-sm">
                  <thead className="border-b border-gray-200 bg-gray-50 text-xs uppercase text-gray-500">
                    <tr>
                      <th className="px-4 py-3 font-medium">名称</th>
                      <th className="px-4 py-3 font-medium">类型</th>
                      <th className="px-4 py-3 font-medium">大小</th>
                      <th className="px-4 py-3 font-medium">切片数</th>
                      <th className="px-4 py-3 font-medium">状态</th>
                      <th className="px-4 py-3 font-medium">创建时间</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-100">
                    {docs.map((doc) => (
                      <tr key={doc.id} className="transition hover:bg-gray-50">
                        <td className="max-w-[16rem] truncate px-4 py-3 text-gray-900" title={doc.name}>
                          {doc.name}
                        </td>
                        <td className="px-4 py-3 text-gray-500">{doc.file_type}</td>
                        <td className="px-4 py-3 text-gray-500">{formatBytes(doc.file_size)}</td>
                        <td className="px-4 py-3 text-gray-500">{doc.chunk_count}</td>
                        <td className="px-4 py-3">
                          <span
                            className="rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-500"
                            title={doc.error_message || undefined}
                          >
                            {doc.status}
                          </span>
                        </td>
                        <td className="whitespace-nowrap px-4 py-3 text-gray-400" title={doc.create_time}>
                          {formatDate(doc.create_time)}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
          </div>
        </div>
      ) : null}

      {toast && (
        <Toast
          message={toast.message}
          tone={toast.tone}
          duration={toast.tone === 'error' ? 3000 : undefined}
          onDismiss={() => setToast(null)}
        />
      )}
    </div>
  )
}
