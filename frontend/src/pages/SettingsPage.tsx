/**
 * 设置页：ChatGPT 设置面板风格——左纵向 tab（图标 + 文案，选中浅灰圆角底）+ 右单分区内容区，
 * tab 点击切换（非锚点滚动）；内容不堆卡片，平面白面 + 细分割线分行，状态/操作左右分置。
 * 外层应用侧栏（AppLayout）保持不变；本页自身导航仅 md+ 显示，窄屏回退为内容区顶部的横向 tab 条
 * （tab 形态必须保证移动端仍有切换入口，不能像锚点那样隐藏导航）。
 *
 * 可见性与权限边界：
 * - AI 服务配置区块与对应 tab 仅超管可见，判定用实时 /me（不靠登录快照，旧令牌也能校准）；
 *   真正的门禁在后端接口（非超管 GET/PUT 一律 403），这里只是展示裁剪。
 * - 配置域统一（2026-11）：嵌入/LLM/重排序各域同构，都是"API 地址 + Key + 模型"的命名端点清单，
 *   可存多条、同时只选用一条；旧的 per-provider Key 卡片随后端注册表一起退役。
 * - Key 回显永远 masked，明文只在提交时单向过界一次；后端先实发连通性校验
 *   （嵌入域还实测维度），通过才加密落库——前端的"成功"因此是真实可用，不是"写进去了"。
 *
 * 反馈约定：保存成功用表单内联反馈（绿色一行），失败才用全局 Toast——
 * 成功是局部状态变化，长在发生处；失败需要打断注意力。
 */
import { useCallback, useEffect, useState, type ReactNode } from 'react'
import Toast from '@/components/ui/Toast'
import { fetchCurrentUser } from '@/lib/auth'
import {
  createEndpoint,
  deleteEndpoint,
  listEndpoints,
  setActiveEndpoint,
  updateEndpoint,
  type EndpointDomain,
  type ServiceEndpoint,
} from '@/lib/system'

