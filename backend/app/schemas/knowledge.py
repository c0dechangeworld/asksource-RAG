"""知识库与文档的请求/响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# embedding 模型注册表：标识 → 输出维度。客户端只能从这里选，维度由服务端派生、不收客户端输入。
# 换模型 = 全量重嵌入，建库后不可变。
# 硅基流动 bge-m3 固定 1024 维（不支持 dimensions 降维，请求侧相应关闭该字段）。
ALLOWED_EMBEDDING_MODELS: dict[str, int] = {
    "dashscope:text-embedding-v3": 1024,
    "siliconflow:BAAI/bge-m3": 1024,
}
DEFAULT_EMBEDDING_MODEL = "dashscope:text-embedding-v3"

# 可见性：private 为当前默认；team/public 由共享按钮开放（仅改字段，
# 跨用户可见/访问链路未打通前对他人仍不可见，见 knowledge_base 模型的预留说明）
ALLOWED_VISIBILITIES: tuple[str, ...] = ("private", "team", "public")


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
    """开放名称/描述/可见性；embedding_model/status 不开放编辑。"""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=512)
    visibility: str | None = Field(default=None, examples=["team"])

    @field_validator("visibility")
    @classmethod
    def _check_visibility(cls, v: str | None) -> str | None:
        if v is not None and v not in ALLOWED_VISIBILITIES:
            raise ValueError(f"不支持的可见性，可选：{', '.join(ALLOWED_VISIBILITIES)}")
        return v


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
