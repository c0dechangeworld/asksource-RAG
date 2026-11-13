"""知识库表模型：用户私有的 RAG 知识集合，一个库绑定一种 embedding 模型。"""
from __future__ import annotations

from sqlalchemy import BigInteger, Computed, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class KnowledgeBase(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "knowledge_bases"
    __table_args__ = (
        # 同用户下库名对“未删除行”唯一：靠 active_name 生成列实现（软删后为 NULL，
        # MySQL 唯一索引不计 NULL 行，故不影响删后重建同名库）
        UniqueConstraint("owner_id", "name", "active_name"),
    )

    name: Mapped[str] = mapped_column(String(128), nullable=False, comment="知识库名称")
    description: Mapped[str | None] = mapped_column(String(512), nullable=True, comment="知识库描述")

    # 并发安全：应用层 check-then-act 存在 TOCTOU 竞态，同名互斥的最终裁决下沉到
    # DB 唯一索引；软删除表不能直接对 (owner_id, name) 建唯一约束，故用生成列只圈定存活行
    active_name: Mapped[str | None] = mapped_column(
        String(128), Computed("IF(del_flag = 0, name, NULL)"), nullable=True,
        comment="生成列：未删除时=name，软删后=NULL，仅供同名唯一索引使用，业务不读不写",
    )

    owner_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="归属用户 ID(当前仅个人私有库)",
    )

    # 预留共享能力：现阶段恒为 private，未来扩展 team/public 时配合权限表
    visibility: Mapped[str] = mapped_column(
        String(16), server_default="private", nullable=False,
        comment="可见性：private(当前唯一值)；team/public 预留",
    )

    # 建库后不可变：换模型=全量重嵌入，需走独立的重新索引流程，不做原地修改
    embedding_model: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="embedding 模型标识，如 dashscope:text-embedding-v3"
    )
    embedding_dim: Mapped[int] = mapped_column(
        Integer, server_default="1024", nullable=False, comment="向量维度，需与模型输出一致"
    )

    status: Mapped[str] = mapped_column(
        String(16), server_default="active", nullable=False, comment="状态：active / archived"
    )

    documents: Mapped[list["KbDocument"]] = relationship(  # noqa: F821
        back_populates="kb", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<KnowledgeBase id={self.id} name={self.name} owner_id={self.owner_id}>"
