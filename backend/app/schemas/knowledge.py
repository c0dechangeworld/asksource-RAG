"""知识库与文档的请求/响应模型。"""
from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# embedding 模型注册表：标识 → 输出维度。客户端只能从这里选，维度由服务端派生、不收客户端输入。
# 换模型 = 全量重嵌入，建库后不可变。
ALLOWED_EMBEDDING_MODELS: dict[str, int] = {
    "dashscope:text-embedding-v3": 1024,
}
DEFAULT_EMBEDDING_MODEL = "dashscope:text-embedding-v3"

_FILE_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_FILE_TYPE_RE = re.compile(r"^[a-z0-9]{1,32}$")


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, examples=["产品手册"])
    description: str | None = Field(default=None, max_length=512)
    embedding_model: str = Field(default=DEFAULT_EMBEDDING_MODEL, examples=[DEFAULT_EMBEDDING_MODEL])

    @field_validator("embedding_model")
    @classmethod
    def _check_model(cls, v: str) -> str:
        if v not in ALLOWED_EMBEDDING_MODELS:
            raise ValueError(f"不支持的 embedding 模型，可选：{sorted(ALLOWED_EMBEDDING_MODELS)}")
        return v


class KnowledgeBaseUpdate(BaseModel):
    """仅允许改名称与描述；embedding_model/visibility/status 不开放编辑。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)


class KnowledgeBaseOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    description: str | None
    visibility: str
    embedding_model: str
    embedding_dim: int
    status: str
    create_time: datetime
    update_time: datetime


class DocumentCreate(BaseModel):
    """文档登记（元数据）：真实文件上传与解析流水线在后续步骤接入。"""

    name: str = Field(..., min_length=1, max_length=255, examples=["运维手册.pdf"])
    file_type: str = Field(..., examples=["pdf"])
    file_size: int = Field(..., ge=0, description="字节数")
    file_hash: str = Field(..., description="文件内容 sha256（十六进制小写）", examples=["0" * 64])

    @field_validator("file_hash")
    @classmethod
    def _check_hash(cls, v: str) -> str:
        if not _FILE_HASH_RE.match(v):
            raise ValueError("file_hash 必须是 64 位十六进制小写字符串")
        return v

    @field_validator("file_type")
    @classmethod
    def _check_type(cls, v: str) -> str:
        if not _FILE_TYPE_RE.match(v):
            raise ValueError("file_type 必须是 1-32 位小写字母/数字，如 pdf、docx、md")
        return v


class DocumentUpdate(BaseModel):
    """文档当前仅开放重命名（同名冲突由服务层校验）。"""

    name: str = Field(..., min_length=1, max_length=255)


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    kb_id: int
    name: str
    file_type: str
    file_size: int
    file_hash: str
    status: str
    error_message: str | None
    chunk_count: int
    create_time: datetime
    update_time: datetime
