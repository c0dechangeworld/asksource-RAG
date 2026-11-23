/**
 * 对话页：登录后与游客都能直接问（2026-11 接后端 chat 接口）。
 *
 * 双轨在同一段代码里只体现为"传什么"：
 * - 登录：带 conversation_id（历史由服务端从库内读，前端上行的 messages 会被忽略），
 *   URL 用服务端自增 id（/chat/123）；
 * - 游客：带 messages（本地最近若干轮），服务端完全无状态，URL 用本机 uuid（/chat/local/{uuid}）。
 *
 * URL 是唯一真相：当前会话从路由参数派生，不持有第二份 currentId，
 * 刷新/前进后退/从 /history 跳进来都自然一致。
 *
 * 思维链（reasoning_content）渲染成气泡内单独的可折叠区：生成中展开、答完自动收起，
 * 用户手动点过就以手动值为准。它与正文分开存、分开落库（登录态一列，游客一个字段），
 * 既为了回看时还在，也为了上行上下文只拼正文——草稿不该被模型当成上一轮的结论。
 *
 * 耗时同样落在气泡底部一行小字：口径是**整轮**，后端从请求进路由就起表（含检索与重试退避），
 * 随 done/error 帧给出并落库。生成中靠本地起表跳秒，答完换成后端的实测定格——两个口径差一个
 * 网络往返，而这个差只存在于跳秒那一段；断开/停止两条路后端递不回来，本地差值是唯一读数。
 *
 * 深度思考（enable_thinking）是**逐轮**开关：摆在输入卡片左下角，生成中禁用——本轮
 * 已经按当前状态发出去了，中途改它不会追得上在飞的那一跳。选择记在 localStorage：
 * 它更像使用习惯而不是本轮内容，但开关值本身仍只影响下一轮。关掉时后端连 reasoning 帧都
 * 不发，上面那个可折叠思考区自然不出现——开关得真能关掉，而不是只换个默认值。
 *
 * 首页形态参照 ChatGPT：空态为"问候语 → 输入卡片 → 快捷提问胶囊"三段式纵向版式；
 * 有消息后消息流在上、同款输入卡片提到底部。居中不再按侧栏宽补 padding——双栏骨架下
 * 各列宽度不是常量，把内容放在 main 的 flex 列里由 mx-auto 相对剩余可视区居中即可。
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import type { FormEvent, KeyboardEvent } from 'react'
import { useNavigate, useParams } from 'react-router-dom'
import { listMessages, pageLabel, sendChat } from '@/lib/chat'
import type { Citation } from '@/lib/chat'
import { chatPath, emitChatChanged } from '@/lib/chatHistory'
import { appendGuestMessages, createGuestConversation, getGuestConversation, pickRecent } from '@/lib/chatLocal'
import { getToken } from '@/lib/auth'
import SourceDrawer from '@/components/chat/SourceDrawer'
import Toast from '@/components/ui/Toast'
import type { ToastTone } from '@/components/ui/Toast'

interface ChatMsg {
  role: 'user' | 'assistant'
  text: string
  /**
   * 思维链原文（思考型模型）：渲染成气泡上方的可折叠思考区。与 text 分开存是硬要求——
   * 只有正文进下一轮上下文，草稿混进去就会变成模型自己的依据
   */
  reasoning?: string
  /** 手动开合值：undefined = 没点过，按"生成中展开、答完收起"走默认值 */
  reasoningOpen?: boolean
  /** 本轮整段耗时（毫秒）：收表后定格的实测值。生成中还没有它，那一行的读数靠本地起表现算 */
  elapsedMs?: number | null
  /** 与正文 [n] 对应的来源；游客只在内存里展示，不落本地存储 */
  citations?: Citation[]
  /** 本轮降级说明（meta.notices）：给这一轮定性，跟着答案一直显示 */
  notices?: string[]
  /** 瞬时进度（status 帧）：只活到下一个正文帧，用来替掉占位文案 */
  progress?: string
  status?: 'ok' | 'failed' | 'interrupted'
}

