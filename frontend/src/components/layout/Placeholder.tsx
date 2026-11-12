/**
 * 未实现页面的占位内容壳：标题 + 简述 + "建设中"提示。
 * 未来实现时各页可直接删除该引用。
 */
interface Props {
  title: string
  description?: string
}

export default function Placeholder({ title, description }: Props) {
  return (
    <div className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center">
      <h2 className="text-2xl font-semibold text-gray-900">{title}</h2>
      {description && <p className="max-w-md text-sm text-gray-500">{description}</p>}
      <span className="mt-2 inline-flex items-center gap-1.5 rounded-full bg-indigo-50 px-3 py-1 text-xs font-medium text-indigo-700">
        <span className="h-1.5 w-1.5 rounded-full bg-indigo-500" />
        建设中
      </span>
    </div>
  )
}
