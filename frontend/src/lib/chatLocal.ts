/**
 * 游客对话的本地存储：后端对游客完全无状态（不落一行），历史只活在这一份 localStorage 里。
 *
 * 三条约束决定了这里的写法：
 * 1. 上限要硬：单会话消息条数封顶、总体积封顶（超了丢最旧），否则一直问下去会把配额吃穿；
 *    思维链也算进体积——它常比正文长一个量级，先撞到的往往是体积而不是条数；
 * 2. `setItem` 满了会**抛异常**，不抛就静默丢数据——所以写失败一律转成中文 Error 给调用方 Toast；
 * 3. id 用 uuid，与服务端自增 id 不同域，故 URL 上走 `/chat/local/{uuid}`，避免拿 uuid 去撞服务端 id。
 */

const GUEST_CHAT_KEY = 'asksource-chat-guest'

/** 单会话消息条数上限：超了丢最早的（问答上下文本来也只用最近几轮） */
const MAX_MESSAGES_PER_CONVERSATION = 200

/** 整个存储的体积上限（UTF-8 字节）：localStorage 一般 5MB，留 1MB 给同域其它键 */
const MAX_STORE_BYTES = 4 * 1024 * 1024

/** 送给服务端的上下文条数，与后端 settings.chat_context_window 同值 */
export const CHAT_CONTEXT_WINDOW = 8

/** 游客单次上行的消息条数硬顶，与后端 settings.chat_guest_max_messages 同值 */
export const GUEST_MAX_MESSAGES = 20

export interface GuestMessage {
  role: 'user' | 'assistant'
  content: string
  /**
   * 思维链原文（思考型模型才有）：存它是为了刷新/回看历史时折叠区还能展开，
   * 与登录态落进 messages.reasoning 同一口径
   */
  reasoning?: string
  /**
   * 本轮整段耗时（毫秒）：存它而不是存起止时间，与后端 messages.elapsed_ms 同一口径；
   * 后端给过就用后端的数，断开/停止那种后端拿不到的时刻才落到本地差值
   */
  elapsedMs?: number
}

export interface GuestConversation {
  id: string
  title: string
  /** 与后端会话行的 kb_ids 对应；游客暂不选库，恒为 null = 全部公开库 */
  kbIds: number[] | null
  /** ISO 字符串；列表排序键 */
  updatedAt: string
  /** 建档时间；本次之前建的旧行没这个字段，读方需回退到 updatedAt */
  createdAt?: string
  messages: GuestMessage[]
}

interface GuestStore {
  conversations: GuestConversation[]
}

