/**
 * 知识库服务：调用后端 KB 接口 /api/kb/v1/*。
 * 请求与 401 无感续期统一走 @/lib/http；这里只做类型与端点封装。
 * embedding_model 不在此暴露——后端当前仅允许唯一模型且建库后不可变，前端一律走后端默认。
 */
import { createApiClient } from '@/lib/http'

const kbClient = createApiClient('/api/kb/v1')

/** 对应后端 KnowledgeBaseOut（datetime 字段以 ISO 字符串过界） */
export interface KnowledgeBase {
  id: number
  name: string
  description: string | null
  visibility: string
  embedding_model: string
  embedding_dim: number
  status: string
  create_time: string
  update_time: string
}

/** 对应后端 DocumentOut（上传成功后落盘+建档，status 停在 pending；解析/嵌入流水线为后续步骤） */
export interface KbDocument {
  id: number
  kb_id: number
  name: string
  file_type: string
  file_size: number
  file_hash: string
  status: string
  error_message: string | null
  chunk_count: number
  create_time: string
  update_time: string
}

/** 我的知识库列表 */
export function listKnowledgeBases(): Promise<KnowledgeBase[]> {
  return kbClient.request<KnowledgeBase[]>('/bases')
}

/** 知识库详情：非本人库/不存在分别返回 403/404（detail 已由 http 抛出为 Error.message） */
export function getKnowledgeBase(id: number): Promise<KnowledgeBase> {
  return kbClient.request<KnowledgeBase>(`/bases/${id}`)
}

/** 库内文档列表（只读）：GET /bases/{kb_id}/documents */
export function listDocuments(kbId: number): Promise<KbDocument[]> {
  return kbClient.request<KbDocument[]>(`/bases/${kbId}/documents`)
}

/** 创建知识库：同名后端返回 409（detail 已由 http 抛出为 Error.message） */
export function createKnowledgeBase(input: {
  name: string
  description?: string | null
}): Promise<KnowledgeBase> {
  return kbClient.request<KnowledgeBase>('/bases', {
    method: 'POST',
    body: JSON.stringify(input),
  })
}

/**
 * 上传文档：multipart 提交到 /bases/{kb_id}/documents/upload，成功返回 pending 文档(202)。
 * file 为唯一文件字段；immediate_index 固定 false（同步入库流水线未接）。
 * 后端校验会以 detail 抛出：类型不在白名单 415、超大小上限 413、库内同名 409、空名 422。
 */
export function uploadDocument(kbId: number, file: File): Promise<KbDocument> {
  const form = new FormData()
  form.append('file', file)
  form.append('immediate_index', 'false')
  return kbClient.request<KbDocument>(`/bases/${kbId}/documents/upload`, {
    method: 'POST',
    body: form,
  })
}
