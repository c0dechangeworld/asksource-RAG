"""知识库与文档的请求/响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# embedding 模型注册表：标识 → 输出维度。客户端只能从这里选，维度由服务端派生、不收客户端输入。
# 换模型 = 全量重嵌入，建库后不可变。
ALLOWED_EMBEDDING_MODELS: dict[str, int] = {
    "dashscope:text-embedding-v3": 1024,
}
DEFAULT_EMBEDDING_MODEL = "dashscope:text-embedding-v3"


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


class DocumentUpdate(BaseModel):
    """文档当前仅开放重命名（同名冲突由服务层校验）。"""

    name: str = Field(..., min_length=1, max_length=255)


class DocumentUpload(BaseModel):
    """上传文档请求的非文件字段（multipart 中与 file 一起提交）。

    file_type/file_size/file_hash 由服务端从上传文件派生，不收客户端输入。
    """

    name: str | None = Field(default=None, max_length=255, description="文档名，缺省用上传文件名")
    immediate_index: bool = Field(
        default=False,
        description=(
            "是否立即入库：True 同步跑完解析/切分/嵌入并落向量后才返回；"
            "False 仅登记+落盘并投递后台流水线，接口立即返回、状态由轮询获取。"
        ),
    )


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
