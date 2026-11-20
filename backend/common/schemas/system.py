"""系统设置的请求/响应模型（AI 服务端点配置：嵌入 + LLM + 重排序三域同构）。

配置域统一（2026-11）：三域都是"API 地址 + Key + 模型"的命名端点，
可存多条、同时只选用一条；旧的 per-provider API key 模型（ApiKey*）随注册表退役。
"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field


class EndpointCreate(BaseModel):
    """新增入参（三域共用）：api_key 必填（仅此一跳明文），校验通过后整包加密落库。"""

    label: str = Field(..., min_length=1, max_length=64)
    base_url: str = Field(..., min_length=8, max_length=512)
    # model 选填：部分 API 不需要模型名（如自建/代理端点），留空则请求体不携带 model 字段；
    # 上限 64：嵌入端点的 model 会固化进 kb.embedding_model（列宽 64）
    model: str = Field(default="", max_length=64)
    api_key: str = Field(..., min_length=8, max_length=512)


class EndpointUpdate(BaseModel):
    """更新入参（三域共用）：api_key 省略/置空 = 沿用库内旧 key（改地址免重填）。"""

    label: str = Field(..., min_length=1, max_length=64)
    base_url: str = Field(..., min_length=8, max_length=512)
    model: str = Field(default="", max_length=64)
    api_key: str | None = Field(default=None, max_length=512)


class EndpointOut(BaseModel):
    """列表回显：key 永远 masked；base_url/model 非敏感明文直出。"""

    id: str
    label: str
    base_url: str
    model: str
    masked_api_key: str
    is_default: bool
    updated_at: datetime | None


class EmbeddingEndpointOut(EndpointOut):
    """嵌入域多一个实测维度（校验那次 embed 返回的向量长度，建库时固化进库）。"""

    dim: int


class ActiveEndpointIn(BaseModel):
    """切换选用端点（嵌入摄取/问答生成/重排序用哪条）。"""

    id: str = Field(..., min_length=1, max_length=32)
