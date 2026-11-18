"""系统设置的请求/响应模型（当前仅 embedding API key 管理）。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class ApiKeyStatusOut(BaseModel):
    """GET 回显：永远 masked，无明文路径；configured=False 表示该 provider 尚未在线配置。"""

    provider: str = Field(examples=["siliconflow"])
    configured: bool
    masked: str | None = Field(default=None, examples=["sk-1…w93x"])
    updated_at: datetime | None


class ApiKeyUpdate(BaseModel):
    """PUT 入参：api_key 为明文（仅此一跳），服务端校验后加密落库。"""

    provider: str = Field(default="siliconflow", min_length=1, max_length=32)
    api_key: str = Field(..., min_length=8, max_length=512)


class ApiKeyUpdatedOut(BaseModel):
    provider: str
    masked: str
    validated: bool = True
