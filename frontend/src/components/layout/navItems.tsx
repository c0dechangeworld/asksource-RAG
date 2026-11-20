/**
 * 导航菜单配置：Sidebar 与 TopBar 共用。
 * 图标用内联 SVG 避免引入额外依赖；未来若项多再迁 lucide-react。
 */
import type { ReactElement, SVGProps } from 'react'

type IconType = (p: SVGProps<SVGSVGElement>) => ReactElement

const base = {
  width: 18,
  height: 18,
  viewBox: '0 0 24 24',
  fill: 'none',
  stroke: 'currentColor',
  strokeWidth: 2,
  strokeLinecap: 'round' as const,
  strokeLinejoin: 'round' as const,
}

const ChatIcon: IconType = (p) => (
  <svg {...base} {...p}>
    <path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z" />
  </svg>
)

const BookIcon: IconType = (p) => (
  <svg {...base} {...p}>
    <path d="M4 19.5A2.5 2.5 0 0 1 6.5 17H20" />
    <path d="M6.5 2H20v20H6.5A2.5 2.5 0 0 1 4 19.5v-15A2.5 2.5 0 0 1 6.5 2z" />
  </svg>
)

const StarIcon: IconType = (p) => (
  <svg {...base} {...p}>
    <polygon points="12 2 15.09 8.26 22 9.27 17 14.14 18.18 21.02 12 17.77 5.82 21.02 7 14.14 2 9.27 8.91 8.26 12 2" />
  </svg>
)

const HistoryIcon: IconType = (p) => (
  <svg {...base} {...p}>
    <path d="M3 3v5h5" />
    <path d="M3.05 13A9 9 0 1 0 6 5.3L3 8" />
    <path d="M12 7v5l4 2" />
  </svg>
)

const SettingsIcon: IconType = (p) => (
  <svg {...base} {...p}>
    <circle cx="12" cy="12" r="3" />
    <path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 1 1-4 0v-.09A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 1 1 0-4h.09A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 1 1 4 0v.09a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 1 1 0 4h-.09a1.65 1.65 0 0 0-1.51 1z" />
  </svg>
)

export interface NavItem {
  to: string
  label: string
  icon: IconType
  /** true 表示"精确匹配才高亮"；否则用前缀匹配(/kb 命中 /kb/:id) */
  end?: boolean
}

// 首页即对话（2026-11）：原"首页"项随 HomePage 退役，对话为首项；TopBar Logo 仍指 / 经重定向落在对话
export const NAV_ITEMS: NavItem[] = [
  { to: '/chat', label: '对话', icon: ChatIcon },
  { to: '/kb', label: '知识库', icon: BookIcon },
  { to: '/fav', label: '收藏', icon: StarIcon },
  { to: '/history', label: '历史', icon: HistoryIcon },
  { to: '/settings', label: '设置', icon: SettingsIcon },
]

/**
 * 窄条态（w-14）图标下方的文字样式：仍用完整标签而不做缩写——两个汉字在 56px 里也偏挤，
 * 缩写反而歧义（"知"/"历"不成词），所以保留原标签 + truncate 兜底。
 */
export const ICON_ONLY_LABEL = 'w-12 truncate text-center text-[9px] leading-none'
