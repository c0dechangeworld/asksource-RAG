/**
 * 知识库详情页（左右布局）：桌面 lg+ 左库信息(1/3、可收起) + 右库内文档列表(2/3)；窄屏自动回退为上下堆叠。
 * 游客可进页（全站开放）：详情/文档接口需登录，未登录不发请求、主体区换 GuestLoginCard 引导。
 * 数据来自 GET /api/kb/v1/bases/{id} 与 GET /api/kb/v1/bases/{id}/documents；
 * 非本人库(403)/不存在(404) 由 http 抛出后在页面内提示。
 * 「上传文档」为真实上传：选文件即 POST /api/kb/v1/bases/{id}/documents/upload（multipart），成功后刷新文档列表。
 * 文档行操作：摄取 POST /documents/{id}/ingest（流水线未接时 501，Toast 透出 detail）；删除 DELETE /documents/{id}（乐观移除行）。
 * 状态列是四段流水线微进度条（解析→切分→向量化→就绪，见 PipelineStatus）；
 * 文档列表分页（每页 DOC_PAGE_SIZE 篇，按创建时间倒序），表格下方上一页/下一页；
 * 存在在途文档时每 5s 静默重拉当前页，让进度自己会动，全部落定即停。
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

/** 在途时轮询列表的间隔：摄取单阶段秒级到分钟级，5s 足够跟上又不敲后端 */
const DOCS_POLL_MS = 5000

/** 文档列表每页条数（与后端 page_size 上限 100 内的常规档位） */
const DOC_PAGE_SIZE = 10

/** 流水线四段名（与后端状态机 pending→parsing→chunking→(chunked)→embedding→ready 对齐） */
const PIPELINE_STEPS = ['解析', '切分', '向量化', '就绪'] as const

/** 后端 failed_step → 段下标：三段失败分别落在前三块上（「就绪」不是作业段，不会出现在这里） */
const FAILED_STEP_INDEX: Record<string, number> = { parsing: 0, chunking: 1, embedding: 2 }

type StepState = 'done' | 'active' | 'todo' | 'fail'

/** 失败落在第 index 段：之前的段已完成（成果已落库），之后的段还没开始 */
function stepsUntilFail(index: number): StepState[] {
  const steps: StepState[] = ['todo', 'todo', 'todo', 'todo']
  for (let i = 0; i < index; i += 1) steps[i] = 'done'
  steps[index] = 'fail'
  return steps
}

/** 单条文档的流水线视图：状态 → 每段颜色 + 行首标签 + title 说明 */
interface PipelineView {
  steps: StepState[]
  label: string
  labelClass: string
  detail: string
}

function pipelineView(doc: KbDocument): PipelineView {
  const allTodo: StepState[] = ['todo', 'todo', 'todo', 'todo']
  switch (doc.status) {
    case 'parsing':
      return { steps: ['active', ...allTodo.slice(1)], label: '解析中', labelClass: 'text-gray-600', detail: '正在解析文档内容' }
    case 'chunking':
      return { steps: ['done', 'active', 'todo', 'todo'], label: '切分中', labelClass: 'text-gray-600', detail: '解析完成，正在切分落行' }
    case 'embedding':
      return { steps: ['done', 'done', 'active', 'todo'], label: '向量化中', labelClass: 'text-gray-600', detail: '切片已落库，正在嵌入并写入向量库' }
    case 'chunked':
      // 稳定停点：不是“处理中”，刻意不亮第 4 段——引导重摄补向量而非干等
      return {
        steps: ['done', 'done', 'active', 'todo'],
        label: '待补向量',
        labelClass: 'text-gray-800 font-medium',
        detail: '切片已落库，向量化尚未启动（唤醒可能丢失）。直接点「摄取」即可只补向量，指纹一致不会重新解析切分',
      }
    case 'ready':
      return { steps: ['done', 'done', 'done', 'done'], label: '已入库', labelClass: 'text-emerald-700 font-medium', detail: '全部完成，切片已写入向量库' }
    case 'failed': {
      // 阶段以服务端当场记下的 failed_step 为准（哪个红块、哪一步失败都直接对得上）；
      // 只有旧行（failed_step 为 NULL）才退回 chunk_count 的保守推断：>0 说明解析+切分已过行
      const at = doc.failed_step ? FAILED_STEP_INDEX[doc.failed_step] : undefined
      const stepName = at === undefined ? null : PIPELINE_STEPS[at]
      const steps: StepState[] =
        at !== undefined
          ? stepsUntilFail(at)
          : doc.chunk_count > 0
            ? ['done', 'done', 'fail', 'todo']
            : ['fail', 'todo', 'todo', 'todo']
      const where = stepName ? `失败环节：${stepName}。` : '处理失败。'
      return {
        steps,
        label: stepName ? `${stepName}失败` : '失败',
        labelClass: 'text-red-600',
        detail: doc.error_message ? `${where}失败原因：${doc.error_message}` : `${where}可重新提交摄取`,
      }
    }
    default: // pending 及未知状态：整条灰，等待启动
      return { steps: allTodo, label: '等待摄取', labelClass: 'text-gray-500', detail: '已上传登记，尚未开始处理' }
  }
}

