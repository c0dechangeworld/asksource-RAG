/**
 * 引用来源详情抽屉：点开对话里某个 [n]，读那段被引用的原文。
 *
 * 形态是右侧抽屉而不是居中弹窗：正文可能几百上千字，需要一整列高度来滚动，
 * 而居中弹窗上下都被视口边缘裁掉，读两屏就得翻页。抽屉贴在消息流右侧，
 * 关掉后原来的位置没动过，用户能立刻接着往下读答案。
 *
 * 只渲染传入的那一条 citation：来源之间切换靠 chunk_id 重新取数，父级不必帮我们缓存——
 * 同一个 chunk 反复点开也确实该重新读一次（文档可能已重新处理，正文会变）。
 *
 * 正文走 GET /chunks/{id}，判据与问答检索同口径（公开库连游客都能读），所以这里
 * 不判登录态：取不到就是取不到，后端那句 404 文案（切片已删/库已删/无权访问三种落空同一句）
 * 直接念出来，不在前端猜是哪一种——猜就会把「无权访问」写成「不存在」，反而误导。
 */
import { useEffect, useState } from 'react'
import { getChunkDetail } from '@/lib/kb'
import type { KbChunkDetail } from '@/lib/kb'
import { pageLabel } from '@/lib/chat'
import type { Citation } from '@/lib/chat'

interface Props {
  /** 要看的来源；null = 关闭 */
  citation: Citation | null
  onClose: () => void
}

export default function SourceDrawer({ citation, onClose }: Props) {
  const open = citation !== null
  const [detail, setDetail] = useState<KbChunkDetail | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')

  // Esc 关闭（与既有弹窗一致：这是唯一的显式退出键，光靠点遮罩对手指不友好）
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, onClose])

  // 换一条来源就重新取数。cancelled 收尾：连点 [2]、[3] 时先发的那次可能后到，
  // 不丢掉就会把上一个切片的正文盖在下一个标题下面
  useEffect(() => {
    if (!citation) return
    let cancelled = false
    setDetail(null)
    setError('')
    setLoading(true)
    getChunkDetail(citation.chunk_id)
      .then((d) => {
        if (!cancelled) setDetail(d)
      })
      .catch((err: unknown) => {
        if (!cancelled) setError(err instanceof Error ? err.message : '来源正文读取失败，请重试')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [citation])

  if (!citation) return null

  // 定位信息一律取引用快照（citation），而不是刚取回的 detail：两者本来就同源，
  // 但快照在来源被删后仍读得到，抽屉因此不会退化成一句「加载失败」加一片空白
  const locator = citation.section_path ?? '正文片段'
  const page = pageLabel(citation)

  return (
    <div className="fixed inset-0 z-40">
      {/* 遮罩：点击关闭 */}
      <div className="absolute inset-0 bg-black/40" aria-hidden onClick={onClose} />
      <aside
        role="dialog"
        aria-modal="true"
        aria-labelledby="source-drawer-title"
        className="absolute right-0 top-0 flex h-full w-full max-w-md flex-col bg-white shadow-xl"
      >
        <header className="shrink-0 border-b border-gray-200 px-5 py-4">
          <div className="flex items-start gap-3">
            <span className="shrink-0 text-xs font-medium text-gray-500">[{citation.index}]</span>
            <h2 id="source-drawer-title" className="min-w-0 flex-1 break-all text-sm font-semibold text-gray-900">
              {citation.doc_name}
            </h2>
            <button
              type="button"
              onClick={onClose}
              aria-label="关闭来源详情"
              className="-mr-1 shrink-0 rounded-md px-2 py-0.5 text-lg leading-none text-gray-400 transition hover:bg-gray-100 hover:text-gray-600"
            >
              ×
            </button>
          </div>
          <p className="mt-1.5 pl-7 text-[11px] leading-relaxed text-gray-500">
            <span className="break-all">{locator}</span>
            {page && <span className="ml-1.5 shrink-0 text-gray-400">{page}</span>}
          </p>
        </header>

        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          {loading && <p className="text-sm text-gray-400">正文加载中…</p>}
          {!loading && error && (
            <div className="rounded-lg border border-gray-200 bg-gray-50 px-3.5 py-3 text-sm text-gray-600">
              {error}
              <p className="mt-1 text-[11px] text-gray-400">
                文档若已删除或重新处理，原文就取不到了；答案里的这段引用仍按当时的内容保留。
              </p>
            </div>
          )}
          {!loading && !error && detail && (
            <>
              <p className="whitespace-pre-wrap break-words text-sm leading-relaxed text-gray-800">
                {detail.content}
              </p>
              {/* 脚注只给两个定位用的数：切片序号是它在文档里的位置，与引用编号 [n] 不是一回事，所以不放进标题 */}
              <p className="mt-4 border-t border-gray-100 pt-2 text-[11px] text-gray-400">
                该文档第 {detail.chunk_index + 1} 个片段 · 共 {detail.char_count} 字
              </p>
            </>
          )}
        </div>
      </aside>
    </div>
  )
}
