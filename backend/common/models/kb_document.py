"""知识库文档表模型：上传的原始文件及其处理流水线状态。

同名约束：库内禁止同名文档。服务层先查后插作友好拦截，并靠 DB 唯一索引兜底
并发；命中重名统一返回 409，由用户自行更名或删除后重传（不再隐式覆盖）。
"""
from __future__ import annotations

from enum import StrEnum

from sqlalchemy import BigInteger, Computed, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class DocStatus(StrEnum):
    """文档处理状态机：pending → parsing → chunking →（chunked）→ embedding → ready / failed。

    三服务拆分后，status 同时是**跨服务的交接凭证**，每段归属一个服务：
    - parsing / chunking → chunk 服务（解析 + 切分落行）
    - embedding → vector 服务（逐批嵌入 + 写 Milvus）
    - chunked → **稳定停点**（不属于任何在途作业）：chunk 服务已把切片与指纹落库，
      但向量化尚未开始。唤醒是 fire-and-forget 的 HTTP 调用，会丢（对端重启/网络抖动），
      丢了就停在这里 —— 所以它刻意**不进在途集合**，用户能直接点重摄补向量（指纹一致，
      只补向量不重解析）。前端也应把它显示成可解释的中间态而非“处理中”。
    """

    PENDING = "pending"
    PARSING = "parsing"
    CHUNKING = "chunking"
    CHUNKED = "chunked"
    EMBEDDING = "embedding"
    READY = "ready"
    FAILED = "failed"


class KbDocument(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "kb_documents"
    __table_args__ = (
        Index("ix_kb_documents_kb_id_name", "kb_id", "name"),
        # 库内同名文档对存活行唯一：软删行 active_name=NULL 不参与约束
        UniqueConstraint("kb_id", "name", "active_name"),
    )

    kb_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="所属知识库",
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False, comment="原始文件名")
    # 并发安全：与 knowledge_bases.active_name 同构，为同名唯一索引圈定存活行
    active_name: Mapped[str | None] = mapped_column(
        String(255), Computed("IF(del_flag = 0, name, NULL)"), nullable=True,
        comment="生成列：未删除时=name，软删后=NULL，仅供同名唯一索引使用，业务不读不写",
    )
    file_type: Mapped[str] = mapped_column(String(32), nullable=False, comment="文件类型：pdf/docx/md/txt 等")
    file_size: Mapped[int] = mapped_column(
        BigInteger, server_default="0", nullable=False, comment="文件字节数"
    )
    file_path: Mapped[str] = mapped_column(
        String(512), nullable=False, comment="磁盘/对象存储 key，原始文件不进 DB"
    )
    file_hash: Mapped[str] = mapped_column(
        String(64), index=True, nullable=False, comment="文件 sha256：去重与重传是否需要重处理的判定"
    )
    # 断点续跑的身份凭据：单存 file_hash 不够——它只认文件不认逻辑，解析/切分一改旧产物就该重做。
    # 可空即安全默认：NULL = 无产物可复用 = 走全量重建（新建行与历史行都落在这一语义上）。
    chunks_fingerprint: Mapped[str | None] = mapped_column(
        String(80), nullable=True,
        comment="切片产物指纹 v{流水线版本}:{file_hash}；一致则复用已落行，不重新解析切分",
    )

    status: Mapped[str] = mapped_column(
        String(16), server_default=DocStatus.PENDING, nullable=False,
        comment="处理状态：pending/parsing/chunking/chunked/embedding/ready/failed",
    )
    # 失败发生在哪一段：failed 时 status 已被改写，光靠 status+error_message 回放不出阶段，
    # 前端原先只能拿 chunk_count 猜（切分段失败会被误报成解析失败）。这里由失败现场显式记下。
    # 可空即安全默认：NULL = 不知道（历史行、以及本就不属于三段流水线的失败），读方需自行降级。
    failed_step: Mapped[str | None] = mapped_column(
        String(16), nullable=True,
        comment="失败阶段：parsing/chunking/embedding（仅 status=failed 时有意义；NULL=未记录）",
    )
    error_message: Mapped[str | None] = mapped_column(
        String(512), nullable=True, comment="失败原因(状态为 failed 时展示给用户)"
    )

    chunk_count: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False, comment="切片总数，② 落行时回填"
    )

    kb: Mapped["KnowledgeBase"] = relationship(back_populates="documents")  # noqa: F821
    chunks: Mapped[list["KbChunk"]] = relationship(  # noqa: F821
        back_populates="document", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<KbDocument id={self.id} kb_id={self.kb_id} name={self.name} status={self.status}>"
