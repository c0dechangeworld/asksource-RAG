/**
 * 令牌持久化 + 自动续期计时器同步的一体化封装。
 *
 * 不变式：
 *   - saveToken 之后一定重排计时器（过期时刻刚变化，必须让 delay 对齐新的 expiresAt）
 *   - clearToken 之后一定停摆计时器（否则会出现"已登出但计时器仍在触发"的空转）
 *
 * 之所以单独成层，是为了让 http.ts（refreshAccessToken 内部）与 auth.ts（login 落库）
 * 共享同一份"存 + 排 / 清 + 停"的复合动作，避免调用者各自遗漏排程。
 *
 * 循环依赖处理：autoRefresh 静态 import http，若本层再静态 import autoRefresh，
 * http → tokenPersistence → autoRefresh → http 会成静态环。因此对 autoRefresh 采用
 * 动态 import，把解析推迟到运行时；排程/停摆是副作用，失败不能撤销已成功的落库，
 * 因此 fire-and-forget + 独立 catch。
 */
import { clearToken as storeClearToken, saveToken as storeSaveToken } from '@/lib/tokenStore'
import type { TokenInfo } from '@/lib/tokenStore'

export type { TokenInfo }

/** 落库并同步重排到期自动续期 */
export function saveToken(token: TokenInfo): void {
  storeSaveToken(token)
  void import('@/lib/autoRefresh')
    .then(({ scheduleAutoRefresh }) => scheduleAutoRefresh())
    .catch(() => {
      // 排程失败：计时器仍会基于旧 expiresAt 触发，请求驱动的 401 兜底能自救
    })
}

/** 清理本地令牌并同步取消自动续期 */
export function clearToken(): void {
  storeClearToken()
  void import('@/lib/autoRefresh')
    .then(({ stopAutoRefresh }) => stopAutoRefresh())
    .catch(() => {
      // 停摆失败无副作用风险：token 已清，refreshAccessToken 遇空会话会静默返回
    })
}
