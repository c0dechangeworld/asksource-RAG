/**
 * 会话列表的数据源抽象 + 跨组件刷新。
 *
 * 侧栏与 /history 都要"列表 / 重命名 / 删除"，但登录态在服务端、游客在 localStorage。
 * 把这三件事收进 ConversationSource 的两个实现，页面只管换一个源，不写两套分支。
 *
 * 刷新用 window 自定义事件而不是 zustand/context：没有需要共享的派生状态，
 * 生成结束后"重拉首页"语义与服务端分页天然一致；引状态库反而是为一个订阅点付代价。
 */
import { deleteConversation, listConversations, renameConversation } from '@/lib/chat'
import type { ApiConversation } from '@/lib/chat'
import { getToken } from '@/lib/auth'
import {
  clearGuestConversations,
  deleteGuestConversation,
  listGuestConversations,
  renameGuestConversation,
} from '@/lib/chatLocal'
import type { GuestConversation } from '@/lib/chatLocal'

/** 订阅方据此重拉列表；ChatPage 在 done / 新会话建立 / 停止生成后 emit */
export const CHAT_CHANGED_EVENT = 'chat-history:changed'

/** 两个源共用的会话摘要形状：id 统一成字符串（服务端数字 id 与本地 uuid 同域存放） */
export interface ConversationSummary {
  id: string
  title: string
  messageCount: number
  /** 最后活动时间（服务端 last_message_at / 本地 updatedAt）：列表排序键 */
  updatedAt: string
  /** 建档时间；本地旧行没这个字段时退化为 updatedAt */
  createdAt: string
}

export interface ConversationPage {
  items: ConversationSummary[]
  total: number
  page: number
  pageSize: number
}

export interface ListOptions {
  q?: string
  page?: number
  pageSize?: number
}

export interface ConversationSource {
  list(opts: ListOptions): Promise<ConversationPage>
  rename(id: string, title: string): Promise<void>
  remove(id: string): Promise<void>
  /** 游客的本地存储可以整体清空，服务端没有这个概念 */
  clearAll?(): void
}

function fromApi(row: ApiConversation): ConversationSummary {
  return {
    id: String(row.id),
    title: row.title,
    messageCount: row.message_count,
    updatedAt: row.last_message_at,
    createdAt: row.create_time,
  }
}

function fromLocal(row: GuestConversation): ConversationSummary {
  return {
    id: row.id,
    title: row.title,
    messageCount: row.messages.length,
    updatedAt: row.updatedAt,
    createdAt: row.createdAt ?? row.updatedAt,
  }
}

/** 登录态：打服务端 /conversations，分页与标题模糊匹配都在后端 */
const apiSource: ConversationSource = {
  async list({ q, page = 1, pageSize = 20 }) {
    const res = await listConversations(page, pageSize, q)
    return { items: res.items.map(fromApi), total: res.total, page: res.page, pageSize: res.page_size }
  },
  async rename(id, title) {
    await renameConversation(Number(id), title)
  },
  async remove(id) {
    await deleteConversation(Number(id))
  },
}

/** 游客：读 localStorage，分页在本地切 */
const localSource: ConversationSource = {
  async list({ q, page = 1, pageSize = 20 }) {
    const all = listGuestConversations(q)
    const start = (page - 1) * pageSize
    return { items: all.map(fromLocal).slice(start, start + pageSize), total: all.length, page, pageSize }
  },
  async rename(id, title) {
    renameGuestConversation(id, title)
  },
  async remove(id) {
    deleteGuestConversation(id)
  },
  clearAll() {
    clearGuestConversations()
  },
}

/** 按当前身份取源：登录与否决定服务端还是本地，调用方不自己判 */
export function getConversationSource(): ConversationSource {
  return getToken() ? apiSource : localSource
}

export function isGuestSource(): boolean {
  return getToken() === null
}

/**
 * 会话在 URL 上的唯一形态：登录=数字 id 走 /chat/:id，游客=uuid 走 /chat/local/:uuid。
 * 分流是必须的——拿 uuid 去撞服务端 id 会 404，反之本地会话会被服务端列表漏掉。
 */
export function chatPath(id: string): string {
  return /^\d+$/.test(id) ? `/chat/${id}` : `/chat/local/${id}`
}

/** 广播"历史变了"，让侧栏/历史页重拉；不带数据，订阅方自己去重拉 */
export function emitChatChanged(): void {
  window.dispatchEvent(new Event(CHAT_CHANGED_EVENT))
}

/** 订阅变更，返回取消函数（组件 useEffect 直接 return） */
export function subscribeChatChanged(fn: () => void): () => void {
  window.addEventListener(CHAT_CHANGED_EVENT, fn)
  return () => window.removeEventListener(CHAT_CHANGED_EVENT, fn)
}
