"""知识库与文档的请求/响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

# 嵌入模型/维度不在请求层：建库时由当前选用的嵌入端点固化（common/services/embedding_config_service，
# 保存已校验、维度已实测；配置域统一后 provider 注册表退役）。换模型 = 全量重嵌入，建库后不可变。

# 可见性：private 为当前默认；team/public 由共享按钮开放（仅改字段，
# 跨用户可见/访问链路未打通前对他人仍不可见，见 knowledge_base 模型的预留说明）
ALLOWED_VISIBILITIES: tuple[str, ...] = ("private", "team", "public")


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=128, examples=["产品手册"])
    description: str | None = Field(default=None, max_length=512)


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
            "是否上传后立即触发摄取：True 把新文档抛给摄取服务（仍是异步，接口不等解析完成）；"
            "False 仅登记+落盘，文档停在待处理，由用户自行点摄取。"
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
    failed_step: str | None = Field(
        default=None, description="失败阶段 parsing/chunking/embedding（仅 status=failed 有意义；null=旧行未记录）"
    )
    error_message: str | None
    chunk_count: int
    create_time: datetime
    update_time: datetime


class PageDocumentOut(BaseModel):
    """库内文档分页信封：前端翻页需要 total，裸列表无法支撑页码计算。"""

    items: list[DocumentOut]
    total: int
    page: int
    page_size: int


class ChunkOut(BaseModel):
    """一条引用来源的正文详情（对话里点开 [n]）：只给定位与阅读所需的最小集。

    刻意不带 doc_name：KbChunk.document 是懒加载关系，async 下取它会当场 MissingGreenlet；
    而调用方（对话页的来源抽屉）手里的引用快照已经有文档名、章节路径与页码，
    这里要补的只有正文本身。
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    kb_id: int
    document_id: int
    chunk_index: int = Field(..., description="文档内切片序号（0 基），可用来判断引用是不是正文开头")
    content: str
    char_count: int
    section_path: str | None
    page_start: int | None
    page_end: int | None
