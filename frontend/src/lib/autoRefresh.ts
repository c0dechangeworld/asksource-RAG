/**
 * access token 到期自动续期调度器（计时器驱动）。
 *
 * 与 http.ts 的请求驱动续期(临期/401 触发)共享同一把刷新锁，互补而不冲突：
 *   - 这里负责"用户即便不发请求，令牌临期也会自己转"
 *   - 请求驱动负责"发请求时若已过期则透明续期"
 * 两条路径都经 refreshAccessToken()，旋转与并发由锁统一保证。
 *
 * 重排：tokenPersistence.saveToken 内封装了“落库即重排”，因此任何续期成功路径（都会走到 saveToken）
 * 都会自动将计时器对齐到新的 expiresAt；本文件内无需再显式重排。auth-expired 由 http.ts 广播，App 监听后跳转登录。
 */
import { loadToken } from '@/lib/tokenStore'
import { refreshAccessToken } from '@/lib/http'

/** 到期前多久触发续期 */
const MARGIN_MS = 60_000
/** 最小延迟：已过期时也不要密集循环，至少隔 5s 再试 */
const MIN_DELAY_MS = 5_000

let timer: ReturnType<typeof setTimeout> | undefined

/** 依据当前令牌的 expiresAt 安排(重新安排)一次到期续期 */
export function scheduleAutoRefresh(): void {
  if (typeof window === 'undefined') return
  clearTimeout(timer)

  const token = loadToken()
  if (!token) return // 未登录：不排程

  const delay = Math.max(token.expiresAt - Date.now() - MARGIN_MS, MIN_DELAY_MS)
  timer = setTimeout(async () => {
    const access = await refreshAccessToken()
    if (!access) {
      // 失败：refresh 也失效，http 已清理令牌并广播 auth-expired(由 App 跳登录)，停排
      // (成功时 tokenPersistence.saveToken 内部已重排计时器，无需在此重复)
      stopAutoRefresh()
    }
  }, delay)
}

/** 取消自动续期(登出/令牌清除时调用) */
export function stopAutoRefresh(): void {
  clearTimeout(timer)
  timer = undefined
}