function newId(): string {
  // crypto.randomUUID 只在安全上下文有（localhost 满足，局域网 IP 直连时不满足）
  const uuid = globalThis.crypto?.randomUUID?.()
  if (uuid) return uuid
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`
}

/** 存储损坏（手改过/版本变化）时按空处理，不让整个页面白屏 */
function readStore(): GuestConversation[] {
  try {
    const raw = localStorage.getItem(GUEST_CHAT_KEY)
    if (!raw) return []
    const parsed = JSON.parse(raw) as Partial<GuestStore>
    if (!Array.isArray(parsed.conversations)) return []
    return parsed.conversations.filter(
      (c): c is GuestConversation => typeof c?.id === 'string' && Array.isArray(c?.messages),
    )
  } catch {
    return []
  }
}

function byteLength(value: string): number {
  return new TextEncoder().encode(value).length
}

/**
 * 落盘前先在盘上收口：单会话削条数、总体积削最旧会话。
 * 抛错只有一种来源——浏览器配额，这时数据维持原样，由调用方 Toast 提示用户清理。
 */
function writeStore(conversations: GuestConversation[], keepId?: string): void {
  const trimmed = conversations.map((c) => ({
    ...c,
    messages: c.messages.slice(-MAX_MESSAGES_PER_CONVERSATION),
  }))
  let json = JSON.stringify({ conversations: trimmed })
  while (byteLength(json) > MAX_STORE_BYTES) {
    // 优先保住当前正在写的这条，其它按更新时间从最旧开始丢
    const victim = [...trimmed]
      .filter((c) => c.id !== keepId)
      .sort((a, b) => a.updatedAt.localeCompare(b.updatedAt))[0]
    if (!victim) break // 只剩当前一条还超预算，再丢就丢到用户正用的会话了
    trimmed.splice(trimmed.indexOf(victim), 1)
    json = JSON.stringify({ conversations: trimmed })
  }
  try {
    localStorage.setItem(GUEST_CHAT_KEY, json)
  } catch {
    throw new Error('本地存储空间不足，请先在历史页清理部分对话')
  }
}

/** 会话列表：按最后活动倒序；q 为标题模糊匹配（游客没有服务端，就地过滤） */
export function listGuestConversations(q?: string): GuestConversation[] {
  const all = [...readStore()].sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
  const keyword = q?.trim().toLowerCase()
  if (!keyword) return all
  return all.filter(
    (c) =>
      c.title.toLowerCase().includes(keyword) ||
      c.messages.some((m) => m.content.toLowerCase().includes(keyword)),
  )
}

export function getGuestConversation(id: string): GuestConversation | null {
  return readStore().find((c) => c.id === id) ?? null
}

/** 新建会话：只落一行空会话，标题等首轮提问时再改（避免点一下新对话就冒出一条幽灵行） */
export function createGuestConversation(title = '新对话'): GuestConversation {
  const conv: GuestConversation = {
    id: newId(),
    title,
    kbIds: null,
    updatedAt: new Date().toISOString(),
    createdAt: new Date().toISOString(),
    messages: [],
  }
  writeStore([conv, ...readStore()], conv.id)
  return conv
}

/**
 * 追加消息并刷新活跃时间；返回更新后的会话，id 不存在（已被清理）则返回 null。
 * 写入时机与后端一致：done 落完整答复，abort/网络错落已收部分——已付的 token 不能丢。
 */
export function appendGuestMessages(
  id: string,
  messages: GuestMessage[],
  title?: string,
): GuestConversation | null {
  const all = readStore()
  const index = all.findIndex((c) => c.id === id)
  if (index < 0) return null
  const updated: GuestConversation = {
    ...all[index],
    // 标题只在首轮（原本还是默认值）时由调用方给，后续轮不改名
    title: title && all[index].title === '新对话' ? title : all[index].title,
    updatedAt: new Date().toISOString(),
    messages: [...all[index].messages, ...messages],
  }
  all[index] = updated
  writeStore(all, updated.id)
  return updated
}

export function renameGuestConversation(id: string, title: string): void {
  const all = readStore()
  const index = all.findIndex((c) => c.id === id)
  if (index < 0) return
  all[index] = { ...all[index], title }
  // 重命名不算活动，不动 updatedAt（否则列表会被改名动作乱序顶上来）
  writeStore(all, id)
}

export function deleteGuestConversation(id: string): void {
  writeStore(readStore().filter((c) => c.id !== id))
}

export function clearGuestConversations(): void {
  localStorage.removeItem(GUEST_CHAT_KEY)
}

/**
 * 取最近若干条作为上行的多轮上下文：超预算先丢头部，与服务端窗口口径一致。
 * 只取 content、不取 reasoning：思维链是模型当时的草稿而不是结论，回传回去
 * 既烧 token 又让它把自己的旧推断当依据（与后端历史只读 content 列同一约定）。
 */
export function pickRecent(
  messages: GuestMessage[],
  limit = CHAT_CONTEXT_WINDOW,
): { role: 'user' | 'assistant'; content: string }[] {
  return messages
    .filter((m) => m.content.trim() !== '')
    .slice(-Math.min(limit, GUEST_MAX_MESSAGES))
    .map((m) => ({ role: m.role, content: m.content }))
}
