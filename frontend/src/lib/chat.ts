/**
 * 问答接口封装：SSE 流式对话 + 会话 CRUD。
 *
 * 两条身份轨道共用一个端点 `POST /api/kb/v1/chat`：
 * - 登录态传 `conversation_id`（历史由服务端从库内读），忽略 `messages`；
 * - 游客不传 `conversation_id`、改传 `messages`（本地最近若干轮），服务端完全无状态。
 *
 * 事件集：`meta` → `status`* / `reasoning`* / `delta`* → `done` / `error`。未知事件名一律静默忽略，
 * 所以服务端将来加帧不必同步改这里（也不会因为后端先升级而报错）。
 *
 * 流式必须自己写：EventSource 只支持 GET，无法带 POST body 与 Bearer，
 * 所以走 `fetch` + ReadableStream 手解 SSE 帧。返回 AbortController，
 * 调用方存下来即可实现「停止生成」。
 *
 * 鉴权头的拼法刻意分家：登录态借用 @/lib/http 的续期能力拿 Bearer（临期先续、401 再补一次），
 * 游客则是**裸 fetch**——匿名请求绝不能进续期链路，否则会被拉去弹登录框。
 */
import { createApiClient, refreshAccessToken } from '@/lib/http'
import type { Page } from '@/lib/kb'
import { isTokenExpired, loadToken } from '@/lib/tokenStore'

const kbClient = createApiClient('/api/kb/v1')

/** SSE 走裸 fetch，baseURL 与 kbClient 保持一致（Vite 代理按 /api/kb 转发） */
const CHAT_BASE = '/api/kb/v1'

/** 引用来源：编号与正文里的 [n] 对应（后端 CitationOut） */
export interface Citation {
  index: number
  chunk_id: number
  document_id: number
  kb_id: number
  doc_name: string
  section_path: string | null
  page_start: number | null
  page_end: number | null
  score: number
}

/**
 * 一条来源的页码文案：非 PDF 没有页码，缺 page_start 就整段不给（而不是给个 P-）。
 * 放在 Citation 旁边而不是某个组件里：来源列表与详情抽屉两个消费方必须念出同一个页码，
 * 各写一份就是一个漂移现场。
 */
export function pageLabel(c: Citation): string {
  if (c.page_start == null) return ''
  return c.page_end != null && c.page_end !== c.page_start ? `P${c.page_start}-${c.page_end}` : `P${c.page_start}`
}

/** 上行的历史消息（游客轨道） */
export interface ChatMessageIn {
  role: 'user' | 'assistant'
  content: string
}

/** 对应后端 ConversationOut */
export interface ApiConversation {
  id: number
  title: string
  kb_ids: number[] | null
  message_count: number
  last_message_at: string
  create_time: string
}

/** 对应后端 MessageOut（citations 是 assistant 行的来源快照） */
export interface ApiMessage {
  id: number
  role: 'user' | 'assistant'
  content: string
  /** 思维链原文：仅 assistant 行且思考型模型才有，其余为 null */
  reasoning?: string | null
  /** 本轮整段耗时（毫秒）：null/缺省 = 这个列上线前的历史行，不是"0 毫秒答完" */
  elapsed_ms?: number | null
  seq: number
  citations: Citation[] | null
  status: 'ok' | 'failed' | 'interrupted'
  model_name: string | null
  create_time: string
}

export interface SendChatInput {
  content: string
  /** 登录态续问的会话 id；省略/为 null = 新开一轮。游客务必不传（后端 400） */
  conversationId?: number | null
  /** 游客上行的最近历史；登录态后端一律忽略 */
  messages?: ChatMessageIn[]
  /** 检索范围；省略 = 名下全部库（登录）/ 全部公开库（游客） */
  kbIds?: number[]
  /**
   * 深度思考（逐轮开关，与后端 ChatRequest.enable_thinking 同名）：省略按关闭处理，
   * 但这里总是**显式带值**上行——后端默认也是关，两处各写一份默认值就是漂移的候选现场
   */
  enableThinking?: boolean
  /** false = 一次性 JSON；目前 UI 只用流式，留口子给测试与降级 */
  stream?: boolean
}

