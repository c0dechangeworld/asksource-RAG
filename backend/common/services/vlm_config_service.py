"""视觉模型（VLM）端点配置服务：与嵌入/LLM/重排序域同构的清单 + 选一使用。

配置域统一（2026-11）：第四个落位的服务域——底座 EndpointConfigService 的
CRUD/选一/顺延/回退全部继承，本模块只剩 prefix/default_key 与 validate() 差异。

为什么住在 common/services 而不是 api_service/services（其余三域都在 api）：跟嵌入域同一个
先例——**谁消费决定放哪层**。VLM 端点现在除了超管面板（api）之外，还要被 vector 服务
读出密文去发带图 chat（VisionExtractor 的实现体），而 common 不得 import 任何服务包、
api 与 vector 也不得互相 import（tests/test_service_boundaries.py 静态拦）。留在 api 侧
就只能让 vector 复写一份 prefix/default_key 魔法串，那正是本模块要避免的第二份真值。

域差异：
- 校验实发一条带图的 chat completion（一张 160x64 白底黑字“7H”的测试图 data URL +
  转录类提示），而非纯文本 chat——只发文本验不出“这条端点真的会看图”。
  测试图尺寸需足够大（实约 Qwen-VL 要求边长 >28px），故用带清晰文字的小图而非早期 1x1 纯色点（会被现实 VL 模型拒）；
  转录类提示兼顾通用 chat-VLM 与 OCR-VLM（如 Qwen3-VL）；
- 无附带字段：返回 {}——VLM 输出是文本，没有“维度”这类需要固化的事实；
- 消费链（已接通）：PDF 摄取漏斗的 VisionExtractor（扫描页整页转写 + 内容图结构化，
  实现体在 vector_service/vision.py，注入侧在 chunk_service/vision.py）读的就是这里的
  选用位；没登记任何 VLM 端点时 chunk 不注入提取器，行为退回占位块/ScannedPageError。
- 超时单独放宽（VL_VALIDATE_TIMEOUT）：VL 模型进路重、服务冷启动首 token 可达数十秒，
  沿用全局 15s 会把正常的慢端点误判为“网络错误”而 400。

请求/响应按 OpenAI 兼容事实标准（image_url content parts 形态，
Qwen-VL / GLM-4V / GPT-4V 等同形）：POST {base}/chat/completions。
"""
from __future__ import annotations

from typing import Any

import httpx

from common.core.openai_urls import chat_url  # 与 LLM 域同一份拼法，不重复实现
from common.services.endpoint_config_service import EndpointConfigService
from common.services.system_setting_service import SystemSettingError

# 端点行：vlm_endpoint:<id>；选用位刻意不用该前缀（防被 list_by_prefix 误列）
ENDPOINT_PREFIX = "vlm_endpoint:"
DEFAULT_KEY = "vlm_active"

# VL 模型专用校验超时：比全局 15s 宽很多——服务冷启动（尤其 serverless）首 token 实测可近 50s，
# 超管在表单前等一次连通性确认，宁慢勿错杀正常端点
VL_VALIDATE_TIMEOUT = 60.0

# 160x64 白底黑字“7H”的 PNG base64（openai 兼容 image_url 契约接受 data URL，无需外链可达性）：
# 尺寸避开真实 VL 模型的最小分辨率门槛（如 Qwen-VL 要求边长 >28px），带清晰字符供转录类提示验证
_TEST_IMAGE_B64 = "iVBORw0KGgoAAAANSUhEUgAAAKAAAABACAIAAAAS6ev4AAABXElEQVR4nO3aIY7CQBhA4WGzQY/qFTgBtuEY3KO3IKnEkB6gvqqulisQFKJBINA1RZA0m/Vkhpf3qf5NxZ+8TGu6muc5iOsn9QL6LAPDGRjOwHAGhjMwnIHhDAxnYLjfkIH9fn+/30MI0zRdLpfH4xFCiDE+n8/lmX+jvilw27bvi6Zpbrdb6nVQsgj8Ns/z8Xjs+z71IigZfYO7rttut0VRpF4EJaMTXNf16XRaxmmadrvd3zHRXt8tl8Dn8znGuNlsljvr9XoYhmWMMSZa7bvl8oo+HA5VVaXeAiiLwNfrdRzHsixTLwK08o8OtixOsD7HwHAGhjMwnIHhDAxnYDgDwxkYzsBwBoYzMJyB4QwMZ2A4A8MZGM7AcAaGMzCcgeEMDGdgOAPDGRjOwHAGhjMwnIHhDAxnYDgDwxkYzsBwBoYzMJyB4QwMZ2A4A8MZGM7AcAaGMzCcgQPbCxK1QWC3q2yDAAAAAElFTkSuQmCC"


async def validate_vlm_endpoint(
    *, base_url: str, model: str, api_key: str
) -> dict[str, Any]:
    """实发最小带图 chat 验证 VLM 端点；HTTP 非 2xx 或响应形状不对抛 SystemSettingError(400)。"""
    if not base_url.startswith(("http://", "https://")):
        raise SystemSettingError("API 地址必须以 http:// 或 https:// 开头", 422)
    payload: dict = {
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{_TEST_IMAGE_B64}"},
                    },
                    {"type": "text", "text": "图中有哪些字符？只回答字符本身。"},
                ],
            }
        ],
        "max_tokens": 16,
        "stream": False,
    }
    # model 选填（部分代理/自建端点不需模型名）：填了才带入请求体
    if model:
        payload["model"] = model
    try:
        async with httpx.AsyncClient(timeout=VL_VALIDATE_TIMEOUT) as client:
            resp = await client.post(
                chat_url(base_url),
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise SystemSettingError(f"端点校验失败（网络错误），未保存：{exc}", 400) from exc
    if resp.status_code // 100 != 2:
        raise SystemSettingError(
            f"端点校验失败（HTTP {resp.status_code}），未保存：{resp.text[:200]}", 400
        )
    # 只验响应形状（choices[0].message 存在）：答错字符不判失败——
    # 转录准确度因模型而异，形状正确即证明图文输入链路通、端点会看图
    try:
        message = resp.json()["choices"][0]["message"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise SystemSettingError(
            "端点响应不是 OpenAI 兼容 chat 格式，未保存", 400
        ) from exc
    if not isinstance(message, dict):
        raise SystemSettingError("端点返回的 choices[0].message 不是对象，未保存", 400)
    return {}


class VlmConfigService(EndpointConfigService):
    """VLM 域薄封装：校验钩子复用模块函数（经全局查名调用，测试可打桩）。"""

    prefix = ENDPOINT_PREFIX
    default_key = DEFAULT_KEY

    async def validate(
        self, *, label: str, base_url: str, model: str, api_key: str
    ) -> dict[str, Any]:
        # 经模块全局查名调用：测试 monkeypatch 本模块的 validate_vlm_endpoint 即生效
        return await validate_vlm_endpoint(base_url=base_url, model=model, api_key=api_key)
