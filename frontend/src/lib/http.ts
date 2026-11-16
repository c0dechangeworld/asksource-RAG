/**
 * 通用 HTTP 客户端：JSON 进出，统一解析后端(FastAPI)错误响应里的 detail 字段，
 * 并内置 access token 过期时的无感续期。
 *
 * 通过 createApiClient 为每个微服务生成一个绑定各自 baseURL 的实例：
 *   - auth 服务  → createApiClient('/api/auth/v1')
 *   - chunk 服务 → createApiClient('/api/chunk/v1')（未来接入）
 * 开发期这些请求由 Vite 代理按服务前缀(/api/auth、/api/chunk…)转发到对应后端端口。
 */
import { isTokenExpired, loadToken } from '@/lib/tokenStore'
import type { TokenInfo } from '@/lib/tokenStore'
import { clearToken, saveToken } from '@/lib/tokenPersistence'

/** auth 刷新端点(公共端点，续期请求直接走裸 fetch，不经本客户端的 401 拦截，避免递归) */
const AUTH_BASE = '/api/auth/v1'

// 续期彻底失败时广播的事件名（与 App 约定同一字符串）
export const AUTH_EXPIRED_EVENT = 'asksource:auth-expired' // refresh 也失效,无法续期

interface ClientConfig {
  /**
   * 跳过自动附带 Bearer 与 401 续期。
   * 用于 login/register/logout 等"登录前/无令牌"的公共端点。
   */
  skipAuth?: boolean
}

interface RawTokenPair {
  access_token: string
  refresh_token: string
  expires_in: number
}

// ---------- 全局刷新锁 ----------
// 并发请求同时收到 401 时，只允许触发一次 /refresh。
// 因为令牌旋转会立即吊销旧 refresh token，若并发各自拿同一旧 token 刷新会互相打死。
let refreshPromise: Promise<string | null> | null = null

/**
 * 用当前 refresh token 换新的令牌对；成功返回新 access token，失败返回 null。
 * 全局锁：并发调用只会真正发起一次 /refresh。
 * 供请求驱动(401/临期)与计时器驱动(autoRefresh)复用。
 */
export function refreshAccessToken(): Promise<string | null> {
  if (refreshPromise) return refreshPromise

  refreshPromise = (async () => {
    const current = loadToken()
    // 本就无会话(未登录)：静默返回，不算“过期”，不广播事件
    if (!current) return null
    if (!current.refreshToken) {
      failAuth()
      return null
    }
    try {
      const res = await fetch(`${AUTH_BASE}/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: current.refreshToken }),
      })
      if (!res.ok) {
        // refresh 本身失效 → 无法续期，清理本地令牌并通知上层
        failAuth()
        return null
      }
      const pair = (await res.json()) as RawTokenPair
      // 令牌旋转：后端已吊销旧 refresh，必须落库这对新的(access + refresh)
      const next: TokenInfo = {
        ...current,
        accessToken: pair.access_token,
        refreshToken: pair.refresh_token,
        expiresAt: Date.now() + pair.expires_in * 1000,
      }
      // saveToken 内部已同步重排计时器(tokenPersistence)，无需在此手动 scheduleAutoRefresh
      saveToken(next)
      return next.accessToken
    } catch {
      failAuth()
      return null
    }
  })().finally(() => {
    // 释放锁，允许后续新一轮续期
    refreshPromise = null
  })

  return refreshPromise
}

/** 续期彻底失败：清理令牌并广播 auth-expired，由 App 跳转登录 */
function failAuth(): void {
  clearToken()
  window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT))
}

/** 创建一个绑定到指定 baseURL 的 API 客户端 */
export function createApiClient(baseURL: string, config: ClientConfig = {}) {
  /** 发一次请求(仅负责拼 URL / 头，返回原始 Response) */
  async function send(path: string, init: RequestInit, bearer?: string): Promise<Response> {
    // multipart(FormData)：不手设 Content-Type，交给浏览器自动带 boundary；
    // 若强行设成 application/json 反而会让后端 multipart 解析失败。
    const isMultipart = init.body instanceof FormData
    const headers: Record<string, string> = {}
    if (!isMultipart) headers['Content-Type'] = 'application/json'
    if (bearer) headers.Authorization = `Bearer ${bearer}`
    return fetch(`${baseURL}${path}`, { ...init, headers })
  }

  /** 统一解析：非 2xx 时把后端 detail 字段抛成 Error */
  async function parse<T>(res: Response): Promise<T> {
    if (!res.ok) {
      let detail = `请求失败(HTTP ${res.status})`
      try {
        const data = (await res.json()) as { detail?: unknown }
        if (typeof data.detail === 'string') detail = data.detail
      } catch {
        // 响应非 JSON(如网关错误)，保留状态码提示
      }
      throw new Error(detail)
    }
    return (await res.json()) as T
  }

  /**
   * 统一请求入口。
   * @param path 相对 baseURL 的路径，如 '/me'
   * @param init 标准 fetch 配置
   * @param token 显式指定 Bearer(如登录流程里刚拿到、尚未落库的 access token)；传了则不触发自动附带与续期
   */
  async function request<T>(path: string, init: RequestInit = {}, token?: string): Promise<T> {
    // 公共端点或显式传令牌：直发，不参与鉴权自动附带/续期
    if (config.skipAuth || token !== undefined) {
      return parse<T>(await send(path, init, token))
    }

    // 自动附带当前 access token；若已临期则先主动续期一次
    let bearer = loadToken()?.accessToken
    if (bearer && isTokenExpired()) {
      bearer = (await refreshAccessToken()) ?? bearer
    }

    let res = await send(path, init, bearer)

    // 兜底：服务端判 401(如刚过期边界/时钟漂移)，续期后重试一次
    if (res.status === 401) {
      const refreshed = await refreshAccessToken()
      if (refreshed) res = await send(path, init, refreshed)
    }

    return parse<T>(res)
  }

  return { request }
}