/** meta 帧：会话身份 + 本轮引用来源 + 降级说明（生成开始前就定了） */
export interface ChatMeta {
  conversation_id: number | null
  title: string
  citations: Citation[]
  /**
   * 本轮降级说明（未选库/检索失败/无命中）：答案看起来正常但依据缺失时，这是用户
   * 唯一的知情渠道。旧后端可能不带这个字段，消费侧用 `?? []` 兜一下
   */
  notices?: string[]
}

/** done 帧：本轮助手消息落库后的 id + 整轮耗时（请求进路由 → 收尾，后端口径） */
export interface ChatDone {
  message_id: number | null
  conversation_id: number | null
  /** 旧后端可能不带；缺省时调用方退回自己手上的起表差值 */
  elapsed_ms?: number | null
}

export interface ChatCallbacks {
  onMeta?: (meta: ChatMeta) => void
  onDelta?: (text: string) => void
  /**
   * 思维链片段（思考型模型的 reasoning_content）：逐帧追加到同一个气泡里，前端负责渲染
   * 成可折叠区域。它与正文同命——中断时已产出的那部分也得留下。
   * 关掉深度思考时后端直接不透传，这个回调一次也不会被叫到
   */
  onReasoning?: (text: string) => void
  /**
   * 瞬时进度（目前只有重试退避）：它只在等待期间有意义，下一个正文帧就该被顶掉，
   * 所以与 meta.notices（给本轮定性）、reasoning（思考过程本身）都不是一个生命周期
   */
  onStatus?: (text: string) => void
  onDone?: (done: ChatDone) => void
  /**
   * 含「流开始前的 HTTP 错误」与「流中的 error 事件」，detail 已由后端给到中文。
   * 第二个参数是后端算好的耗时（失败轮次也得让用户知道等了多久），流开始前的错误没有它
   */
  onError?: (detail: string, elapsedMs?: number | null) => void
}

/** 只负责拼 body：身份差异由调用方传什么决定，这里不再判登录态 */
function buildBody(input: SendChatInput): string {
  const body: Record<string, unknown> = {
    content: input.content,
    stream: input.stream ?? true,
    // 与后端同口径：无条件带布尔值，省掉这个键会被服务端读成默认值而不是"用户关了它"
    enable_thinking: input.enableThinking ?? false,
  }
  if (input.conversationId != null) body.conversation_id = input.conversationId
  if (input.kbIds?.length) body.kb_ids = input.kbIds
  if (input.messages?.length) body.messages = input.messages
  return JSON.stringify(body)
}

/** 登录态取 Bearer（临期先续一次）；游客返回 undefined，请求就不带鉴权头 */
async function bearerOrNull(): Promise<string | undefined> {
  const accessToken = loadToken()?.accessToken
  if (!accessToken) return undefined
  if (isTokenExpired()) return (await refreshAccessToken()) ?? accessToken
  return accessToken
}

/** 非 2xx 时后端一定带 detail（FastAPI 统一格式）；解析失败退化成状态码提示 */
async function detailOf(res: Response): Promise<string> {
  try {
    const data = (await res.json()) as { detail?: unknown }
    if (typeof data.detail === 'string') return data.detail
  } catch {
    // 响应体不是 JSON（网关错误等）
  }
  return `请求失败(HTTP ${res.status})`
}

/** 一帧 SSE（`\n\n` 分隔）：只关心 event 与 data，注释帧（`: ping`）直接跳过 */
interface SseFrame {
  event: string
  data: string
}

function parseFrame(raw: string): SseFrame | null {
  let event = 'message'
  const dataLines: string[] = []
  for (const line of raw.split('\n')) {
    if (line.startsWith(':')) continue // 保活注释帧
    if (line.startsWith('event:')) event = line.slice(6).trim()
    else if (line.startsWith('data:')) dataLines.push(line.slice(5).replace(/^ /, ''))
  }
  if (dataLines.length === 0) return null
  return { event, data: dataLines.join('\n') }
}

