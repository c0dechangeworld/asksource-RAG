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
  // 错误提示居中更醒目；成功提示保持右下角轻量浮出
  const position =
    tone === 'success'
      ? 'right-6 bottom-6'
      : 'left-1/2 top-1/2 max-w-[90vw] -translate-x-1/2 -translate-y-1/2'

  return (
    <div
      role="status"
      aria-live="polite"
      className={`fixed z-50 flex items-center gap-2 rounded-lg border px-4 py-2.5 text-sm shadow-lg ${position} ${box}`}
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
