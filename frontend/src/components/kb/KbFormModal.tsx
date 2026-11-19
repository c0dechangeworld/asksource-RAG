/**
 * 新建知识库弹窗表单。仅负责采集 name/description 并提交创建；
 * 成功后把结果交给父级（关弹窗 + 刷新列表 + Toast），失败则就地展示错误（如 409 同名）。
 * 模型与维度不在此选择——建库时后端固化当时选用的嵌入端点（建库后不可变），
 * 未登记/未选用端点时创建会 400，detail 就地展示并引导去设置页配置。
 */
import { useEffect, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { createKnowledgeBase } from '@/lib/kb'
import type { KnowledgeBase } from '@/lib/kb'

interface Props {
  open: boolean
  onClose: () => void
  onCreated: (kb: KnowledgeBase) => void
}

const NAME_MAX = 128
const DESC_MAX = 512

export default function KbFormModal({ open, onClose, onCreated }: Props) {
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const nameRef = useRef<HTMLInputElement>(null)

  // 每次打开重置字段并聚焦首个输入
  useEffect(() => {
    if (!open) return
    setName('')
    setDescription('')
    setError('')
    setSubmitting(false)
    const t = setTimeout(() => nameRef.current?.focus(), 0)
    return () => clearTimeout(t)
  }, [open])

  // Esc 关闭（提交中不响应，避免半途丢请求）
  useEffect(() => {
    if (!open) return
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape' && !submitting) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [open, submitting, onClose])

  if (!open) return null

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    setError('')
    const trimmed = name.trim()
    if (!trimmed) {
      setError('请输入知识库名称')
      return
    }
    if (trimmed.length > NAME_MAX) {
      setError(`名称不能超过 ${NAME_MAX} 个字符`)
      return
    }
    setSubmitting(true)
    try {
      const kb = await createKnowledgeBase({ name: trimmed, description: description.trim() || null })
      onCreated(kb) // 交由父级关闭弹窗；本组件随 open=false 卸载
    } catch (err) {
      setError(err instanceof Error ? err.message : '创建失败，请重试')
      setSubmitting(false)
    }
  }

  const inputCls =
    'w-full rounded-lg border border-gray-300 bg-white px-3.5 py-2.5 text-sm text-gray-900 placeholder:text-gray-400 focus:border-gray-400 focus:ring-2 focus:ring-gray-100 focus:outline-none'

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
        aria-labelledby="kb-modal-title"
        className="relative w-full max-w-md rounded-xl bg-white p-6 shadow-xl"
      >
        <h2 id="kb-modal-title" className="text-lg font-semibold text-gray-900">
          新建知识库
        </h2>
        <p className="mt-1 text-sm text-gray-500">创建后名称与描述可随时修改。</p>

        {error && (
          <div
            role="alert"
            className="mt-4 rounded-lg border border-red-200 bg-red-50 px-3.5 py-2 text-sm text-red-600"
          >
            {error}
          </div>
        )}

        <form onSubmit={handleSubmit} className="mt-5 space-y-5" noValidate>
          <div>
            <label htmlFor="kb-name" className="mb-1.5 block text-sm font-medium text-gray-700">
              名称 <span className="text-red-500">*</span>
            </label>
            <input
              id="kb-name"
              ref={nameRef}
              type="text"
              maxLength={NAME_MAX}
              value={name}
              onChange={(e) => setName(e.target.value)}
              placeholder="如：产品手册"
              className={inputCls}
            />
            <div className="mt-1 text-right text-xs text-gray-400">
              {name.trim().length}/{NAME_MAX}
            </div>
          </div>

          <div>
            <label htmlFor="kb-desc" className="mb-1.5 block text-sm font-medium text-gray-700">
              描述
            </label>
            <textarea
              id="kb-desc"
              rows={3}
              maxLength={DESC_MAX}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
              placeholder="选填，简单说明这个知识库的用途"
              className={`${inputCls} resize-none`}
            />
            <div className="mt-1 text-right text-xs text-gray-400">
              {description.length}/{DESC_MAX}
            </div>
          </div>

          <div className="flex justify-end gap-3 pt-1">
            <button
              type="button"
              onClick={onClose}
              disabled={submitting}
              className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50 disabled:cursor-not-allowed disabled:opacity-60"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={submitting}
              className="rounded-lg bg-gray-900 px-4 py-2 text-sm font-medium text-white transition hover:bg-black active:scale-[.99] disabled:cursor-not-allowed disabled:opacity-60"
            >
              {submitting ? '创建中…' : '创建'}
            </button>
          </div>
        </form>
      </div>
    </div>
  )
}