/** textarea 自动增高的上限，超过后内部滚动 */
const TEXTAREA_MAX_PX = 160
/** 与后端 chat_max_input_chars 同值：前端先给准信，省一次 422 往返 */
const MAX_INPUT_CHARS = 4000
/** 深度思考开关的本地偏好键（与侧栏开合同一局域：偏好存本机，不进会话数据） */
const THINKING_KEY = 'asksource-chat-thinking'

/** 读到上次的选择；没记过就是关（与后端默认值同一口径） */
function readInitialThinking(): boolean {
  if (typeof window === 'undefined') return false
  return localStorage.getItem(THINKING_KEY) === '1'
}

/** 游客会话标题：与服务端口径一致，取首轮问题前 24 字符 */
function titleFrom(question: string): string {
  return question.slice(0, 24)
}

/**
 * 耗时文案：统一按秒取整显示（< 60s 直接给整秒，再长折成分秒），不保留小数。
 * 整秒够了：用户扫一眼比的是量级（几秒还是十几秒），小数那一位没有可比意义。
 */
function formatElapsed(ms: number): string {
  if (ms < 60_000) return `${Math.round(ms / 1000)}s`
  const m = Math.floor(ms / 60_000)
  return `${m}m${Math.round((ms - m * 60_000) / 1000)}s`
}

/** 把 /chat/* 的子路径拆成「来源 + id」：local/xxx 是本机 uuid，纯数字是服务端 id */
function parseSplat(splat: string): { local: boolean; id: string } {
  if (splat.startsWith('local/')) return { local: true, id: splat.slice('local/'.length) }
  return /^\d+$/.test(splat) ? { local: false, id: splat } : { local: false, id: '' }
}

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

/**
 * 按文档归并只为了省掉重复的文档名，**不改变计数**：按钮上的数字始终是引用条数（= 正文里 [n] 的个数）。
 * 同一篇文档供 5 个切片时，用户照样把它们当 5 条来源——它们分属不同章节，依据确实取了 5 处；
 * 改成按文档去重数出的「1」就会把已经做了的事说成没做。
 *
 * 不排序：后端给的 citations 已按融合名次排好（index 就是名次），归并只按首次出现的先后收拢。
 */
function groupByDocument(citations: Citation[]) {
  const groups: { documentId: number; docName: string; entries: Citation[] }[] = []
  const index = new Map<number, number>()
  for (const c of citations) {
    const at = index.get(c.document_id)
    if (at === undefined) {
      index.set(c.document_id, groups.length)
      groups.push({ documentId: c.document_id, docName: c.doc_name, entries: [c] })
    } else {
      groups[at].entries.push(c)
    }
  }
  return groups
}

/**
 * 引用来源：默认只留一枚「N 条来源」胶囊，点开才是逐条溯源。N = citations.length，
 * 与正文里的 [n] 逐个对得上——这两个数不一致时用户第一时间就会发现。
 * 一排 chip 常驻在气泡底部会把正文挤上去，而多数读者只想知道“有没有依据、依据多不多”；
 * 章节路径与页码属于“真要回原文”那一层，该收在按钮后面。
 *
 * 逐条那一层里每一行都是按钮：点下去交给 onPick 开详情抽屉。本组件只负责把来源列出来，
 * 不自己存抽屉状态——多条消息各自展开来源列表时，屏幕上只该有一个抽屉，后点的顶掉先点的。
 *
 * 开合放在组件内部，不像思考区那样提到 ChatMsg：它没有“生成中自动展开、答完自动收起”
 * 的时序规则要守，而气泡在流式追加时不重挂载，所以就地存就够；切会话时天然回到收起。
 */
