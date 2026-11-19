"""LLM 端点配置服务：超管自助登记"API 地址 + Key + 模型"的命名端点清单。

与嵌入域共用 EndpointConfigService 底座（CRUD + 选一机制 + 整包加密存储），
本模块只保留 LLM 域的差异：key 命名空间（llm_endpoint:<id> / llm_default）与
校验方式——保存前实发一条 max_tokens=1 的最小 chat 请求，
2xx 即认为地址+key+模型三样都有效（坏模型名通常 4xx 即现形）。

不做 provider 注册表（设计决策 2026-11）：供应方自由化，每条配置 = 一个
OpenAI 兼容 chat 端点，支持多条（"接多个模型"的落点），问答生成用选用位那条。
"""
from __future__ import annotations

import httpx

from common.services.endpoint_config_service import (  # noqa: F401  (VALIDATE_TIMEOUT 再导出兼容旧引用)
    VALIDATE_TIMEOUT,
    EndpointConfigService,
)
from common.services.system_setting_service import SystemSettingError

# 端点行：llm_endpoint:<id>；选用位单独成键，刻意不用 llm_endpoint: 前缀，
# 否则 list_by_prefix 会把选用位当成一条端点配置列出来
ENDPOINT_PREFIX = "llm_endpoint:"
DEFAULT_KEY = "llm_default"


def _chat_url(base_url: str) -> str:
    """把用户输入的 API 地址拼成 OpenAI 兼容 chat 端点。

    容忍三种填法：https://x/v1、https://x/v1/、甚至手滑贴全了 /chat/completions。
    """
    b = base_url.strip().rstrip("/")
    if b.endswith("/chat/completions"):
        return b
    return f"{b}/chat/completions"


async def validate_chat_endpoint(*, base_url: str, model: str, api_key: str) -> None:
    """实发最小 chat 验证端点可用性；不通抛 SystemSettingError(400)。"""
    if not base_url.startswith(("http://", "https://")):
        raise SystemSettingError("API 地址必须以 http:// 或 https:// 开头", 422)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 1,
        "stream": False,
    }
    try:
        async with httpx.AsyncClient(timeout=VALIDATE_TIMEOUT) as client:
            resp = await client.post(
                _chat_url(base_url),
                headers={"Authorization": f"Bearer {api_key}"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        raise SystemSettingError(f"端点校验失败（网络错误），未保存：{exc}", 400) from exc
    if resp.status_code // 100 != 2:
        raise SystemSettingError(
            f"端点校验失败（HTTP {resp.status_code}），未保存：{resp.text[:200]}", 400
        )


class LlmConfigService(EndpointConfigService):
    """LLM 域薄封装：CRUD/选一/消费全在底座，这里只声明命名空间与校验方式。"""

    prefix = ENDPOINT_PREFIX
    default_key = DEFAULT_KEY

    async def validate(
        self, *, label: str, base_url: str, model: str, api_key: str
    ) -> dict[str, str]:
        # 经模块全局查名调用：测试 monkeypatch 本模块的 validate_chat_endpoint 即生效
        await validate_chat_endpoint(base_url=base_url, model=model, api_key=api_key)
        return {}
