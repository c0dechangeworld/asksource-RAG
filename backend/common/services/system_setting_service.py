"""系统设置域的公共件：业务错误类型 + key 遮蔽。

历史：本模块曾是 embedding API key 的管理服务（provider 注册表 + 每 provider 一把
key）。配置域统一（2026-11）后该通道退役，管理逻辑迁往 services/endpoint_config_service
通用底座及其两个域封装（embedding_config_service / llm_config_service）；
这里只保留两域共用的 SystemSettingError 与 mask_key。

可见性边界（铁律不变）：明文只在 service↔校验函数↔装配层之间流动——
接口回显永远 masked，落库永远 Fernet 密文，日志永不打明文。
"""
from __future__ import annotations


class SystemSettingError(Exception):
    """系统设置侧业务错误；routes 转 HTTP，code 透出给用户。"""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def mask_key(plaintext: str) -> str:
    """形如 sk-1…w93x：留前 4 后 4，中间省略号；过短的 key 全遮蔽。

    不做全遮蔽是为了超管"确认存的是哪把"；不暴露长度与中段，防肩窥与截图外泄。
    """
    if len(plaintext) <= 8:
        return "•" * len(plaintext)
    return f"{plaintext[:4]}…{plaintext[-4:]}"
