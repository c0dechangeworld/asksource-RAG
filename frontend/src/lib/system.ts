/**
 * 系统设置服务：超管专属的 AI 服务密钥管理，调用后端 /api/kb/v1/system/*。
 * 请求与 401 无感续期统一走 @/lib/http；非超管访问后端一律 403（detail 抛为 Error.message）。
 * 回显永远是 masked 形态，明文只在 PUT 提交时单向过界一次。
 */
import { createApiClient } from '@/lib/http'

const systemClient = createApiClient('/api/kb/v1/system')

/** 对应后端 ApiKeyStatusOut：configured=false 表示该 provider 尚未在线配置 */
export interface ApiKeyStatus {
  provider: string
  configured: boolean
  masked: string | null
  updated_at: string | null
}

/** 对应后端 ApiKeyUpdatedOut：validated=true 表示已通过实发连通性校验 */
export interface ApiKeyUpdated {
  provider: string
  masked: string
  validated: boolean
}

/** 查询某 provider 的 API Key 配置状态（masked 回显） */
export function getEmbedderApiKeyStatus(provider = 'siliconflow'): Promise<ApiKeyStatus> {
  return systemClient.request<ApiKeyStatus>(`/embedding-api-key?provider=${encodeURIComponent(provider)}`)
}

/** 保存某 provider 的 API Key：后端先连通性校验，通过才加密落库；失败抛 detail */
export function putEmbedderApiKey(provider: string, apiKey: string): Promise<ApiKeyUpdated> {
  return systemClient.request<ApiKeyUpdated>('/embedding-api-key', {
    method: 'PUT',
    body: JSON.stringify({ provider, api_key: apiKey }),
  })
}