function dispatchFrame(frame: SseFrame, callbacks: ChatCallbacks): void {
  let payload: unknown
  try {
    payload = JSON.parse(frame.data)
  } catch {
    return // 半截帧/非法 JSON：丢掉这一帧不影响后续流
  }
  if (frame.event === 'meta') callbacks.onMeta?.(payload as ChatMeta)
  else if (frame.event === 'delta') callbacks.onDelta?.((payload as { text: string }).text)
  else if (frame.event === 'reasoning') callbacks.onReasoning?.((payload as { text: string }).text)
  else if (frame.event === 'status') callbacks.onStatus?.((payload as { text: string }).text)
  else if (frame.event === 'done') callbacks.onDone?.(payload as ChatDone)
  else if (frame.event === 'error') {
    const p = payload as { detail: string; elapsed_ms?: number | null }
    callbacks.onError?.(p.detail, p.elapsed_ms)
  }
}

/**
 * 发起一轮问答。返回 AbortController：`abort()` 即「停止生成」，
 * 后端会把已产出的部分正文以 interrupted 落库（登录态）/ 交调用方落本地（游客）。
 * 主动 abort 不再回调 onError——那是用户自己的意图，不是错误。
 */
export function sendChat(input: SendChatInput, callbacks: ChatCallbacks): AbortController {
  const controller = new AbortController()
  void run()

  async function run(): Promise<void> {
    const signal = controller.signal
    const body = buildBody(input)
    const post = (bearer?: string) =>
      fetch(`${CHAT_BASE}/chat`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(bearer ? { Authorization: `Bearer ${bearer}` } : {}),
          Accept: 'text/event-stream',
        },
        body,
        signal,
      })

    try {
      const bearer = await bearerOrNull()
      let res = await post(bearer)
      // 服务端仍判 401（刚过期/时钟漂移）：续期后重发一次；游客不在这条链路上
      if (res.status === 401 && bearer) {
        const refreshed = await refreshAccessToken()
        if (refreshed) res = await post(refreshed)
      }
      if (!res.ok) {
        callbacks.onError?.(await detailOf(res))
        return
      }
      if (!res.body) {
        callbacks.onError?.('服务端未返回数据流')
        return
      }

      const reader = res.body.getReader()
      const decoder = new TextDecoder()
      let buffer = ''
      // 帧以空行分隔；一次 read 可能落在帧中间，故残余留到 buffer 等下一块
      for (;;) {
        const { done, value } = await reader.read()
        if (done) break
        buffer += decoder.decode(value, { stream: true })
        let cut = buffer.indexOf('\n\n')
        while (cut >= 0) {
          const frame = parseFrame(buffer.slice(0, cut))
          buffer = buffer.slice(cut + 2)
          if (frame) dispatchFrame(frame, callbacks)
          cut = buffer.indexOf('\n\n')
        }
      }
      // 收尾残余：正常应为空，只在服务端少发一个换行时兜一下
      const tail = parseFrame(buffer)
      if (tail) dispatchFrame(tail, callbacks)
    } catch (err) {
      if (signal.aborted) return
      callbacks.onError?.(err instanceof Error ? err.message : '问答请求失败')
    }
  }

  return controller
}

// ==================== 会话管理（仅登录态可用） ====================

/** 会话分页列表：GET /conversations?page=&page_size=&q=（q 为标题模糊匹配） */
export function listConversations(page = 1, pageSize = 20, q?: string): Promise<Page<ApiConversation>> {
  const search = new URLSearchParams({ page: String(page), page_size: String(pageSize) })
  if (q?.trim()) search.set('q', q.trim())
  return kbClient.request<Page<ApiConversation>>(`/conversations?${search.toString()}`)
}

/** 会话内全量消息（含 citations，供回看） */
export function listMessages(conversationId: number): Promise<ApiMessage[]> {
  return kbClient.request<ApiMessage[]>(`/conversations/${conversationId}/messages`)
}

/** 重命名会话 */
export function renameConversation(conversationId: number, title: string): Promise<ApiConversation> {
  return kbClient.request<ApiConversation>(`/conversations/${conversationId}`, {
    method: 'PATCH',
    body: JSON.stringify({ title }),
  })
}

/** 删除会话（软删） */
export function deleteConversation(conversationId: number): Promise<{ detail: string }> {
  return kbClient.request<{ detail: string }>(`/conversations/${conversationId}`, { method: 'DELETE' })
}
