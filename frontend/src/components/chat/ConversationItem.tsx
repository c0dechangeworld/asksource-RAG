/**
 * 会话列表的一行：标题一行截断 + hover 出 ⋯ 菜单（重命名 / 删除）。
 * 重命名是行内 input：Enter 提交、blur 提交、Esc 还原（对齐 KBDetailPage 的就地编辑习惯）。
 * 相对时间只在 message_count>0 时显示：后端建会话即把 last_message_at 置 now，
 * 空会话也显示就会冒出一条刚点出来的「今天」幽灵行。
 */
import { useEffect, useRef, useState } from 'react'
import type { ConversationSummary } from '@/lib/chatHistory'

interface Props {
  item: ConversationSummary
  active: boolean
  onSelect: (id: string) => void
  onRename: (id: string, title: string) => void
  onDelete: (id: string, title: string) => void
}

/** 今天给时分（同日多条要看先后），昨天/7 天内给相对量，更早给日期 */
function formatRelative(iso: string): string {
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const now = new Date()
  const startOfToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime()
  const dayDiff = Math.floor((startOfToday - d.getTime()) / 86400000)
  if (dayDiff <= 0) return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
  if (dayDiff === 1) return '昨天'
  if (dayDiff < 7) return `${dayDiff} 天前`
  return `${d.getMonth() + 1}月${d.getDate()}日`
}

export default function ConversationItem({ item, active, onSelect, onRename, onDelete }: Props) {
  const [menuOpen, setMenuOpen] = useState(false)
  const [editing, setEditing] = useState(false)
  const [draft, setDraft] = useState(item.title)
  const rowRef = useRef<HTMLDivElement>(null)
  // Esc 后紧接着会触发 blur，用一个瞬时标记把这次 blur 的提交拦掉
  const canceledRef = useRef(false)

  useEffect(() => {
    if (!editing) setDraft(item.title)
  }, [item.title, editing])

  useEffect(() => {
    if (!menuOpen) return
    const onDocClick = (e: MouseEvent) => {
      if (rowRef.current && !rowRef.current.contains(e.target as Node)) setMenuOpen(false)
    }
    document.addEventListener('mousedown', onDocClick)
    return () => document.removeEventListener('mousedown', onDocClick)
  }, [menuOpen])

  function commit() {
    const title = draft.trim()
    setEditing(false)
    if (!title || title === item.title) return
    onRename(item.id, title)
  }

  const time = item.messageCount > 0 ? formatRelative(item.updatedAt) : ''

  if (editing) {
    return (
      <input
        autoFocus
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onBlur={() => {
          if (canceledRef.current) {
            canceledRef.current = false
            setDraft(item.title)
            return
          }
          commit()
        }}
        onKeyDown={(e) => {
          // 提交只走 blur 一条路：Enter 直接交还焦点，否则 Enter+blur 会发出两次 PATCH
          if (e.key === 'Enter') {
            e.preventDefault()
            e.currentTarget.blur()
          } else if (e.key === 'Escape') {
            canceledRef.current = true
            setEditing(false)
          }
        }}
        className="w-full rounded-md border border-gray-300 bg-white px-2 py-1.5 text-sm text-gray-900 focus:outline-none focus:ring-2 focus:ring-gray-300"
      />
    )
  }

  return (
    <div
      ref={rowRef}
      className={`group relative flex items-center gap-1 rounded-md pr-1 transition ${
        active ? 'bg-gray-200/70 text-gray-900' : 'text-gray-700 hover:bg-gray-200/60'
      }`}
    >
      <button
        type="button"
        onClick={() => onSelect(item.id)}
        title={item.title}
        className="min-w-0 flex-1 truncate px-2.5 py-1.5 text-left text-sm"
      >
        {item.title}
      </button>

      {/* 时间只在菜单收起且非编辑态占位，宽度不够时先让位给标题 */}
      {time && !menuOpen && (
        <span className="shrink-0 text-[11px] text-gray-400 transition group-hover:opacity-0">
          {time}
        </span>
      )}

      <button
        type="button"
        aria-label="更多操作"
        onClick={() => setMenuOpen((v) => !v)}
        className={`shrink-0 rounded p-1 text-gray-400 transition hover:bg-gray-300/60 hover:text-gray-700 focus:opacity-100 ${
          menuOpen ? 'opacity-100' : 'opacity-0 group-hover:opacity-100'
        }`}
      >
        <svg width={14} height={14} viewBox="0 0 24 24" fill="currentColor">
          <circle cx="5" cy="12" r="1.7" />
          <circle cx="12" cy="12" r="1.7" />
          <circle cx="19" cy="12" r="1.7" />
        </svg>
      </button>

      {menuOpen && (
        <div className="absolute right-0 top-full z-20 mt-1 w-28 overflow-hidden rounded-lg border border-gray-200 bg-white py-1 shadow-lg">
          <button
            type="button"
            onClick={() => {
              setMenuOpen(false)
              setEditing(true)
            }}
            className="block w-full px-3 py-1.5 text-left text-sm text-gray-700 transition hover:bg-gray-100"
          >
            重命名
          </button>
          <button
            type="button"
            onClick={() => {
              setMenuOpen(false)
              onDelete(item.id, item.title)
            }}
            className="block w-full px-3 py-1.5 text-left text-sm text-red-600 transition hover:bg-red-50"
          >
            删除
          </button>
        </div>
      )}
    </div>
  )
}
