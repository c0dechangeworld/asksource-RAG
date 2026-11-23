/**
 * 知识库服务：调用后端 KB 接口 /api/kb/v1/*。
 * 请求与 401 无感续期统一走 @/lib/http；这里只做类型与端点封装。
 * embedding_model 不在此暴露——建库时后端固化当时选用的嵌入端点（模型+实测维度，建库后不可变），
 * 端点清单的管理在 @/lib/system（仅超管）。
 */
import { createApiClient } from '@/lib/http'

const kbClient = createApiClient('/api/kb/v1')

/** 知识库可见性：后端枚举 private/team/public（跨用户可见链路未打通前仅Owner可访问） */
export type KbVisibility = 'private' | 'team' | 'public'

/** 可见性中文文案（共享弹窗与列表徽标共用） */
export const VISIBILITY_LABELS: Record<KbVisibility, string> = {
  private: '私有',
  team: '团队可见',
  public: '公开',
}

/** 对应后端 KnowledgeBaseOut（datetime 字段以 ISO 字符串过界） */
export interface KnowledgeBase {
  id: number
  name: string
  description: string | null
  visibility: KbVisibility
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
  /** 失败阶段（仅 status=failed 有意义）；null = 这条记录早于阶段字段，只能回落到推断 */
  failed_step: string | null
  error_message: string | null
  chunk_count: number
  create_time: string
  update_time: string
}

/**
 * 对应后端 ChunkOut：对话里点开引用来源时要读的正文片段。
 * 刻意不带 doc_name：文档名在引用快照里已经有了，而后端 KbChunk.document 是懒加载关系，
 * async 下取它会当场炸。chunk_index 是文档内序号（0 基），配合引用里的章节与页码定位。
 */
export interface KbChunkDetail {
  id: number
  kb_id: number
  document_id: number
  chunk_index: number
  content: string
  char_count: number
  section_path: string | null
  page_start: number | null
  page_end: number | null
}

/** 分页信封（对应后端 PageDocumentOut） */
export interface Page<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

/** 我的知识库列表 */
export function listKnowledgeBases(): Promise<KnowledgeBase[]> {
  return kbClient.request<KnowledgeBase[]>('/bases')
}

/** 知识库详情：非本人库/不存在分别返回 403/404（detail 已由 http 抛出为 Error.message） */
export function getKnowledgeBase(id: number): Promise<KnowledgeBase> {
  return kbClient.request<KnowledgeBase>(`/bases/${id}`)
}

/** 库内文档分页列表：按创建时间倒序，GET /bases/{kb_id}/documents?page=&page_size= */
export function listDocuments(kbId: number, page = 1, pageSize = 20): Promise<Page<KbDocument>> {
  return kbClient.request<Page<KbDocument>>(`/bases/${kbId}/documents?page=${page}&page_size=${pageSize}`)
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

/** 更新知识库（只传需要改的字段）：PATCH /bases/{kb_id}；同名 409，非法 visibility 422 */
export function updateKnowledgeBase(
  id: number,
  input: { name?: string; description?: string | null; visibility?: KbVisibility },
): Promise<KnowledgeBase> {
  return kbClient.request<KnowledgeBase>(`/bases/${id}`, {
    method: 'PATCH',
    body: JSON.stringify(input),
  })
}

/**
 * 删除知识库（软删，级联文档与切片；向量 collection 由后端后台任务 drop）：DELETE /bases/{kb_id}。
 * 后端在响应发出后才 commit，调用方应乐观移除而非重拉列表。
 */
export function deleteKnowledgeBase(id: number): Promise<{ detail: string }> {
  return kbClient.request<{ detail: string }>(`/bases/${id}`, { method: 'DELETE' })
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

/**
 * 删除库内文档（软删，级联切片）：DELETE /documents/{doc_id}，成功返回 {detail}。
 * 后端在响应发出后才 commit，紧随其后的列表重拉可能仍读到旧行，调用方应乐观移除。
 */
export function deleteDocument(docId: number): Promise<{ detail: string }> {
  return kbClient.request<{ detail: string }>(`/documents/${docId}`, { method: 'DELETE' })
}

/**
 * 触发单文档摄取（解析→切分→嵌入→入库）：POST /documents/{doc_id}/ingest，202 返回文档快照。
 * 后端流水线尚未接通时返回 501，detail 已由 http 抛出为 Error.message，调用方 Toast 透出即可。
 */
export function ingestDocument(docId: number): Promise<KbDocument> {
  return kbClient.request<KbDocument>(`/documents/${docId}/ingest`, { method: 'POST' })
}

/**
 * 读取一条引用来源的正文：GET /chunks/{chunk_id}。
 * 判据与问答检索口径对齐（公开库连游客都能读，其余只认 owner），所以游客不带令牌也不该 401；
 * 切片被删、所属库被删、无权访问三种落空后端给同一句 404，detail 由 http 抛成 Error.message。
 */
export function getChunkDetail(chunkId: number): Promise<KbChunkDetail> {
  return kbClient.request<KbChunkDetail>(`/chunks/${chunkId}`)
}