/** 状态列：四段微进度条 + 中文标签——完成一段绿一段，在途段灰脉冲，未到段浅灰，失败段红 */
function PipelineStatus({ doc }: { doc: KbDocument }) {
  const view = pipelineView(doc)
  const stepClass: Record<StepState, string> = {
    done: 'bg-emerald-500',
    active: 'bg-gray-400 animate-pulse',
    todo: 'bg-gray-200',
    fail: 'bg-red-500',
  }
  return (
    <div className="mx-auto w-28" title={view.detail}>
      <div className="flex items-center gap-1" role="img" aria-label={`${PIPELINE_STEPS.join('/')}：${view.label}`}>
        {view.steps.map((s, i) => (
          <span key={PIPELINE_STEPS[i]} className={`h-1 flex-1 rounded-full transition-colors ${stepClass[s]}`} />
        ))}
      </div>
      <span className={`mt-1.5 block text-center text-xs ${view.labelClass}`}>{view.label}</span>
    </div>
  )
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
  // 取数全部依赖登录态，进页时快照即可（登录后回跳会重挂载）
  const loggedIn = getToken() !== null

  const [kb, setKb] = useState<KnowledgeBase | null>(null)
  const [docs, setDocs] = useState<KbDocument[]>([])
  // 分页：page 为当前页码，total 为库内总数（后端分页信封带回）
  const [page, setPage] = useState(1)
  const [total, setTotal] = useState(0)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [toast, setToast] = useState<{ message: string; tone: 'success' | 'error' } | null>(null)
  const [uploading, setUploading] = useState(false)
  // 仅重拉文档列表的在途标记（不碰库信息，也无需整页刷新）
  const [refreshing, setRefreshing] = useState(false)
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
      const [info, res] = await Promise.all([getKnowledgeBase(kbId), listDocuments(kbId, 1, DOC_PAGE_SIZE)])
      setKb(info)
      setDocs(res.items)
      setTotal(res.total)
      setPage(1)
    } catch (err) {
      setError(err instanceof Error ? err.message : '加载知识库详情失败')
    } finally {
      setLoading(false)
    }
  }, [kbId, loggedIn])

  useEffect(() => {
    void load()
  }, [load])

  // 在途静默轮询：有文档卡在 parsing/chunking/embedding 时定期重拉列表，
  // 进度条才会真的动；全部落定（含 pending/chunked 这类不自走的停点）即停。
  // 失败吞掉等下一轮（网络抖动不该弹 toast 打扰），卸载即停。
  const hasInFlight = docs.some((d) => IN_FLIGHT_STATUSES.has(d.status))
  useEffect(() => {
    if (!loggedIn || !hasInFlight) return
    const timer = setInterval(() => {
      listDocuments(kbId, page, DOC_PAGE_SIZE)
        .then((res) => {
          setDocs(res.items)
          setTotal(res.total)
        })
        .catch(() => undefined)
    }, DOCS_POLL_MS)
    return () => clearInterval(timer)
  }, [kbId, loggedIn, hasInFlight, page])

  /** 拉指定页（翻页/刷新共用）：只动文档区，库信息与整页 loading 不碰 */
  const fetchPage = useCallback(async (p: number) => {
    if (!Number.isInteger(kbId) || kbId <= 0) return
    setRefreshing(true)
    try {
      const res = await listDocuments(kbId, p, DOC_PAGE_SIZE)
      setDocs(res.items)
      setTotal(res.total)
      setPage(p)
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '加载文档列表失败', tone: 'error' })
    } finally {
      setRefreshing(false)
    }
  }, [kbId])

  /** 选定文件即上传：成功后用返回的 doc 乐观前置到列表；失败以 Toast 呈现后端 detail */
  const onFileChosen = useCallback(
    async (e: ChangeEvent<HTMLInputElement>) => {
      const file = e.target.files?.[0]
      e.target.value = '' // 允许连续选同一文件仍触发 change
      if (!file) return
      setUploading(true)
      try {
        const doc = await uploadDocument(kbId, file)
        // 列表按创建时间倒序：停在第 1 页时乐观前置（get_db 在响应发出后才 commit，
        // 紧随重拉读不到新行）；停在其它页则跳回第 1 页重拉——新文档必属第 1 页，
        // 当页窗口数据无法本地拼出带新行的首页
        if (page === 1) {
          setDocs((prev) => [doc, ...prev])
          setTotal((t) => t + 1)
        } else {
          void fetchPage(1)
        }
        setToast({ message: `已上传：${doc.name}`, tone: 'success' })
      } catch (err) {
        setToast({ message: err instanceof Error ? err.message : '上传失败', tone: 'error' })
      } finally {
        setUploading(false)
      }
    },
    [kbId, page, fetchPage],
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
      setTotal((t) => Math.max(0, t - 1))
      setToast({ message: `已删除：${doc.name}`, tone: 'success' })
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '删除失败', tone: 'error' })
    } finally {
      setBusyMap((m) => ({ ...m, [doc.id]: undefined }))
    }
  }, [])

  const totalPages = Math.max(1, Math.ceil(total / DOC_PAGE_SIZE))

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
              {/* 模型名选填：建库时选用端点未登记模型则显占位符 */}
              <Field label="Embedding 模型">{kb.embedding_model || '—'}</Field>
              <Field label="向量维度">{kb.embedding_dim}</Field>
              <Field label="创建时间">{formatDate(kb.create_time)}</Field>
              <Field label="更新时间">{formatDate(kb.update_time)}</Field>
            </dl>
          </div>

          {/* 右：库内文档列表（只读；lg+ 占 flex-1，左栏收起时自动占满） */}
          <div className="rounded-xl border border-gray-200 bg-white p-6 shadow-sm lg:flex-1">
            <div className="flex items-center justify-between gap-3">
              <h2 className="text-base font-semibold text-gray-900">库内文档</h2>
              <div className="flex shrink-0 items-center gap-2">
                {/* 刷新：仅重拉文档列表，转圈反馈；禁用防连点重入 */}
                <button
                  type="button"
                  disabled={refreshing}
                  onClick={() => void fetchPage(page)}
                  title="刷新文档列表"
                  aria-label="刷新文档列表"
                  className="grid h-8 w-8 place-items-center rounded-lg border border-gray-300 bg-white text-gray-600 transition hover:bg-gray-50 hover:text-gray-900 disabled:cursor-not-allowed disabled:opacity-60"
                >
                  <svg
                    width={15}
                    height={15}
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth={2}
                    strokeLinecap="round"
                    strokeLinejoin="round"
                    className={refreshing ? 'animate-spin' : ''}
                  >
                    <path d="M21 12a9 9 0 1 1-2.64-6.36" />
                    <polyline points="21 3 21 9 15 9" />
                  </svg>
                </button>
                {/* 上传文档：触发隐藏 input；上传中禁用并改文案。accept 仅为选择器友好提示，以后端白名单为准 */}
                <button
                  type="button"
                  disabled={uploading}
                  onClick={() => fileInputRef.current?.click()}
                  className="rounded-lg bg-gray-900 px-3 py-1.5 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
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
                    {/* 表头统一居中；内容单元格仍按语义对齐（文本左、数值右） */}
                    <tr>
                      <th className="border-b border-gray-200 px-3 py-3 text-center font-medium">名称</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 text-center font-medium md:table-cell">类型</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 text-center font-medium lg:table-cell">大小</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 text-center font-medium lg:table-cell">切片数</th>
                      <th className="border-b border-gray-200 px-3 py-3 text-center font-medium">状态</th>
                      <th className="hidden border-b border-gray-200 px-3 py-3 text-center font-medium xl:table-cell">创建时间</th>
                      {/* 操作列吸附右侧：窄屏下表格横向滚动也不遮挡按钮（sticky 需自带背景遮住滑过的列） */}
                      <th className="sticky right-0 z-10 border-b border-gray-200 bg-gray-50 px-3 py-3 text-center font-medium">操作</th>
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
                        <td className="hidden px-3 py-3 text-right text-gray-500 tabular-nums lg:table-cell">{formatBytes(doc.file_size)}</td>
                        <td className="hidden px-3 py-3 text-right text-gray-500 tabular-nums lg:table-cell">{doc.chunk_count}</td>
                        <td className="px-3 py-3">
                          <PipelineStatus doc={doc} />
                        </td>
                        <td className="hidden whitespace-nowrap px-3 py-3 text-right text-gray-400 tabular-nums xl:table-cell" title={doc.create_time}>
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

            {/* 分页条：总数超过一页才显示；翻页与刷新共用 refreshing 在途标记 */}
            {total > DOC_PAGE_SIZE && (
              <div className="mt-3 flex items-center justify-between text-sm text-gray-500">
                <span>
                  共 {total} 篇 · 每页 {DOC_PAGE_SIZE} 篇
                </span>
                <div className="flex items-center gap-2">
                  <button
                    type="button"
                    disabled={page <= 1 || refreshing}
                    onClick={() => void fetchPage(page - 1)}
                    className="rounded-lg border border-gray-300 bg-white px-3 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    上一页
                  </button>
                  <span className="text-xs tabular-nums">
                    {page} / {totalPages}
                  </span>
                  <button
                    type="button"
                    disabled={page >= totalPages || refreshing}
                    onClick={() => void fetchPage(page + 1)}
                    className="rounded-lg border border-gray-300 bg-white px-3 py-1 text-xs font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-50"
                  >
                    下一页
                  </button>
                </div>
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