/** ISO 时间 → 本地可读（沿用列表页短格式） */
function formatDate(iso: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return '—'
  return `${d.toLocaleDateString()} ${d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
}

type ToastState = { message: string; tone: 'success' | 'error' } | null

/** 端点表单四字段（create 的 label/base_url/api_key 必填，model 选填；edit 的 api_key 空串=沿用旧 key） */
interface EndpointForm {
  label: string
  base_url: string
  model: string
  api_key: string
}

const EMPTY_FORM: EndpointForm = { label: '', base_url: '', model: '', api_key: '' }

/** 区块元信息：tab 导航与内容区共用同一份清单，避免两处漂移 */
interface SectionMeta {
  id: string
  label: string
  title: string
  desc: string
  icon: ReactNode
  superOnly?: boolean
}

const SECTIONS: SectionMeta[] = [
  {
    id: 'profile',
    label: '个人资料',
    title: '个人资料',
    desc: '昵称、联系方式与头像设置建设中。',
    icon: (
      <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
        <path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2" />
        <circle cx="12" cy="7" r="4" />
      </svg>
    ),
  },
  {
    id: 'security',
    label: '密码与安全',
    title: '密码与安全',
    desc: '修改密码与会话管理建设中。',
    icon: (
      <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round" strokeLinejoin="round">
        <rect x="3" y="11" width="18" height="11" rx="2" />
        <path d="M7 11V7a5 5 0 0 1 10 0v4" />
      </svg>
    ),
  },
  {
    id: 'ai',
    label: 'AI 服务配置',
    title: 'AI 服务配置',
    desc: '登记嵌入、大模型、重排序与视觉模型的端点（API 地址 + Key，模型名选填）。可保存多条，同时只选用一条；保存前实发连通性校验，通过才加密入库，回显仅为掩码。',
    superOnly: true,
    icon: (
      <svg width={16} height={16} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round">
        <line x1="4" y1="21" x2="4" y2="14" />
        <line x1="4" y1="10" x2="4" y2="3" />
        <line x1="12" y1="21" x2="12" y2="12" />
        <line x1="12" y1="8" x2="12" y2="3" />
        <line x1="20" y1="21" x2="20" y2="16" />
        <line x1="20" y1="12" x2="20" y2="3" />
        <line x1="1" y1="14" x2="7" y2="14" />
        <line x1="9" y1="8" x2="15" y2="8" />
        <line x1="17" y1="16" x2="23" y2="16" />
      </svg>
    ),
  },
]

export default function SettingsPage() {
  // null=未知(加载中)，false=普通用户，true=超管
  const [isSuper, setIsSuper] = useState<boolean | null>(null)
  const [active, setActive] = useState('profile')
  const [toast, setToast] = useState<ToastState>(null)

  useEffect(() => {
    let alive = true
    fetchCurrentUser()
      .then((me) => alive && setIsSuper(me.is_superuser))
      .catch(() => alive && setIsSuper(false))
    return () => {
      alive = false
    }
  }, [])

  const visibleSections = SECTIONS.filter((s) => !s.superOnly || isSuper === true)
  // 当前 tab 的区块；未命中（如非超管停在 ai 后被裁剪）回落首个，保证内容区永远有落点
  const current = visibleSections.find((s) => s.id === active) ?? visibleSections[0]

  return (
    /* 居中取中档：max-w-5xl 比最初的两栏窄容器明显靠左，又不像完全贴边那样顶着应用侧栏；
       右内容列另行限宽保持阅读行距 */
    <div className="mx-auto w-full max-w-5xl p-6">
      <header className="mb-8">
        <h2 className="text-2xl font-semibold text-gray-900">设置</h2>
      </header>

      <div className="flex gap-10">
        {/* 左 tab 导航：ChatGPT 设置面板式，图标 + 文案，选中浅灰圆角底；仅桌面显示 */}
        {isSuper !== null && (
          <nav className="sticky top-6 hidden h-fit w-44 shrink-0 md:block">
            <ul className="flex flex-col gap-1">
              {visibleSections.map((s) => (
                <li key={s.id}>
                  <button
                    type="button"
                    onClick={() => setActive(s.id)}
                    className={`flex w-full items-center gap-2.5 rounded-lg px-3 py-2 text-sm transition ${
                      current?.id === s.id
                        ? 'bg-gray-200/70 font-medium text-gray-900'
                        : 'text-gray-700 hover:bg-gray-100'
                    }`}
                  >
                    <span className={current?.id === s.id ? 'text-gray-900' : 'text-gray-500'}>{s.icon}</span>
                    {s.label}
                  </button>
                </li>
              ))}
            </ul>
          </nav>
        )}

        <div className="min-w-0 max-w-3xl flex-1">
          {/* 窄屏兜底：横向分段 tab（导航被隐藏时切换入口不能跟着消失） */}
          {isSuper !== null && visibleSections.length > 1 && (
            <div className="mb-6 flex gap-1 overflow-x-auto rounded-lg bg-gray-100 p-1 md:hidden">
              {visibleSections.map((s) => (
                <button
                  key={s.id}
                  type="button"
                  onClick={() => setActive(s.id)}
                  className={`shrink-0 rounded-md px-3 py-1.5 text-sm transition ${
                    current?.id === s.id
                      ? 'bg-white font-medium text-gray-900 shadow-sm'
                      : 'text-gray-600 hover:text-gray-900'
                  }`}
                >
                  {s.label}
                </button>
              ))}
            </div>
          )}

          {isSuper === null && <p className="text-sm text-gray-500">加载中…</p>}

          {isSuper !== null && current && (
            current.id === 'ai' ? (
              <AiSection key={current.id} meta={current} onToast={setToast} />
            ) : (
              <PlaceholderSection key={current.id} meta={current} />
            )
          )}
        </div>
      </div>

      {toast && <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />}
    </div>
  )
}

// ==================== 分区壳 ====================
/** ChatGPT 式平面分区：大标题 + 灰阶说明，不再包 border/阴影卡片 */
function SectionShell({ meta, children }: { meta: SectionMeta; children?: ReactNode }) {
  return (
    <section>
      <h3 className="text-lg font-semibold text-gray-900">{meta.title}</h3>
      <p className="mt-1 text-sm text-gray-500">{meta.desc}</p>
      {children && <div className="mt-4">{children}</div>}
    </section>
  )
}

/** 建设中占位分区（个人资料/密码与安全）：一行状态 + 右置徽标，对齐 ChatGPT 的设置行形态 */
function PlaceholderSection({ meta }: { meta: SectionMeta }) {
  return (
    <SectionShell meta={meta}>
      <div className="flex items-center justify-between border-t border-gray-100 py-4">
        <span className="text-sm text-gray-700">该模块正在建设中，上线后在此直接配置。</span>
        <span className="inline-flex items-center gap-1.5 rounded-full bg-gray-100 px-3 py-1 text-xs font-medium text-gray-700">
          <span className="h-1.5 w-1.5 rounded-full bg-gray-500" />
          建设中
        </span>
      </div>
    </SectionShell>
  )
}

// ==================== AI 服务配置分区 ====================
/** 四域顺序排布：底座同构，差异只在文案与嵌入域行内的实测维度徽章（由数据 dim 字段驱动） */
function AiSection({ meta, onToast }: { meta: SectionMeta; onToast: (t: ToastState) => void }) {
  return (
    <SectionShell meta={meta}>
      <div className="border-b border-gray-100 pb-5">
        <h4 className="text-sm font-semibold text-gray-800">嵌入服务（向量化）</h4>
        <p className="mt-1 text-xs text-gray-500">
          文档摄取时向量化用选用端点；新建知识库会固化当时选用端点的模型与实测维度，
          之后切换端点不会改动老库（维度不符会被摄取拦截）。
        </p>
        <EndpointManager domain="embedding" onToast={onToast} modelPlaceholder="如 BAAI/bge-m3" />
      </div>
      <div className="border-b border-gray-100 py-5">
        <h4 className="text-sm font-semibold text-gray-800">大模型服务（LLM）</h4>
        <p className="mt-1 text-xs text-gray-500">问答生成用选用端点，需 OpenAI 兼容 chat 接口。</p>
        <EndpointManager domain="llm" onToast={onToast} modelPlaceholder="如 deepseek-ai/DeepSeek-V3" />
      </div>
      <div className="border-b border-gray-100 py-5">
        <h4 className="text-sm font-semibold text-gray-800">重排序模型（Rerank）</h4>
        <p className="mt-1 text-xs text-gray-500">
          检索结果精排用选用端点，需 OpenAI 兼容 rerank 接口；
          检索链路尚未接入重排，登记后先备好，接线时直接生效。
        </p>
        <EndpointManager domain="rerank" onToast={onToast} modelPlaceholder="如 BAAI/bge-reranker-v2-m3" />
      </div>
      <div className="py-5">
        <h4 className="text-sm font-semibold text-gray-800">视觉模型（VLM）</h4>
        <p className="mt-1 text-xs text-gray-500">
          PDF 扫描页转写与内容图结构化用选用端点，需 OpenAI 兼容、支持图片输入的 chat 接口
          （保存时实发一张测试图验证）；摄取视觉链路尚未装配，登记后先备好，接线时直接生效。
        </p>
        <EndpointManager domain="vlm" onToast={onToast} modelPlaceholder="如 Qwen/Qwen3-VL-8B-Instruct" />
      </div>
    </SectionShell>
  )
}

// ==================== 通用端点管理器（三域共用） ====================
/**
 * 清单 + 就地表单：保存动作全部经后端实发校验（嵌入域走 embeddings 并实测维度，
 * LLM 域走 chat，重排序域走 rerank），通过才落库——因此这里的"成功"意味着端点真能用，不只是"写进去了"。
 * 失败走 Toast（后端 detail），成功走内联一行，与全页反馈约定一致。
 * 形态对齐 ChatGPT 设置里的列表：一个圆角容器圈住所有行，行间细分割线，操作右置。
 */
function EndpointManager({
  domain,
  onToast,
  modelPlaceholder,
}: {
  domain: EndpointDomain
  onToast: (t: ToastState) => void
  modelPlaceholder: string
}) {
  const [endpoints, setEndpoints] = useState<ServiceEndpoint[]>([])
  const [loading, setLoading] = useState(true)
  // null=表单收起；'create'=新增；其余=正在编辑的端点 id
  const [formMode, setFormMode] = useState<'create' | string | null>(null)
  const [form, setForm] = useState<EndpointForm>(EMPTY_FORM)
  const [submitting, setSubmitting] = useState(false)
  const [savedMsg, setSavedMsg] = useState<string | null>(null)

  const reload = useCallback(async () => {
    setLoading(true)
    try {
      setEndpoints(await listEndpoints(domain))
    } catch (err) {
      onToast({ message: err instanceof Error ? err.message : '端点列表加载失败', tone: 'error' })
    } finally {
      setLoading(false)
    }
  }, [domain, onToast])

  useEffect(() => {
    void reload()
  }, [reload])

  function openCreate() {
    setForm(EMPTY_FORM)
    setFormMode('create')
    setSavedMsg(null)
  }

  function openEdit(ep: ServiceEndpoint) {
    // key 不回显明文也不搬旧值：置空即"沿用"，提示语已说明
    setForm({ label: ep.label, base_url: ep.base_url, model: ep.model, api_key: '' })
    setFormMode(ep.id)
    setSavedMsg(null)
  }

  async function handleSubmit() {
    const key = form.api_key.trim()
    if (formMode === 'create' && key.length < 8) {
      setSavedMsg(null)
      onToast({ message: 'API Key 过短，疑似粘贴不完整', tone: 'error' })
      return
    }
    setSubmitting(true)
    try {
      if (formMode === 'create') {
        await createEndpoint(domain, { ...form, api_key: key })
        setSavedMsg('已添加并通过连通性校验')
      } else if (formMode) {
        await updateEndpoint(domain, formMode, { ...form, api_key: key || undefined })
        setSavedMsg('已更新并通过连通性校验')
      }
      setFormMode(null)
      await reload()
    } catch (err) {
      // 校验不过后端不落库不改库，列表原样，错误 detail 直接透出
      onToast({ message: err instanceof Error ? err.message : '保存失败', tone: 'error' })
    } finally {
      setSubmitting(false)
    }
  }

  async function handleDelete(ep: ServiceEndpoint) {
    if (!window.confirm(`确定删除端点「${ep.label}」？`)) return
    try {
      await deleteEndpoint(domain, ep.id)
      if (formMode === ep.id) setFormMode(null)
      setSavedMsg('已删除')
      await reload()
    } catch (err) {
      onToast({ message: err instanceof Error ? err.message : '删除失败', tone: 'error' })
    }
  }

  async function handleActivate(ep: ServiceEndpoint) {
    try {
      await setActiveEndpoint(domain, ep.id)
      setSavedMsg(`已选用「${ep.label}」`) // 先置后 reload，异步不互认
      await reload()
    } catch (err) {
      onToast({ message: err instanceof Error ? err.message : '切换选用端点失败', tone: 'error' })
    }
  }

  const field = (label: string, key: keyof EndpointForm, opts: { type?: string; placeholder?: string; mono?: boolean; hint?: string } = {}) => (
    <div className="sm:flex-1">
      <label className="text-xs text-gray-600">{label}</label>
      <input
        type={opts.type ?? 'text'}
        autoComplete="off"
        value={form[key]}
        onChange={(e) => setForm((f) => ({ ...f, [key]: e.target.value }))}
        placeholder={opts.placeholder}
        className={`mt-1 w-full rounded-lg border border-gray-300 bg-white px-3 py-2 text-sm focus:border-gray-400 focus:outline-none ${opts.mono ? 'font-mono' : ''}`}
      />
      {opts.hint && <p className="mt-1 text-xs text-gray-400">{opts.hint}</p>}
    </div>
  )

  return (
    <div className="mt-3">
      <div className="flex items-center justify-between">
        <span className="text-xs text-gray-400">{loading ? '加载中…' : `共 ${endpoints.length} 条`}</span>
        {formMode === null && (
          <button
            type="button"
            onClick={openCreate}
            className="rounded-full border border-gray-300 px-3.5 py-1.5 text-xs font-medium text-gray-800 transition hover:bg-gray-100"
          >
            + 添加端点
          </button>
        )}
      </div>

      {!loading && endpoints.length === 0 && formMode !== 'create' && (
        <p className="mt-3 rounded-xl bg-gray-50 px-4 py-8 text-center text-sm text-gray-400">
          尚未登记端点，点击「添加端点」开始配置
        </p>
      )}

      {/* 一个圆角容器圈住所有行：行间细分割线，编辑表单作为容器内的灰底行出现 */}
      <div className="mt-3 overflow-hidden rounded-xl border border-gray-200 bg-white">
        <ul className="flex flex-col divide-y divide-gray-100">
          {endpoints.map((ep) => (
            <li key={ep.id} className="px-5 py-4 transition hover:bg-gray-50/60">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex min-w-0 items-center gap-2">
                  <span className="truncate text-sm font-medium text-gray-900">{ep.label}</span>
                  {ep.is_default && (
                    <span className="inline-flex shrink-0 items-center gap-1 rounded-full bg-emerald-50 px-2 py-0.5 text-xs font-medium text-emerald-700">
                      <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                      选用中
                    </span>
                  )}
                  {ep.model && (
                    <span className="shrink-0 rounded bg-gray-100 px-1.5 py-0.5 font-mono text-xs text-gray-600">
                      {ep.model}
                    </span>
                  )}
                  {/* 嵌入域专属：校验时实测的向量维度（建库固化的就是它） */}
                  {ep.dim != null && (
                    <span className="shrink-0 rounded bg-gray-100 px-1.5 py-0.5 font-mono text-xs text-gray-600">
                      {ep.dim} 维
                    </span>
                  )}
                </div>
                <div className="flex shrink-0 items-center gap-3 text-xs">
                  {!ep.is_default && (
                    <button type="button" onClick={() => handleActivate(ep)} className="text-gray-500 transition hover:text-gray-900">
                      设为选用
                    </button>
                  )}
                  <button type="button" onClick={() => openEdit(ep)} className="text-gray-900 transition hover:text-black">
                    编辑
                  </button>
                  <button type="button" onClick={() => handleDelete(ep)} className="text-red-500 transition hover:text-red-600">
                    删除
                  </button>
                </div>
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-x-4 gap-y-0.5 font-mono text-xs text-gray-500">
                <span className="max-w-full truncate" title={ep.base_url}>{ep.base_url}</span>
                <span>{ep.masked_api_key}</span>
                <span className="font-sans text-gray-400">更新于 {formatDate(ep.updated_at)}</span>
              </div>
            </li>
          ))}
        </ul>

        {formMode !== null && (
          <div className="border-t border-gray-100 bg-gray-50/60 px-5 py-4">
            <div className="flex flex-col gap-3 sm:flex-row">
              {field('名称', 'label', { placeholder: '如：生产主用 / 硅基流动' })}
              {field('模型标识（选填）', 'model', {
                placeholder: modelPlaceholder,
                mono: true,
                hint: '若配置了该模型标识，发送请求时将作为 model 参数传递给 API；留空则不携带（部分 API 不需要该配置）',
              })}
            </div>
            <div className="mt-3 flex flex-col gap-3 sm:flex-row">
              {field('API 地址', 'base_url', { placeholder: 'https://api.siliconflow.cn/v1', mono: true })}
              {field('API Key', 'api_key', {
                type: 'password',
                placeholder: 'sk-...',
                mono: true,
                hint: formMode !== 'create' ? '留空 = 沿用当前 key（改地址免重填）' : undefined,
              })}
            </div>
            <div className="mt-3 flex items-center gap-2">
              <button
                type="button"
                onClick={handleSubmit}
                disabled={submitting}
                className="rounded-full bg-gray-900 px-4 py-1.5 text-sm font-medium text-white transition hover:bg-black disabled:cursor-not-allowed disabled:opacity-50"
              >
                {submitting ? '校验保存中…' : '保存'}
              </button>
              <button
                type="button"
                onClick={() => setFormMode(null)}
                className="rounded-full border border-gray-300 px-4 py-1.5 text-sm text-gray-600 transition hover:bg-gray-100"
              >
                取消
              </button>
            </div>
          </div>
        )}
      </div>

      {savedMsg && formMode === null && (
        <p className="mt-2 flex items-center gap-1.5 text-xs text-emerald-600">
          <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
          {savedMsg}
        </p>
      )}
    </div>
  )
}
