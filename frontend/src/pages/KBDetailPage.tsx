/**
 * 知识库详情页（左右布局）：桌面 lg+ 左库信息(1/3、可收起) + 右库内文档列表(2/3)；窄屏自动回退为上下堆叠。
 * 游客可进页（全站开放）：详情/文档接口需登录，未登录不发请求、主体区换 GuestLoginCard 引导。
 * 数据来自 GET /api/kb/v1/bases/{id} 与 GET /api/kb/v1/bases/{id}/documents；
 * 非本人库(403)/不存在(404) 由 http 抛出后在页面内提示。
 * 「上传文档」为真实上传：选文件即 POST /api/kb/v1/bases/{id}/documents/upload（multipart），成功后刷新文档列表。
 * 文档行操作：摄取 POST /documents/{id}/ingest（流水线未接时 501，Toast 透出 detail）；删除 DELETE /documents/{id}（乐观移除行）。
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ChangeEvent, ReactNode } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { deleteDocument, getKnowledgeBase, ingestDocument, listDocuments, uploadDocument } from '@/lib/kb'
import type { KbDocument, KnowledgeBase } from '@/lib/kb'
import { getToken } from '@/lib/auth'
import GuestLoginCard from '@/components/auth/GuestLoginCard'
import Toast from '@/components/ui/Toast'

function formatDate(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '—'
  // 列表列用短格式（省 ~50px 宽），完整时间放单元格 title
  return `${d.toLocaleDateString()} ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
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

/** 处理进行中的中间态：此期间禁用摄取/删除，避免并发重处理或边删边写。
 * chunked 故意不在内：那是 chunk→vector 交接后的稳定停点（唤醒可能丢），停在这儿就得让用户能重摄。
 * 后端同一套划分见 document_processor.IN_FLIGHT_STATUSES，改一边必须改另一边。*/
