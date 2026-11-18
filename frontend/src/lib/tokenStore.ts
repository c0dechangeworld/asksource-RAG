/**
 * 令牌本地存储层：TokenInfo 结构定义 + localStorage 读写 + 过期判定。
 * 不依赖 http.ts，供 http.ts(自动附带/续期) 与 auth.ts(业务) 共同引用，避免循环依赖。
 */

export interface TokenInfo {
  username: string
  /** access token(JWT,短期有效) */
  accessToken: string
  /** refresh token,用于无感续期 */
  refreshToken: string
  /** 本次登录时刻(ISO 字符串),仅用于展示 */
  loginAt: string
  /** access token 过期时刻(ms epoch),用于临期主动续期 */
  expiresAt: number
  /** 是否超级管理员(登录时从 /me 快照落库)：仅用于前端展示裁剪(导航/设置页区块)，
   *  真正的门禁在后端接口；撤权/升权在下次登录生效 */
  is_superuser?: boolean
}

const TOKEN_KEY = 'asksource-auth-token'
/** 过期判定提前余量:距到期不足 30s 即视为需续期,避免卡在临界发送出去 */
const EXPIRY_MARGIN_MS = 30_000

export function saveToken(token: TokenInfo): void {
  localStorage.setItem(TOKEN_KEY, JSON.stringify(token))
}

export function loadToken(): TokenInfo | null {
  const raw = localStorage.getItem(TOKEN_KEY)
  if (!raw) return null
  try {
    const parsed = JSON.parse(raw) as TokenInfo
    // 结构校验:缺任一关键字段(旧版/mock 数据)一律视为无效,强制重新登录
    if (!parsed.accessToken || !parsed.refreshToken || !parsed.username) return null
    return parsed
  } catch {
    return null
  }
}

export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY)
}

/** access token 是否已过期或临近过期(无令牌也视为已过期) */
export function isTokenExpired(): boolean {
  const token = loadToken()
  if (!token) return true
  return Date.now() >= token.expiresAt - EXPIRY_MARGIN_MS
}

/** 当前会话是否超管(未登录或旧版令牌无此字段一律 false，展示侧保守隐藏) */
export function isSuperUser(): boolean {
  return loadToken()?.is_superuser === true
}