function CitationSources({ citations, onPick }: { citations: Citation[]; onPick: (c: Citation) => void }) {
  const [open, setOpen] = useState(false)
  const groups = useMemo(() => groupByDocument(citations), [citations])
  // 只有一篇文档时不再顶一行重复的文档名：每条 [n] 后面的章节路径已经是不同的位置
  const named = groups.length > 1
  return (
    <div className="mt-2 border-t border-gray-100 pt-2">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className="flex items-center gap-1.5 rounded-full border border-gray-200 bg-white px-2.5 py-1 text-[11px] text-gray-600 transition hover:bg-gray-50"
      >
        {/* 全站单色化：与思考区同款字符三角做开合指示，不引入图标库 */}
        <span className={`inline-block transition-transform ${open ? 'rotate-90' : ''}`}>▸</span>
        <svg width={12} height={12} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
          <polyline points="14 2 14 8 20 8" />
        </svg>
        {citations.length} 条来源
      </button>
      {open && (
        <ol className="mt-2 flex flex-col gap-2">
          {groups.map((g) => (
            <li key={g.documentId}>
              {named && (
                <p className="truncate text-xs font-medium text-gray-800" title={g.docName}>
                  {g.docName}
                </p>
              )}
              <ul className={named ? 'mt-0.5 flex flex-col gap-0.5' : 'flex flex-col gap-0.5'}>
                {g.entries.map((c) => (
                  <li key={c.index}>
                    <button
                      type="button"
                      onClick={() => onPick(c)}
                      title="查看该来源正文"
                      className="flex w-full items-baseline gap-1.5 rounded-md px-1 py-0.5 text-left text-[11px] text-gray-500 transition hover:bg-gray-50 hover:text-gray-700"
                    >
                      <span className="shrink-0 font-medium text-gray-700">[{c.index}]</span>
                      <span className="min-w-0 flex-1 truncate" title={c.section_path ?? g.docName}>
                        {c.section_path ?? (named ? '正文片段' : g.docName)}
                      </span>
                      {pageLabel(c) && <span className="shrink-0 text-gray-400">{pageLabel(c)}</span>}
                    </button>
                  </li>
                ))}
              </ul>
            </li>
          ))}
        </ol>
      )}
    </div>
  )
}

/**
 * 可折叠思考区：思维链逐帧流进来时默认展开（让用户看见它真在干活，比转圈诚实），
 * 答完自动收起（它是过程而不是结论，不该长期占着屏幕）。
 * live（正在生成的那一条）不限高：高度随内容长，整段消息区自己滚到底就能看到最新的字；
 * 回看时则封顶并内部滚动——几千字的推理不该把后续对话顶出屏。
 *
 * 内容跟正文存在同一条消息里，所以刷新、回看历史时它还在，不会只剩个空壳。
 */
function ReasoningBlock({
  text,
  open,
  live,
  onToggle,
}: {
  text: string
  open: boolean
  live: boolean
  onToggle: () => void
}) {
  return (
    <div className="mb-2 overflow-hidden rounded-md border border-gray-200 bg-gray-50">
      <button
        type="button"
        onClick={onToggle}
        aria-expanded={open}
        className="flex w-full items-center gap-1.5 px-2 py-1.5 text-[11px] text-gray-500 transition hover:bg-gray-100"
      >
        {/* 全站单色化：不引入图标库，用字符三角自己转 90° 当开合指示 */}
        <span className={`inline-block transition-transform ${open ? 'rotate-90' : ''}`}>▸</span>
        思考过程
      </button>
      {open && (
        <p
          className={`whitespace-pre-wrap break-words border-t border-gray-200 px-2 py-1.5 text-[11px] leading-relaxed text-gray-500 ${
            live ? '' : 'max-h-64 overflow-y-auto'
          }`}
        >
          {text}
        </p>
      )}
    </div>
  )
}

