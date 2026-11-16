/**
 * 轻量全局提示条：右下角浮出，到点自动消失，也可手动关闭。
 * 无第三方依赖，纯展示 + 自带计时；由调用方控制是否渲染。
 */
import { useEffect } from 'react'

export type ToastTone = 'success' | 'error'

interface Props {
  message: string
  tone?: ToastTone
  onDismiss: () => void
  /** 自动消失毫秒数 */
  duration?: number
}

export default function Toast({ message, tone = 'success', onDismiss, duration = 3200 }: Props) {
  useEffect(() => {
    const timer = setTimeout(onDismiss, duration)
    return () => clearTimeout(timer)
  }, [duration, onDismiss])

  const box =
    tone === 'success'
      ? 'border-emerald-200 bg-emerald-50 text-emerald-700'
      : 'border-red-200 bg-red-50 text-red-700'
  const dot = tone === 'success' ? 'bg-emerald-500' : 'bg-red-500'

  return (
    <div
      role="status"
      aria-live="polite"
      className={`fixed right-6 bottom-6 z-50 flex items-center gap-2 rounded-lg border px-4 py-2.5 text-sm shadow-lg ${box}`}
    >
      <span className={`h-2 w-2 rounded-full ${dot}`} />
      {message}
      <button
        type="button"
        onClick={onDismiss}
        aria-label="关闭提示"
        className="ml-1 text-gray-400 transition hover:text-gray-600"
      >
        ✕
      </button>
    </div>
  )
}
