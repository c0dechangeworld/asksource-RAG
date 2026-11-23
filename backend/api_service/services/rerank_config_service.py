"""重排序端点配置服务：与嵌入/LLM 域同构的"API 地址 + Key + 模型"清单，选一使用。

配置域统一（2026-11）：第三个落位的服务域——底座 EndpointConfigService 的
CRUD/选一/顺延/回退全部继承，本模块只剩 validate() 钩子差异。

域差异：
- 校验方式是实发一条最小 rerank 请求（单条 query + 单篇 documents），
  而非 chat / embeddings；
- 无附带字段：返回 {}——重排只出相关性分值，没有"维度"这类需要固化的事实；
- 消费链：chat 召回已接线（chat_service._build_context 读 get_active_endpoint）——
  配了选用端点才重排，未配置整层跳过（可选增益，不是硬依赖，所以不在花钱前拦门）。

请求/响应按 OpenAI 兼容事实标准（SiliconFlow、Jina、xAI 等同形）：
POST {base}/rerank，响应 {"results": [{"index", "relevance_score", ...}]}。
"""
from __future__ import annotations

from typing import Any

import httpx

from common.services.endpoint_config_service import VALIDATE_TIMEOUT, EndpointConfigService
from common.services.system_setting_service import SystemSettingError

# 端点行：rerank_endpoint:<id>；选用位刻意不用该前缀（防被 list_by_prefix 误列）
ENDPOINT_PREFIX = "rerank_endpoint:"
DEFAULT_KEY = "rerank_active"


def _rerank_url(base_url: str) -> str:
    """拼 rerank 端点；容忍尾斜杠与贴全 /rerank(s) 的填法。"""
    b = base_url.strip().rstrip("/")
    if b.endswith(("/rerank", "/reranks")):
        return b
    return f"{b}/rerank"


async def validate_rerank_endpoint(
    *, base_url: str, model: str, api_key: str
) -> dict[str, Any]:
    """实发最小 rerank 验证；形状不对抛 SystemSettingError(400)。无附带字段返回 {}。"""
    if not base_url.startswith(("http://", "https://")):
        raise SystemSettingError("API 地址必须以 http:// 或 https:// 开头", 422)
    payload: dict = {"query": "ping", "documents": ["ping"], "top_n": 1}
    # model 选填（部分 rerank 服务不需模型名）：填了才带入请求体
    if model:
        payload["model"] = model
    try:
        async with httpx.AsyncClient(timeout=VALIDATE_TIMEOUT) as client:
            resp = await client.post(
                _rerank_url(base_url),
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise SystemSettingError(f"端点校验失败（网络错误），未保存：{exc}", 400) from exc
    if resp.status_code // 100 != 2:
        raise SystemSettingError(
            f"端点校验失败（HTTP {resp.status_code}），未保存：{resp.text[:200]}", 400
        )
    try:
        score = resp.json()["results"][0]["relevance_score"]
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise SystemSettingError(
            "端点响应不是 OpenAI 兼容 rerank 格式，未保存", 400
        ) from exc
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        raise SystemSettingError("端点返回的 relevance_score 不是数值，未保存", 400)
    return {}


class RerankConfigService(EndpointConfigService):
    """重排序域薄封装：校验钩子复用模块函数（经全局查名调用，测试可打桩）。"""

    prefix = ENDPOINT_PREFIX
    default_key = DEFAULT_KEY

    async def validate(
        self, *, label: str, base_url: str, model: str, api_key: str
    ) -> dict[str, Any]:
        # 经模块全局查名调用：测试 monkeypatch 本模块的 validate_rerank_endpoint 即生效
        return await validate_rerank_endpoint(base_url=base_url, model=model, api_key=api_key)
