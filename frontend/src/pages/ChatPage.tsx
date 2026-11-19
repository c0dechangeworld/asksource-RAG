/**
 * 对话页：游客可看的功能页（全站开放，2026-11）——
 * 把登录做成"获取路径"而非"门槛"：未登录进来先看界面与说明，
 * 点发送才弹对话框提示登录（对话框不吞输入，去登录前草稿仍在）。
 *
 * 首页形态参照 ChatGPT：空态为"问候语 → 输入卡片 → 快捷提问胶囊"三段式纵向版式，
 * 整体居中略偏下（问候语在视口上焦点位），输入框为圆角卡片（textarea 自动增高
 * + 右下圆形发送按钮）；点胶囊把示例问题填入草稿并聚焦；
 * 有消息后消息流在上、同款输入卡片提到底部。
 *
 * 问答本体尚未接后端（chunk 服务），登录后发送也只做本地回显占位；
 * 接线后 handleSend 的登录态分支替换为真实请求即可。
 *
 * 视觉居中：侧栏常占位（w-44/w-16）会把 main 区中心线推离视口中心，
 * 外层按侧栏全宽补对称 padding-right，使 mx-auto 参照区中心恰好回到视口中心。
 */
import { useEffect, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent } from 'react'
import { useNavigate, useOutletContext } from 'react-router-dom'
import type { AppLayoutContext } from '@/components/layout/AppLayout'
import { getToken } from '@/lib/auth'

interface Msg {
  role: 'user' | 'assistant'
  text: string
}

/** 登录后的占位回显：与项目"即将上线"占位交互惯例一致，不发假请求 */
const NOT_CONNECTED_REPLY = '问答功能正在接入知识库服务，当前为界面预览，敬请期待。'

/** textarea 自动增高的上限，超过后内部滚动 */
const TEXTAREA_MAX_PX = 160

/** 快捷提问胶囊（对齐 ChatGPT 首页输入框下方的建议按钮排）：点击填入草稿并聚焦 */
const QUICK_PROMPTS: { label: string; prompt: string; icon: React.ReactNode }[] = [
  {
    label: '查找资料',
    prompt: '帮我查找关于……的资料',
    icon: (
      <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round">
        <circle cx="11" cy="11" r="8" />
        <line x1="21" y1="21" x2="16.65" y2="16.65" />
      </svg>
    ),
  },
  {
    label: '总结文档',
    prompt: '总结一下知识库里文档的重点内容',
    icon: (
      <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
        <polyline points="14 2 14 8 20 8" />
        <line x1="8" y1="13" x2="16" y2="13" />
        <line x1="8" y1="17" x2="13" y2="17" />
      </svg>
    ),
  },
  {
    label: '解释概念',
    prompt: '请用通俗的语言解释一下……这个概念',
    icon: (
      <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M9 18h6" />
        <path d="M10 22h4" />
        <path d="M12 2a7 7 0 0 0-4 12.7c.6.5 1 1.4 1 2.3h6c0-.9.4-1.8 1-2.3A7 7 0 0 0 12 2z" />
      </svg>
    ),
  },
  {
    label: '出题测验',
    prompt: '根据知识库内容出几道测验题，并附答案',
    icon: (
      <svg width={14} height={14} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
        <circle cx="12" cy="12" r="10" />
        <path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3" />
        <line x1="12" y1="17" x2="12.01" y2="17" />
      </svg>
    ),
  },
]

