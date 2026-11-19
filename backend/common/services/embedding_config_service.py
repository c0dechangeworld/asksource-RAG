"""嵌入端点配置服务：与 LLM 域同构的"API 地址 + Key + 模型"清单，选一使用。

配置域统一（设计决策 2026-11）：旧的 provider 注册表 + 每 provider 一把 key
（embedding_api_key:<provider>）+ .env 兜底全面退役，嵌入配置收敛为
自由登记的端点条目——可存多条，但同时只有一条被选用（embedding_active）。

域差异（相对底座 EndpointConfigService）：
- 校验方式是实发一条最小 embeddings 请求（input=["ping"]），而非 chat；
- 校验返回的向量长度即该端点的**实测维度**，随包落库——注册表退役后，
  维度这个"建库时固化的事实"唯一来源就是它；
- 不发送 dimensions 字段：固定维度模型（如 bge 系列）多发可能直接 400，
  可变维度模型默认返回原生维度，与实测口径自洽。
"""
from __future__ import annotations

from typing import Any

import httpx

from common.services.endpoint_config_service import VALIDATE_TIMEOUT, EndpointConfigService
from common.services.system_setting_service import SystemSettingError

# 端点行：embedding_endpoint:<id>；选用位刻意不用该前缀（防被 list_by_prefix 误列）
ENDPOINT_PREFIX = "embedding_endpoint:"
DEFAULT_KEY = "embedding_active"


def _embeddings_url(base_url: str) -> str:
    """拼 OpenAI 兼容 embeddings 端点；容忍贴全 /embeddings 的填法。"""
    b = base_url.strip().rstrip("/")
    if b.endswith("/embeddings"):
        return b
    return f"{b}/embeddings"


async def validate_embedding_endpoint(
    *, base_url: str, model: str, api_key: str
) -> dict[str, Any]:
    """实发最小 embeddings 验证；返回 {"dim": 实测维度}。不通抛 SystemSettingError(400)。"""
    if not base_url.startswith(("http://", "https://")):
        raise SystemSettingError("API 地址必须以 http:// 或 https:// 开头", 422)
    payload = {"model": model, "input": ["ping"], "encoding_format": "float"}
    try:
        async with httpx.AsyncClient(timeout=VALIDATE_TIMEOUT) as client:
            resp = await client.post(
                _embeddings_url(base_url),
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
        dim = len(resp.json()["data"][0]["embedding"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise SystemSettingError(
            "端点响应不是 OpenAI 兼容 embeddings 格式，未保存", 400
        ) from exc
    if dim <= 0:
        raise SystemSettingError("端点返回零维向量，未保存", 400)
    return {"dim": dim}


class EmbeddingConfigService(EndpointConfigService):
    """嵌入域薄封装：附带字段 dim 由底座随包加密落库。"""

    prefix = ENDPOINT_PREFIX
    default_key = DEFAULT_KEY

    async def validate(
        self, *, label: str, base_url: str, model: str, api_key: str
    ) -> dict[str, Any]:
        # 经模块全局查名调用：测试 monkeypatch 本模块的 validate_embedding_endpoint 即生效
        return await validate_embedding_endpoint(base_url=base_url, model=model, api_key=api_key)
