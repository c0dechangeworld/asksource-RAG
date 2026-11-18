/**
 * 设置页：对所有人展示账户信息壳；超管额外可见「AI 服务配置」——在线填写嵌入服务 API Key。
 *
 * 可见性判定用实时 /me（不靠登录快照），避免旧令牌缺 is_superuser 字段时误隐藏；
 * 真正的门禁在后端接口（非超管 GET/PUT 一律 403），这里只是展示裁剪。
 * Key 提交后由后端实发连通性校验，通过才加密落库；回显永远 masked，明文只在提交时单向过界。
 */
import { useCallback, useEffect, useState } from 'react'
import Toast from '@/components/ui/Toast'
import { fetchCurrentUser } from '@/lib/auth'
import {
  getEmbedderApiKeyStatus,
  putEmbedderApiKey,
  type ApiKeyStatus,
} from '@/lib/system'

// 已接入的嵌入供应方：与后端 _BUILDERS 键一致，新增 provider 在此登记
const PROVIDERS: { value: string; label: string }[] = [
  { value: 'siliconflow', label: '硅基流动' },
  { value: 'dashscope', label: '阿里云百炼（DashScope）' },
]

type ToastState = { message: string; tone: 'success' | 'error' } | null

export default function SettingsPage() {
  // null=未知(加载中)，false=普通用户，true=超管
  const [isSuper, setIsSuper] = useState<boolean | null>(null)
  const [provider, setProvider] = useState('siliconflow')
  const [status, setStatus] = useState<ApiKeyStatus | null>(null)
  const [loadingStatus, setLoadingStatus] = useState(false)
  const [saving, setSaving] = useState(false)
  const [formKey, setFormKey] = useState('')
  const [toast, setToast] = useState<ToastState>(null)

  // 拉取指定 provider 的配置状态；403（非超管）与网络错都收敛为 isSuper=false
  const loadStatus = useCallback(async (p: string) => {
    setLoadingStatus(true)
    try {
      setStatus(await getEmbedderApiKeyStatus(p))
    } catch {
      // 未配置或无权访问：状态留空，表单仍可提交
      setStatus(null)
    } finally {
      setLoadingStatus(false)
    }
  }, [])

  useEffect(() => {
    let alive = true
    fetchCurrentUser()
      .then((me) => {
        if (!alive) return
        // 置 isSuper=true 后，下方 [provider, isSuper] effect 会自动拉取状态，此处不重复调
        setIsSuper(me.is_superuser)
      })
      .catch(() => alive && setIsSuper(false))
    return () => {
      alive = false
    }
    // 仅在挂载时判定一次；provider 切换由下方 effect 驱动
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 超管切换 provider 时重新拉取对应状态并清空输入
  useEffect(() => {
    if (isSuper) void loadStatus(provider)
    setFormKey('')
  }, [provider, isSuper, loadStatus])

  async function handleSave() {
    if (formKey.trim().length < 8) {
      setToast({ message: 'API Key 过短，疑似粘贴不完整', tone: 'error' })
      return
    }
    setSaving(true)
    try {
      const res = await putEmbedderApiKey(provider, formKey.trim())
      setToast({ message: `已保存并通过连通性校验：${res.masked}`, tone: 'success' })
      setFormKey('')
      await loadStatus(provider)
    } catch (err) {
      setToast({ message: err instanceof Error ? err.message : '保存失败', tone: 'error' })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="mx-auto max-w-2xl p-6">
      <h2 className="text-2xl font-semibold text-gray-900">设置</h2>

      {isSuper === null && (
        <p className="mt-4 text-sm text-gray-500">加载中…</p>
      )}

      {isSuper === false && (
        <p className="mt-4 text-sm text-gray-500">个人资料、密码与偏好设置建设中。</p>
      )}

      {isSuper === true && (
        <section className="mt-6 rounded-xl border border-gray-200 bg-white p-5 shadow-sm">
          <h3 className="text-base font-semibold text-gray-900">AI 服务配置</h3>
          <p className="mt-1 text-sm text-gray-500">
            填写嵌入服务的 API Key，保存前会实发一次连通性校验，通过才加密入库。
          </p>

          <div className="mt-4 flex items-center gap-3">
            <label className="text-sm text-gray-600">供应方</label>
            <select
              value={provider}
              onChange={(e) => setProvider(e.target.value)}
              className="rounded-md border border-gray-300 px-3 py-1.5 text-sm focus:border-indigo-500 focus:outline-none"
            >
              {PROVIDERS.map((p) => (
                <option key={p.value} value={p.value}>
                  {p.label}
                </option>
              ))}
            </select>
          </div>

          <div className="mt-3 flex items-center gap-2 text-sm">
            <span className="text-gray-600">当前状态：</span>
            {loadingStatus ? (
              <span className="text-gray-400">查询中…</span>
            ) : status?.configured ? (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-emerald-50 px-2.5 py-0.5 text-emerald-700">
                <span className="h-1.5 w-1.5 rounded-full bg-emerald-500" />
                已配置 {status.masked}
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 rounded-full bg-gray-100 px-2.5 py-0.5 text-gray-500">
                <span className="h-1.5 w-1.5 rounded-full bg-gray-400" />
                未配置
              </span>
            )}
          </div>

          <div className="mt-4 flex flex-col gap-2 sm:flex-row sm:items-end">
            <div className="flex-1">
              <label className="text-sm text-gray-600" htmlFor="api-key-input">
                {status?.configured ? '填写新 Key 以覆盖' : 'API Key'}
              </label>
              <input
                id="api-key-input"
                type="password"
                autoComplete="off"
                value={formKey}
                onChange={(e) => setFormKey(e.target.value)}
                placeholder="sk-..."
                className="mt-1 w-full rounded-md border border-gray-300 px-3 py-2 text-sm focus:border-indigo-500 focus:outline-none"
              />
            </div>
            <button
              type="button"
              onClick={handleSave}
              disabled={saving || formKey.trim().length === 0}
              className="h-[2.6rem] rounded-md bg-indigo-600 px-4 text-sm font-medium text-white transition hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
            >
              {saving ? '校验保存中…' : '保存'}
            </button>
          </div>
        </section>
      )}

      {toast && <Toast message={toast.message} tone={toast.tone} onDismiss={() => setToast(null)} />}
    </div>
  )
}
