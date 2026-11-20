/**
 * 主导航窄条（双栏骨架的左栏，2026-11）：w-14 定宽，图标 + 下方 9px 文字。
 * 不再是可折叠的那一栏——折叠语义已让给右侧会话栏（AppLayout 的 drawerOpen），
 * 窄条本身在任何断点都保持 56px，不再进一步收缩。
 */
import { NavLink } from 'react-router-dom'
import { ICON_ONLY_LABEL, NAV_ITEMS } from '@/components/layout/navItems'

export default function Sidebar() {
  return (
    <nav className="flex w-14 shrink-0 flex-col border-r border-gray-200 bg-gray-50 py-3">
      <ul className="flex flex-col gap-1 px-1.5">
        {NAV_ITEMS.map((item) => {
          const Icon = item.icon
          return (
            <li key={item.to}>
              <NavLink
                to={item.to}
                end={item.end}
                title={item.label}
                className={({ isActive }) =>
                  `flex flex-col items-center gap-1 rounded-md px-1 py-2 transition ${
                    isActive
                      ? 'bg-gray-200/70 font-medium text-gray-900'
                      : 'text-gray-600 hover:bg-gray-200/60'
                  }`
                }
              >
                <Icon className="shrink-0" />
                <span className={ICON_ONLY_LABEL}>{item.label}</span>
              </NavLink>
            </li>
          )
        })}
      </ul>
    </nav>
  )
}
