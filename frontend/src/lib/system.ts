/**
 * 系统设置服务：超管专属的 AI 服务端点配置（嵌入 + LLM 两域同构），
 * 调用后端 /api/kb/v1/system/*。请求与 401 无感续期统一走 @/lib/http；
 * 非超管访问后端一律 403（detail 抛为 Error.message）。
 * 回显约定：key 永远 masked（明文只在提交时单向过界一次）；base_url/model 非敏感明文直出。
 * 配置域统一（2026-11）：嵌入/LLM/重排序/VLM 各域都是"API 地址 + Key + 模型"的命名端点，
 * 可存多条、同时只选用一条；旧的 per-provider API key 接口已随后端注册表退役。
 * 重排序/VLM 域现状：端点清单与选用位可用，消费链路（检索重排/摄取 VisionExtractor）接线后自动读选用项。
 */
import { createApiClient } from '@/lib/http'

const systemClient = createApiClient('/api/kb/v1/system')

/** 服务域：决定路径段（/{domain}-endpoints、/{domain}-active） */
export type EndpointDomain = 'embedding' | 'llm' | 'rerank' | 'vlm'

/** 对应后端 EndpointOut（嵌入域多一个实测 dim）：列表回显，key masked */
export interface ServiceEndpoint {
  id: string
  label: string
  base_url: string
  model: string
  masked_api_key: string
  is_default: boolean
  updated_at: string | null
  /** 仅嵌入域：校验那次实发测得的向量维度（建库时固化进库的就是它） */
  dim?: number
}

/** 新增/更新入参：model 选填（空串=不登记，请求体不携带）；更新时 api_key 置空 = 沿用库内旧 key（改地址免重填） */
export interface ServiceEndpointInput {
  label: string
  base_url: string
  model: string
  api_key?: string
}

/** 端点清单（按创建序，选用项带 is_default 标记） */
export function listEndpoints(domain: EndpointDomain): Promise<ServiceEndpoint[]> {
  return systemClient.request<ServiceEndpoint[]>(`/${domain}-endpoints`)
}

/** 新增端点：后端实发最小请求校验通过才落库（嵌入域顺带实测 dim）；首条自动置选用。失败抛 detail */
export function createEndpoint(domain: EndpointDomain, input: ServiceEndpointInput): Promise<{ id: string }> {
  return systemClient.request<{ id: string }>(`/${domain}-endpoints`, {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

/** 更新端点（重新校验不过则旧配置原样保留） */
export function updateEndpoint(
  domain: EndpointDomain, id: string, input: ServiceEndpointInput,
): Promise<{ id: string }> {
  return systemClient.request<{ id: string }>(`/${domain}-endpoints/${id}`, {
    method: 'PUT',
    body: JSON.stringify(input),
  })
}

/** 删除端点（删的是选用位则后端自动顺延最早剩余） */
export function deleteEndpoint(domain: EndpointDomain, id: string): Promise<void> {
  return systemClient.request<void>(`/${domain}-endpoints/${id}`, { method: 'DELETE' })
}

/** 切换选用端点（嵌入摄取/问答生成用哪条） */
export function setActiveEndpoint(domain: EndpointDomain, id: string): Promise<{ id: string }> {
  return systemClient.request<{ id: string }>(`/${domain}-active`, {
    method: 'PUT',
    body: JSON.stringify({ id }),
  })
}
