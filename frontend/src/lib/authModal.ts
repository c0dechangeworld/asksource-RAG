/**
 * 全局登录弹窗的开关状态（ChatGPT 式：登录不跳独立页面，而是在当前页上弹层）。
 * 极简外部 store：Set<listener> + useSyncExternalStore 读取，
 * 任何组件（顶栏按钮/页内引导卡/发送拦截）调 openLoginModal() 即可拉起，
 * LoginModal 挂在 AppLayout 上全局渲染。
 */
import { useSyncExternalStore } from 'react'

let open = false
const listeners = new Set<() => void>()

function emit(): void {
  for (const l of listeners) l()
}

export function openLoginModal(): void {
  open = true
  emit()
}

export function closeLoginModal(): void {
  open = false
  emit()
}

function subscribe(cb: () => void): () => void {
  listeners.add(cb)
  return () => {
    listeners.delete(cb)
  }
}

/** 弹窗是否打开（订阅式读取，状态翻转即重渲染） */
export function useLoginModalOpen(): boolean {
  return useSyncExternalStore(subscribe, () => open)
}