export default function ChatPage() {
  const navigate = useNavigate()
  const { collapsed } = useOutletContext<AppLayoutContext>()
  const [messages, setMessages] = useState<Msg[]>([])
  const [draft, setDraft] = useState('')
  // 未登录点发送 → 页内对话框（而非静默跳登录），游客可留下继续浏览
  const [loginPromptOpen, setLoginPromptOpen] = useState(false)
  const taRef = useRef<HTMLTextAreaElement>(null)

  const loggedIn = getToken() !== null

  // 草稿变化后重算高度：先收回 auto 再按内容撑开，封顶后转内部滚动
  useEffect(() => {
    const el = taRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, TEXTAREA_MAX_PX)}px`
  }, [draft])

  function handleSend(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = draft.trim()
    if (!text) return
    if (!loggedIn) {
      // 消息不入本地流：登录后没有接续这段会话的机制，弹提示即可，草稿保留
      setLoginPromptOpen(true)
      return
    }
    setMessages((prev) => [...prev, { role: 'user', text }, { role: 'assistant', text: NOT_CONNECTED_REPLY }])
    setDraft('')
  }

  /** ChatGPT 式交互：Enter 发送，Shift+Enter 换行 */
  function handleKeyDown(event: KeyboardEvent<HTMLTextAreaElement>) {
    if (event.key === 'Enter' && !event.shiftKey) {
      event.preventDefault()
      event.currentTarget.form?.requestSubmit()
    }
  }

  /** 点快捷胶囊：填入示例问题并聚焦，不直接发送（草稿可继续编辑） */
  function handleQuickPrompt(prompt: string) {
    setDraft(prompt)
    requestAnimationFrame(() => {
      const el = taRef.current
      el?.focus()
      el?.setSelectionRange(el.value.length, el.value.length)
    })
  }

  // 输入卡片：空态与消息态复用同一形态，只是摆放位置不同（居中 vs 贴底）
  const composer = (
    <form
      className="w-full rounded-3xl border border-gray-200 bg-white shadow-[0_2px_14px_rgba(0,0,0,0.06)] transition focus-within:border-gray-300"
      onSubmit={handleSend}
    >
      <textarea
        ref={taRef}
        rows={1}
        autoComplete="off"
        value={draft}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder={loggedIn ? '向知识库提问…' : '登录后即可提问…'}
        className="max-h-40 w-full resize-none overflow-y-auto bg-transparent px-5 pb-1 pt-4 text-sm leading-relaxed text-gray-900 placeholder:text-gray-400 focus:outline-none"
      />
      <div className="flex items-center justify-between px-3 pb-2.5">
        {/* 附件(占位)：对齐 ChatGPT 左下角"+"，上传链路未上线先禁用 */}
        <button
          type="button"
          disabled
          title="附件上传（即将上线）"
          className="grid h-8 w-8 place-items-center rounded-full text-gray-500 transition hover:bg-gray-100 disabled:cursor-not-allowed disabled:opacity-50"
        >
          <svg width={18} height={18} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round">
            <line x1="12" y1="5" x2="12" y2="19" />
            <line x1="5" y1="12" x2="19" y2="12" />
          </svg>
        </button>
        <button
          type="submit"
          disabled={!draft.trim()}
          aria-label="发送"
          className="grid h-8 w-8 place-items-center rounded-full bg-gray-900 text-white transition hover:bg-black disabled:cursor-not-allowed disabled:bg-gray-200 disabled:text-gray-400"
        >
          <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round">
            <line x1="12" y1="19" x2="12" y2="5" />
            <polyline points="5 12 12 5 19 12" />
          </svg>
        </button>
      </div>
    </form>
  )

  return (
    <div
      className={`flex min-h-0 flex-1 flex-col transition-[padding] duration-200 ${
        collapsed ? 'pr-16' : 'pr-44'
      }`}
    >
      <div className="mx-auto flex min-h-0 w-full max-w-3xl flex-1 flex-col px-4 pb-4">
        {messages.length === 0 ? (
          /* 空态（参照 ChatGPT 首页三段式）：问候语在上方视觉焦点位，输入卡片在其下，
             再跟一排快捷提问胶囊；pt 使整块中心约落在视口 55% 高度处 */
          <div className="flex min-h-0 flex-1 flex-col items-center justify-center gap-7 pt-[14vh]">
            <h2 className="text-[1.7rem] font-medium text-gray-800">今天想问点什么？</h2>
            {composer}
            <div className="flex flex-wrap items-center justify-center gap-2">
              {QUICK_PROMPTS.map((q) => (
                <button
                  key={q.label}
                  type="button"
                  onClick={() => handleQuickPrompt(q.prompt)}
                  className="flex items-center gap-1.5 rounded-full border border-gray-200 bg-white px-3.5 py-1.5 text-sm text-gray-600 transition hover:bg-gray-50"
                >
                  <span className="text-gray-400">{q.icon}</span>
                  {q.label}
                </button>
              ))}
            </div>
          </div>
        ) : (
          <>
            <div className="min-h-0 flex-1 overflow-y-auto">
              <ul className="flex flex-col gap-3 py-4">
                {messages.map((m, i) => (
                  <li key={i} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                    <span
                      className={`max-w-[85%] rounded-xl px-4 py-2.5 text-sm leading-relaxed ${
                        m.role === 'user'
                          ? 'bg-[#f4f4f4] text-gray-900'
                          : 'border border-gray-200 bg-white text-gray-800'
                      }`}
                    >
                      {m.text}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
            {/* 消息态：同款输入卡片常驻底部 */}
            <div className="shrink-0 pt-3">{composer}</div>
          </>
        )}

        {/* 登录提示对话框：遮罩点击或"继续浏览"关闭，样式对齐 KbFormModal（z-40） */}
        {loginPromptOpen && (
          <div className="fixed inset-0 z-40 flex items-center justify-center p-4">
            <div
              className="absolute inset-0 bg-black/40"
              aria-hidden
              onClick={() => setLoginPromptOpen(false)}
            />
            <div
              role="dialog"
              aria-modal="true"
              aria-labelledby="chat-login-title"
              className="relative w-full max-w-sm rounded-xl bg-white p-6 shadow-xl"
            >
              <h3 id="chat-login-title" className="text-lg font-semibold text-gray-900">
                请先登录
              </h3>
              <p className="mt-2 text-sm text-gray-500">
                对话与你的账号和知识库权限绑定，登录后即可提问。
              </p>
              <div className="mt-5 flex justify-end gap-3">
                <button
                  type="button"
                  onClick={() => setLoginPromptOpen(false)}
                  className="rounded-lg border border-gray-300 bg-white px-4 py-2 text-sm font-medium text-gray-700 transition hover:bg-gray-50"
                >
                  继续浏览
                </button>
                <button
                  type="button"
                  onClick={() => navigate('/login', { state: { from: '/chat' } })}
                  className="rounded-lg bg-gray-900 px-4 py-2 text-sm font-medium text-white transition hover:bg-black active:scale-[.99]"
                >
                  去登录
                </button>
              </div>
            </div>
          </div>
        )}
      </div>
    </div>
  )
}