const IN_FLIGHT_STATUSES = new Set(['parsing', 'chunking', 'embedding'])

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
  // 取数全部依赖登录态，进页时快照即可（登录后回跳会重挂载）
  const loggedIn = getToken() !== null

  const [kb, setKb] = useState<KnowledgeBase | null>(null)
  const [docs, setDocs] = useState<KbDocument[]>([])
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [toast, setToast] = useState<{ message: string; tone: 'success' | 'error' } | null>(null)
  const [uploading, setUploading] = useState(false)
  // 每行在途操作（docId → 动作）：只禁用当前按钮，不阻塞其它行
  const [busyMap, setBusyMap] = useState<Record<number, 'ingest' | 'delete' | undefined>>({})
  const fileInputRef = useRef<HTMLInputElement>(null)
  // 左栏（库信息）开关：仅桌面生效（收起时仅 lg+ 隐藏，窄屏恒显，避免移动端无法重开）
  const [infoOpen, setInfoOpen] = useState(true)

  const load = useCallback(async () => {
    if (!loggedIn) {
      // 游客不发请求，避免裸 401 错误条
      setLoading(false)
      return
    }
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
  }, [kbId, loggedIn])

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

  /** 摄取：202 返回文档快照替换对应行；失败（含流水线未接的 501）Toast 透出后端 detail */
  const onIngest = useCallback(async (doc: KbDocument) => {
    setBusyMap((m) => ({ ...m, [doc.id]: 'ingest' }))
    try {
      const updated = await ingestDocument(doc.id)
      setDocs((prev) => prev.map((d) => (d.id === doc.id ? updated : d)))
      setToast({ message: `已提交摄取：${doc.name}`, tone: 'success' })
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '摄取失败', tone: 'error' })
    } finally {
      setBusyMap((m) => ({ ...m, [doc.id]: undefined }))
    }
  }, [])

  /** 删除：二次确认后软删；后端响应后才 commit，重拉会读到旧行，故乐观移除而非 load() */
  const onDelete = useCallback(async (doc: KbDocument) => {
    if (!window.confirm(`确定删除「${doc.name}」？库内切片将一并删除，需重新上传才能恢复`)) return
    setBusyMap((m) => ({ ...m, [doc.id]: 'delete' }))
    try {
      await deleteDocument(doc.id)
      setDocs((prev) => prev.filter((d) => d.id !== doc.id))
      setToast({ message: `已删除：${doc.name}`, tone: 'success' })
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '删除失败', tone: 'error' })
    } finally {
      setBusyMap((m) => ({ ...m, [doc.id]: undefined }))
    }
  }, [])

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

      {!loggedIn ? (
        <GuestLoginCard description="登录后可查看该知识库的详情与文档。若还没有账号，注册即可开始。" />
      ) : loading ? (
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
                className="shrink-0 rounded-lg bg-gray-900 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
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
                {/* border-separate + spacing-0：视觉效果同 collapse，但 cell 级 sticky 在全部浏览器才生效（collapse 下 Safari/旧 Chrome 不支持）；行分隔线因此落在 td 上 */}
                <table className="w-full border-separate border-spacing-0 text-left text-sm">
                  <thead className="bg-gray-50 text-xs uppercase text-gray-500">
                    <tr>
                      <th className="border-b border-gray-200 px-3 py-3 font-medium">名称</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 font-medium md:table-cell">类型</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 font-medium lg:table-cell">大小</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 font-medium lg:table-cell">切片数</th>
                      <th className="border-b border-gray-200 px-3 py-3 font-medium">状态</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 font-medium xl:table-cell">创建时间</th>
                      {/* 操作列吸附右侧：窄屏下表格横向滚动也不遮挡按钮（sticky 需自带背景遮住滑过的列） */}
                      <th className="sticky right-0 z-10 border-b border-gray-200 bg-gray-50 px-3 py-3 font-medium">操作</th>
                    </tr>
                  </thead>
                  <tbody>
                    {docs.map((doc) => (
                      <tr
                        key={doc.id}
                        className="group transition hover:bg-gray-50 [&>td]:border-t [&>td]:border-gray-100"
                      >
                        <td className="max-w-[12rem] truncate px-3 py-3 text-gray-900" title={doc.name}>
                          {doc.name}
                        </td>
                        <td className="hidden px-3 py-3 text-gray-500 md:table-cell">{doc.file_type}</td>
                        <td className="hidden px-3 py-3 text-gray-500 lg:table-cell">{formatBytes(doc.file_size)}</td>
                        <td className="hidden px-3 py-3 text-gray-500 lg:table-cell">{doc.chunk_count}</td>
                        <td className="px-3 py-3">
                          <span
                            className="rounded-full bg-gray-100 px-2 py-0.5 text-xs text-gray-500"
                            title={doc.error_message || undefined}
                          >
                            {doc.status}
                          </span>
                        </td>
                        <td className="hidden whitespace-nowrap px-3 py-3 text-gray-400 xl:table-cell" title={doc.create_time}>
                          {formatDate(doc.create_time)}
                        </td>
                        <td className="sticky right-0 z-10 border-l border-gray-100 bg-white px-3 py-3 group-hover:bg-gray-50">
                          {(() => {
                            const busy = busyMap[doc.id]
                            const inFlight = IN_FLIGHT_STATUSES.has(doc.status)
                            return (
                              <div className="flex items-center gap-2 whitespace-nowrap">
                                <button
                                  type="button"
                                  disabled={busy !== undefined || inFlight}
                                  onClick={() => void onIngest(doc)}
                                  className="rounded-md border border-gray-300 px-2.5 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50"
                                  title={inFlight ? '处理中，暂不可重复摄取' : '解析→切分→嵌入→入库'}
                                >
                                  {busy === 'ingest' ? '提交中…' : '摄取'}
                                </button>
                                <button
                                  type="button"
                                  disabled={busy !== undefined || inFlight}
                                  onClick={() => void onDelete(doc)}
                                  className="rounded-md border border-red-200 px-2.5 py-1 text-xs font-medium text-red-600 transition hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-50"
                                  title={inFlight ? '处理中，暂不可删除' : '删除文档及其切片'}
                                >
                                  {busy === 'delete' ? '删除中…' : '删除'}
                                </button>
                              </div>
                            )
                          })()}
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
