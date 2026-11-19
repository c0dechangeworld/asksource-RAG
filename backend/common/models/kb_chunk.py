"""知识库切片(chunk)表模型：检索与展示的最小单元。

职责边界：MySQL 存原文与元数据，向量本体在 Milvus，仅以 vector_id 互相关联；
vector_id 为 NULL 表示向量尚未成功写入(处理中间态或对账待清理)。
重处理场景(同名重传/重新索引)对本表按 document_id 硬删除后重建，故软删除
del_flag 与 (document_id, chunk_index) 唯一约束不冲突。
"""
from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, Boolean, ForeignKey, Integer, JSON, String, UniqueConstraint
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class KbChunk(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "kb_chunks"
    __table_args__ = (UniqueConstraint("document_id", "chunk_index"),)

    # 反范式冗余：按库批量清理、检索结果按库过滤时无需 join document 表
    kb_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("knowledge_bases.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="所属知识库(冗余自 document)",
    )
    document_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("kb_documents.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="所属文档",
    )

    chunk_index: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="文档内序号，从 0 开始，用于排序与原文定位"
    )
    content: Mapped[str] = mapped_column(MEDIUMTEXT, nullable=False, comment="切片原文")

    char_count: Mapped[int] = mapped_column(Integer, server_default="0", nullable=False, comment="字符数")
    token_count: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False, comment="token 数，检索拼装上下文按预算裁剪"
    )

    vector_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, index=True, comment="Milvus 实体主键；NULL=向量未写入"
    )

    # 定位类元数据，均可空：纯文本切片没有页码/层级信息
    section_path: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="层级路径，如 '第三章 > 3.2 运维'"
    )
    # 跨节合并块的节级结构树（chunk_engine headers_all 语义）：路径按 " > " 拆段、共享前缀
    # 合并，节点为 {"title": 单级标题, "children": [...]}；单节块为 NULL 不重复 section_path 的信息。
    # 存树而非扁平清单，是为了展示侧递归渲染时不必自行拼层级、也不重复父级标题。
    section_paths: Mapped[list[dict[str, Any]] | None] = mapped_column(
        JSON, nullable=True, comment="块内节结构树（共享前缀合并；仅跨节合并块非空）"
    )
    # 续片 = 表格按行拆/超长回退切的第 2..n 片，与前一 chunk 同源同节；
    # 引用拼装可据此缝合或标注“接上”，不必靠内容启发式反推。
    is_continuation: Mapped[bool] = mapped_column(
        Boolean, server_default="0", nullable=False, comment="是否续片（表格/超长拆分的第 2..n 片，与上片同源）"
    )
    page_start: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="起始页码(单页时与 page_end 相同；无分页概念为 NULL)"
    )
    page_end: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="结束页码，支持切片跨多页"
    )

    document: Mapped["KbDocument"] = relationship(back_populates="chunks")  # noqa: F821

    def __repr__(self) -> str:  # pragma: no cover
        return f"<KbChunk id={self.id} document_id={self.document_id} index={self.chunk_index}>"
