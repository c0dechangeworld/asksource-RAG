/**
 * 共享（可见性）设置弹窗：单选 private/team/public，提交 PATCH /bases/{id} 只携带 visibility。
 * 成功后把后端返回的最新库交给父级（更新列表行 + Toast）；失败就地展示错误。
 * 注意：跨用户可见链路未打通前，team/public 仅落库字段，库对他人尚不可见——文案如实说明。
 */
import { useEffect, useState } from 'react'
import { updateKnowledgeBase, VISIBILITY_LABELS } from '@/lib/kb'
import type { KbVisibility, KnowledgeBase } from '@/lib/kb'

interface Props {
  open: boolean
  /** 目标库；null 时不渲染内容（父级常驻挂载场景兜底） */
  kb: KnowledgeBase | null
  onClose: () => void
  onUpdated: (kb: KnowledgeBase) => void
}

const OPTIONS: { value: KbVisibility; hint: string }[] = [
  { value: 'private', hint: '仅自己可见和可管理（默认）' },
  { value: 'team', hint: '共享给团队成员；跨用户访问开通前，目前仅标记为共享' },
  { value: 'public', hint: '对所有用户可见；跨用户访问开通前，目前仅标记为共享' },
]

export default function KbShareModal({ open, kb, onClose, onUpdated }: Props) {
  const [selected, setSelected] = useState<KbVisibility>('private')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')

  // 每次打开同步为该库当前可见性，并清掉上一轮提交态
  useEffect(() => {
    if (!open || !kb) return
    setSelected(kb.visibility)
    setError('')
    setSubmitting(false)
  }, [open, kb])

  if (!open || !kb) return null

  async function handleSubmit() {
    if (!kb) return
    setError('')
    setSubmitting(true)
    try {
      const updated = await updateKnowledgeBase(kb.id, { visibility: selected })
      onUpdated(updated) // 父级负责关闭弹窗与 Toast
    } catch (err) {
      setError(err instanceof Error ? err.message : '共享设置失败，请重试')
      setSubmitting(false)
    }
  }

  return (
    <div className="fixed inset-0 z-40 flex items-center justify-center p-4">
      {/* 遮罩：点击关闭（提交中禁用） */}
      <div
        className="absolute inset-0 bg-black/40"
        aria-hidden
        onClick={submitting ? undefined : onClose}
      />
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="kb-share-title"
        className="relative w-full max-w-md rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id="kb-share-title" className="break-all text-lg font-semibold text-gray-900">
          共享「{kb.name}」
        </h2>
        <p className="mt-1 text-sm text-gray-500">选择该知识库的可见范围。</p>

        {error && (
          <div
            role="alert"
            className="mt-4 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2 text-sm text-red-600"
          >
            {error}
          </div>
        )}

        <div className="mt-5 space-y-2.5" role="radiogroup" aria-label="可见范围">
          {OPTIONS.map((opt) => (
            <label
              key={opt.value}
              className={`flex cursor-pointer items-start gap-3 rounded-lg border px-3.5 py-3 transition ${
                selected === opt.value
                  ? 'border-indigo-500 bg-indigo-50/60 ring-1 ring-indigo-200'
                  : 'border-gray-200 hover:bg-gray-50'
              }`}
            >
              <input
                type="radio"
                name="kb-visibility"
                value={opt.value}
                checked={selected === opt.value}
                onChange={() => setSelected(opt.value)}
                className="mt-0.5 accent-indigo-600"
              />
              <span>
                <span className="block text-sm font-medium text-gray-900">
                  {VISIBILITY_LABELS[opt.value]}
                </span>
                <span className="mt-0.5 block text-xs text-gray-500">{opt.hint}</span>
              </span>
            </label>
          ))}
        </div>

        <div className="mt-6 flex justify-end gap-3">
          <button
            type="button"
            onClick={onClose}
            disabled={submitting}
            className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-60"
          >
            取消
          </button>
          <button
            type="button"
            onClick={() => void handleSubmit()}
            disabled={submitting || selected === kb.visibility}
            className="rounded-lg bg-indigo-600 px-4 py-2 text-sm font-medium text-white transition hover:bg-indigo-500 active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
          >
            {submitting ? '保存中…' : '保存'}
          </button>
        </div>
      </div>
    </div>
  )
}
