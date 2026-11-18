/**
 * 认证服务:调用真实后端 auth 服务 /api/auth/v1/*。
 * - 令牌结构与本地存储：@/lib/tokenStore
 * - 通用请求与 401 无感续期：@/lib/http
 * 这里只保留 login/register/logout 业务与"记住我"辅助。
 */
import { createApiClient } from '@/lib/http'
import { loadToken } from '@/lib/tokenStore'
import type { TokenInfo } from '@/lib/tokenStore'
import { clearToken, saveToken } from '@/lib/tokenPersistence'

// TokenInfo 定义在 tokenStore，这里再导出，页面代码无需改动 import 来源
export type { TokenInfo }
/** 读取本地令牌(不存在或结构非法返回 null) */
export const getToken = loadToken
// saveToken / clearToken 已封装“存+排 / 清+停”，直接再导出供页面使用
export { saveToken, clearToken }

interface TokenPair {
  access_token: string
  refresh_token: string
  token_type: string
  expires_in: number
}

interface UserOut {
  id: number
  username: string
  email: string
  /** 超管标识：登录时快照进 TokenInfo，供导航/设置页展示裁剪 */
  is_superuser: boolean
}

// 需要 Bearer 且享受 401 自动续期的端点(如 /me)
const authClient = createApiClient('/api/auth/v1')
// 公共端点(login/register/logout)：登录前无令牌，不应触发自动附带与续期
const publicClient = createApiClient('/api/auth/v1', { skipAuth: true })

const REMEMBER_KEY = 'asksource-remembered-username'

/** 登录:先换令牌对,再拉当前用户信息组装令牌包 */
export async function login(account: string, password: string): Promise<TokenInfo> {
  const pair = await publicClient.request<TokenPair>('/login', {
    method: 'POST',
    body: JSON.stringify({ account, password }),
  })
  // /me 用刚拿到、尚未落库的 access token，显式传入(不依赖存储)
  const me = await authClient.request<UserOut>('/me', {}, pair.access_token)
  return {
    username: me.username,
    accessToken: pair.access_token,
    refreshToken: pair.refresh_token,
    loginAt: new Date().toISOString(),
    expiresAt: Date.now() + pair.expires_in * 1000,
    is_superuser: me.is_superuser,
  }
}

/** 注册:成功后直接带回令牌包,免去二次登录 */
export async function register(input: {
  username: string
  email: string
  password: string
  phone?: string
  nickname?: string
}): Promise<TokenInfo> {
  await publicClient.request<UserOut>('/register', { method: 'POST', body: JSON.stringify(input) })
  return login(input.username, input.password)
}

/** 拉取当前登录用户（实时）：供设置页校准超管可见区块，不依赖登录快照的旧令牌 */
export async function fetchCurrentUser(): Promise<UserOut> {
  return authClient.request<UserOut>('/me')
}

/** 登出:best-effort 吊销服务端刷新令牌,本地令牌无论如何都清掉 */
export async function logout(token: TokenInfo | null): Promise<void> {
  try {
    if (token?.refreshToken) {
      await publicClient.request('/logout', {
        method: 'POST',
        body: JSON.stringify({ refresh_token: token.refreshToken }),
      })
    }
  } catch {
    // 网络或令牌问题不阻塞本地登出
  }
  clearToken()
}

/** "记住我":仅记住用户名(存密码是反模式,切勿模仿) */
export function getRememberedUsername(): string {
  return localStorage.getItem(REMEMBER_KEY) ?? ''
}

export function setRememberedUsername(username: string): void {
  if (username) {
    localStorage.setItem(REMEMBER_KEY, username)
  } else {
    localStorage.removeItem(REMEMBER_KEY)
  }
}