export default function ChatPage() {
  const navigate = useNavigate()
  const splat = useParams()['*'] ?? ''
  const { local: isLocal, id } = parseSplat(splat)
  // 本页取数全部依赖登录态，组件生命周期内不跨登录切换（登录后回跳会重挂载），进页时快照即可
  const loggedIn = getToken() !== null
  // 登录态回看登录前保存在本机的会话：只读——它的历史不在服务端上下文里，继续问只会误导
  const readOnlyLocal = loggedIn && isLocal

  const [messages, setMessages] = useState<ChatMsg[]>([])
  const [draft, setDraft] = useState('')
  const [streaming, setStreaming] = useState(false)
  // 深度思考开关（逐轮）：只影响下一次发问，开关值随请求体上行给服务层
  const [deepThink, setDeepThink] = useState<boolean>(readInitialThinking)
  const [loading, setLoading] = useState(false)
  const [toast, setToast] = useState<{ message: string; tone: ToastTone } | null>(null)
  // 当前正被点开的那一条来源：全部消息共用一个抽屉，屏幕上不会出现两层正文
  const [source, setSource] = useState<Citation | null>(null)
  const taRef = useRef<HTMLTextAreaElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const abortRef = useRef<AbortController | null>(null)
  // 在途这一轮的收尾坐标：切会话/点停止/网络错都要把已收文本落到对的地方，
  // 那时 URL 可能已经指向另一个会话，所以不能读上面的 isLocal/id；
  // serverId 记住出发时的会话号，用来判首轮要不要把 URL 接过来
  const turnRef = useRef<{ guestId: string | null; serverId: string } | null>(null)
  // meta 帧带回来的服务端会话号：首轮中途停止时也要靠它把 URL 补上
  const serverConvRef = useRef<number | null>(null)
  const collectedRef = useRef('')
  // 在途这一轮的思维链：与 collectedRef 同构，逐帧累加，中断/失败时已产出的那部分同样要落库
  const reasoningRef = useRef('')
  // 本轮起表时刻（本地时钟）：后端的数优先，但断开/停止那两条路它递不过来，
  // 手上这个差值是唯一的读数
  const startedAtRef = useRef<number | null>(null)
  // 生成中的跳秒靠它驱动：只为了逼一次重渲染，值本身不进任何表达式
  const [, setTick] = useState(0)
  // 自己发起的导航不该触发重拉：首轮把 URL 从 /chat 换成 /chat/123 时，内容刚生成完就在手上
  const selfNavRef = useRef(false)

  // 草稿变化后重算高度：先收回 auto 再按内容撑开，封顶后转内部滚动
  useEffect(() => {
    const el = taRef.current
    if (!el) return
    el.style.height = 'auto'
    el.style.height = `${Math.min(el.scrollHeight, TEXTAREA_MAX_PX)}px`
  }, [draft])

  // 新内容与流式增量都把消息区滚到底；整段回看也落在最新一轮（与 ChatGPT 一致）
  useEffect(() => {
    const el = scrollRef.current
    if (el) el.scrollTop = el.scrollHeight
  }, [messages])

  // 生成中每 100ms 重渲染一次，让气泡底部那个数跳动；答完（streaming 落 false）就拆掉定时器
  useEffect(() => {
    if (!streaming) return
    const id = setInterval(() => setTick((t) => t + 1), 100)
    return () => clearInterval(id)
  }, [streaming])

  /** 取走并清零本轮耗时：三条出路（done/error/断开）都要收表，不能把上一轮的读数漏给下一轮 */
  function takeElapsed(): number | undefined {
    const at = startedAtRef.current
    startedAtRef.current = null
    return at === null ? undefined : Date.now() - at
  }

  /** 覆盖最后一个助手气泡；dropIfEmpty 用在"一个 token 都没收到就失败"时把空气泡收掉 */
  function patchLast(patch: Partial<ChatMsg>, dropIfEmpty = false) {
    setMessages((prev) => {
      const lastIdx = prev.length - 1
      const last = prev[lastIdx]
      if (!last || last.role !== 'assistant') return prev
      const merged: ChatMsg = { ...last, ...patch }
      // 正文和思维链都空才算空气泡：只有思考内容的失败轮次留着，用户看得到它想过
      if (dropIfEmpty && !merged.text && !merged.reasoning) return prev.slice(0, lastIdx)
      const next = [...prev]
      next[lastIdx] = merged
      return next
    })
  }

  /** 按下标改写：折叠开关可以点在任意一轮上，不只最后一条 */
  function patchAt(index: number, patch: Partial<ChatMsg>) {
    setMessages((prev) => prev.map((m, i) => (i === index ? { ...m, ...patch } : m)))
  }

  /**
   * 首轮拿到的服务端会话号必须接回 URL：不然会话已在库里，地址栏却还停在 /chat，
   * 下一次发问又开一条，前一条就成了列表里点不回去的孤儿。
   * 只在号真的变了时才换（后续轮不白送一次 replace）。
   */
  function adoptServerConversation(cid: number | null | undefined, fromId: string) {
    if (!loggedIn || !cid || String(cid) === fromId) return
    selfNavRef.current = true
    navigate(chatPath(String(cid)), { replace: true })
  }

  /**
   * 停止生成 / 切会话共用的收尾：已付过账的 token 不能凭空消失——
   * 登录态由服务端把部分正文落成 interrupted 行，游客态由这里落 localStorage。
   */
  function abandonTurn(persistOnly: boolean) {
    const turn = turnRef.current
    turnRef.current = null
    const text = collectedRef.current
    const reasoning = reasoningRef.current
    // 断开/停止这两条路后端算的耗时递不到这里（SSE 已经被掐了），本地差值是唯一的读数
    const elapsedMs = takeElapsed()
    collectedRef.current = ''
    reasoningRef.current = ''
    if (persistOnly) setMessages([]) // 马上要被新会话覆盖，先清空免得旧内容闪在新会话里
    else patchLast({ text, reasoning, status: 'interrupted', progress: '', elapsedMs }, true)
    if (turn?.guestId && (text || reasoning)) {
      try {
        appendGuestMessages(turn.guestId, [{ role: 'assistant', content: text, reasoning, elapsedMs }])
      } catch (err) {
        setToast({ message: err instanceof Error ? err.message : '本地保存失败', tone: 'error' })
      }
      emitChatChanged()
    }
    // 登录态只要开了这一轮，库里就至少有本轮问题行（finalize 连零正文的 failed 行也落），列表必须重拉
    if (loggedIn) emitChatChanged()
    // 首轮就被停止：服务端会话已经建出来了，把 URL 接过来。切会话（persistOnly）时不抢导航权——
    // 那一刻用户已经明说了他要去别处。
    if (!persistOnly) adoptServerConversation(serverConvRef.current, turn?.serverId ?? '')
    setStreaming(false)
  }

  // URL 上的会话变化 = 换一轮阅读：先掐掉在途生成，再按来源回看历史
  useEffect(() => {
    if (selfNavRef.current) {
      selfNavRef.current = false
      return
    }
    abortRef.current?.abort()
    abortRef.current = null
    if (turnRef.current) abandonTurn(true)
    // 换会话就把上一会话点开的来源关掉：那块正文不属于眼前的阅读现场，挂在陌生内容右侧只会误导
    setSource(null)
    const target = parseSplat(splat)
    if (!target.id) {
      setMessages([])
      return
    }
    setLoading(true)
    void (async () => {
      try {
        if (target.local) {
          const conv = getGuestConversation(target.id)
          setMessages(
            conv
              ? conv.messages.map((m) => ({
                  role: m.role,
                  text: m.content,
                  reasoning: m.reasoning,
                  elapsedMs: m.elapsedMs,
                }))
              : [],
          )
        } else {
          const rows = await listMessages(Number(target.id))
          setMessages(
            rows.map((r) => ({
              role: r.role,
              text: r.content,
              reasoning: r.reasoning ?? undefined,
              // 后端没记过的历史行保留 undefined：靠不渲染把"没测"与"测出 0ms"分开
              elapsedMs: r.elapsed_ms ?? undefined,
              citations: r.citations?.length ? r.citations : undefined,
              status: r.status,
            })),
          )
        }
      } catch (err) {
        setToast({ message: err instanceof Error ? err.message : '加载历史失败', tone: 'error' })
        setMessages([])
      } finally {
        setLoading(false)
      }
    })()
    // 只以 splat 为依赖：isLocal/id 都由它派生，其余读的都是 ref 与 setter
  }, [splat])

  function handleSend(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const text = draft.trim()
    if (!text || streaming || readOnlyLocal) return
    if (text.length > MAX_INPUT_CHARS) {
      setToast({ message: `单次提问不超过 ${MAX_INPUT_CHARS} 字`, tone: 'error' })
      return
    }

    // 游客的历史要在追加本轮之前取：上下文不含本轮问题
    const history = pickRecent(messages.map((m) => ({ role: m.role, content: m.text })))
    let guestId: string | null = null
    if (!loggedIn) {
      try {
        // 新会话此刻才建：只建不写就等于制造一条没人回看的空行
        guestId = isLocal ? id : createGuestConversation(titleFrom(text)).id
        if (!isLocal) {
          selfNavRef.current = true
          navigate(chatPath(guestId), { replace: true })
        }
        appendGuestMessages(guestId, [{ role: 'user', content: text }])
      } catch (err) {
        setToast({ message: err instanceof Error ? err.message : '本地保存失败', tone: 'error' })
        return
      }
    }

    setMessages((prev) => [...prev, { role: 'user', text }, { role: 'assistant', text: '' }])
    setDraft('')
    setStreaming(true)
    startedAtRef.current = Date.now()
    collectedRef.current = ''
    reasoningRef.current = ''
    serverConvRef.current = null
    turnRef.current = { guestId, serverId: id }

    const controller = sendChat(
      loggedIn
        ? // 登录态只报会话号，历史由服务端读：前端能写的历史等于能伪造的历史
          { content: text, conversationId: /^\d+$/.test(id) ? Number(id) : null, enableThinking: deepThink }
        : { content: text, messages: history, enableThinking: deepThink },
      {
        onMeta: (meta) => {
          serverConvRef.current = meta.conversation_id
          patchLast({
            citations: meta.citations.length ? meta.citations : undefined,
            notices: meta.notices?.length ? meta.notices : undefined,
          })
        },
        onDelta: (chunk) => {
          collectedRef.current += chunk
          // 正文一到就把进度顶掉：留着会变成"早就答完了还在思考中"
          patchLast({ text: collectedRef.current, progress: '' })
        },
        onReasoning: (chunk) => {
          // 思维链与正文各走各的 ref：落库时要能分清哪段是草稿、哪段是结论
          reasoningRef.current += chunk
          patchLast({ reasoning: reasoningRef.current })
        },
        onStatus: (text) => {
          // 重试是从头再想一遍：上一跳那份没写完的草稿得跟着丢，否则思考区里
          // 会拼出两段不相干的推理（服务层也是这么处理 turn.reasoning 的）
          reasoningRef.current = ''
          patchLast({ progress: text, reasoning: '' })
        },
        onDone: (done) => {
          const turn = turnRef.current
          turnRef.current = null
          abortRef.current = null
          const text = collectedRef.current
          const reasoning = reasoningRef.current
          // 以后端那一轮的实测为准（它含检索与重试退避）；本地差值只在帧里没带时兜底，
          // 但无论用哪个都要收表，免得下一轮读到上一轮的起表时刻
          const local = takeElapsed()
          const elapsedMs = done.elapsed_ms ?? local
          collectedRef.current = ''
          reasoningRef.current = ''
          setStreaming(false)
          // 折叠区靠 streaming 翻回默认值自动收起：这里刻意不写 reasoningOpen，
          // 用户手动开合过的轮次才留得住
          patchLast({ text, reasoning, status: 'ok', progress: '', elapsedMs }, true)
          if (!loggedIn && turn?.guestId) {
            try {
              appendGuestMessages(turn.guestId, [{ role: 'assistant', content: text, reasoning, elapsedMs }])
            } catch (err) {
              setToast({ message: err instanceof Error ? err.message : '本地保存失败', tone: 'error' })
            }
          }
          // 首轮拿到服务端会话号后换 URL：与游客那条 lazy 创建同理，只在真的产生变化时换
          adoptServerConversation(done.conversation_id, turn?.serverId ?? '')
          emitChatChanged()
        },
        onError: (detail, errElapsedMs) => {
          const turn = turnRef.current
          turnRef.current = null
          abortRef.current = null
          const text = collectedRef.current
          const reasoning = reasoningRef.current
          const local = takeElapsed()
          const elapsedMs = errElapsedMs ?? local
          collectedRef.current = ''
          reasoningRef.current = ''
          setStreaming(false)
          patchLast({ text, reasoning, status: 'failed', progress: '', elapsedMs }, true)
          if (!loggedIn && turn?.guestId && (text || reasoning)) {
            try {
              appendGuestMessages(turn.guestId, [{ role: 'assistant', content: text, reasoning, elapsedMs }])
            } catch {
              // 已经失败了，本地也存不下就不再叠一条提示
            }
          }
          if (loggedIn) emitChatChanged() // 服务端已把这一轮落成 failed 行（哪怕一个 token 也没出）
          // 失败也可能发生在会话已建出来之后（如首轮 LLM 那一跳挂），同样不能把会话号丢了
          adoptServerConversation(serverConvRef.current, turn?.serverId ?? '')
          setToast({ message: detail, tone: 'error' })
        },
      },
    )
    abortRef.current = controller
  }

  function handleStop() {
    abortRef.current?.abort()
    abortRef.current = null
    abandonTurn(false)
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

  /**
   * 切换深度思考并落盘。写在 setX 之后而不是 updater 函数里：
   * 那个函数要纯粹（StrictMode 下会被跑两遍），而记偏好是一次性的副作用
   */
  function toggleThinking() {
    const next = !deepThink
    setDeepThink(next)
    localStorage.setItem(THINKING_KEY, next ? '1' : '0')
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
        placeholder={
          readOnlyLocal
            ? '本机保存的登录前对话，仅供回看'
            : loggedIn
              ? '向知识库提问…'
              : '向知识库提问…（公开知识库）'
        }
        readOnly={readOnlyLocal}
        className="max-h-40 w-full resize-none overflow-y-auto bg-transparent px-5 pb-1 pt-4 text-sm leading-relaxed text-gray-900 placeholder:text-gray-400 focus:outline-none"
      />
      <div className="flex items-center justify-between px-3 pb-2.5">
        <div className="flex items-center gap-2">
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
          {/* 深度思考开关：生成中禁用——本轮已经按当前状态发出去了，中途改它追不上在飞的那一跳 */}
          <button
            type="button"
            onClick={toggleThinking}
            disabled={streaming}
            aria-pressed={deepThink}
            title={
              streaming
                ? '生成中不能改动本轮的开关'
                : deepThink
                  ? '已开启深度思考：模型先推理再作答，会更慢（点一下关掉）'
                  : '开启深度思考：模型先推理再作答，会更慢'
            }
            className={`flex items-center gap-1 rounded-full border px-2.5 py-1 text-xs transition disabled:cursor-not-allowed disabled:opacity-50 ${
              deepThink
                ? 'border-gray-900 bg-gray-900 text-white'
                : 'border-gray-200 bg-white text-gray-600 hover:bg-gray-50'
            }`}
          >
            <svg width={13} height={13} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
              <path d="M11 3l1.8 4.2L17 9l-4.2 1.8L11 15l-1.8-4.2L5 9l4.2-1.8z" />
              <path d="M18 14l.9 2.1L21 17l-2.1.9L18 20l-.9-2.1L15 17l2.1-.9z" />
            </svg>
            深度思考
          </button>
        </div>
        {streaming ? (
          <button
            type="button"
            onClick={handleStop}
            aria-label="停止生成"
            title="停止生成"
            className="grid h-8 w-8 place-items-center rounded-full bg-gray-900 text-white transition hover:bg-black active:scale-[.96]"
          >
            <span className="h-3 w-3 rounded-[3px] bg-white" />
          </button>
        ) : (
          <button
            type="submit"
            disabled={!draft.trim() || readOnlyLocal}
            aria-label="发送"
            className="grid h-8 w-8 place-items-center rounded-full bg-gray-900 text-white transition hover:bg-black disabled:cursor-not-allowed disabled:bg-gray-200 disabled:text-gray-400"
          >
            <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2.2} strokeLinecap="round" strokeLinejoin="round">
              <line x1="12" y1="19" x2="12" y2="5" />
              <polyline points="5 12 12 5 19 12" />
            </svg>
          </button>
        )}
      </div>
    </form>
  )

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className="mx-auto flex min-h-0 w-full max-w-3xl flex-1 flex-col px-4 pb-4">
        {loading && messages.length === 0 ? (
          <div className="flex min-h-0 flex-1 items-center justify-center text-sm text-gray-400">加载中…</div>
        ) : messages.length === 0 ? (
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
            <div ref={scrollRef} className="min-h-0 flex-1 overflow-y-auto">
              <ul className="flex flex-col gap-3 py-4">
                {messages.map((m, i) => {
                  // 默认展开只看"正在生成的最后一条"：答完（streaming 落 false）就收起；
                  // 用户点过就以手动值为准，不再被流状态覆盖
                  const live = streaming && i === messages.length - 1
                  const reasoningOpen = m.reasoningOpen ?? live
                  // 生成中的读数只能现算：后端要收尾才给 elapsed_ms，此刻手上只有起表时刻。
                  // 读 ref 不改动任何状态，跳动靠上面那个 interval 逼出来的重渲染
                  const liveElapsedMs =
                    live && startedAtRef.current !== null ? Date.now() - startedAtRef.current : null
                  const shownMs = m.elapsedMs ?? liveElapsedMs
                  // 状态说明与耗时挤在同一行小字里：各占一行会把气泡底部撑得比正文还长
                  const foot: string[] = []
                  if (m.status && m.status !== 'ok') {
                    foot.push(m.status === 'interrupted' ? '已停止生成' : '生成未完成')
                  }
                  if (shownMs != null) foot.push(`耗时 ${formatElapsed(shownMs)}`)
                  return (
                    <li key={i} className={`flex ${m.role === 'user' ? 'justify-end' : 'justify-start'}`}>
                      <div
                        className={`max-w-[85%] rounded-xl px-4 py-2.5 text-sm leading-relaxed ${
                          m.role === 'user'
                            ? 'bg-[#f4f4f4] text-gray-900'
                            : 'border border-gray-200 bg-white text-gray-800'
                        }`}
                      >
                        {m.reasoning && (
                          <ReasoningBlock
                            text={m.reasoning}
                            open={reasoningOpen}
                            live={live}
                            onToggle={() => patchAt(i, { reasoningOpen: !reasoningOpen })}
                          />
                        )}
                        {m.text ? (
                          <span className="whitespace-pre-wrap break-words">{m.text}</span>
                        ) : m.role === 'assistant' && streaming ? (
                          /* 占位行：有进度（目前只有重试退避）就念进度，没有才用通用文案。
                             思考区已在这行上方实时展开，所以它只标记"正文还没来"，
                             不承担解释在忙什么 */
                          <span className="inline-flex items-center gap-1.5 text-gray-400">
                            <span className="h-1.5 w-1.5 animate-ping rounded-full bg-gray-400" />
                            {m.progress || '正在检索并思考…'}
                          </span>
                        ) : null}
                        {m.notices && m.notices.length > 0 && (
                          /* 降级说明挂在气泡里而不是 toast：toast 会自己消失，而"这一轮没有
                             库内依据"必须跟答案一样长寿，否则用户回头读这段时又被蒙在鼓里 */
                          <ul className="mt-2 rounded-md bg-amber-50 px-2 py-1.5 text-[11px] leading-relaxed text-amber-700">
                            {m.notices.map((notice) => (
                              <li key={notice}>{notice}</li>
                            ))}
                          </ul>
                        )}
                        {m.citations && m.citations.length > 0 && (
                          <CitationSources citations={m.citations} onPick={setSource} />
                        )}
                        {foot.length > 0 && (
                          <p className="mt-1.5 text-[11px] text-gray-400">{foot.join(' · ')}</p>
                        )}
                      </div>
                    </li>
                  )
                })}
              </ul>
            </div>
            {readOnlyLocal && (
              <div className="mb-2 rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700">
                这是登录前保存在本机的对话，历史不在服务端，只能回看。
                <button
                  type="button"
                  onClick={() => navigate('/chat')}
                  className="ml-1 font-medium underline underline-offset-2"
                >
                  开一个新对话
                </button>
                继续提问。
              </div>
            )}
            {/* 消息态：同款输入卡片常驻底部 */}
            <div className="shrink-0 pt-3">{composer}</div>
          </>
        )}
      </div>

      {toast && <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />}
      <SourceDrawer citation={source} onClose={() => setSource(null)} />
    </div>
  )
}
