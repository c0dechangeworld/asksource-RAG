"""会话(conversation)表模型：一问一答的容器，历史列表的唯一数据源。

职责边界：会话只管"归属 + 标题 + 检索范围 + 活跃时间"这几件事，正文一律在 messages
表。kb_ids 在**首次创建时固化**（而不是每轮重新解析），是为了让同一会话的多轮检索范围
稳定——中途别人共享/取消共享一个库，不该让已经问了一半的会话换资料面。null 表示
"当时名下全部库"，这个语义由 service 层在读取时展开，不写成一串快照 id。

排序键刻意用 last_message_at 而非 update_time：AuditMixin 的 update_time 会被重命名等
元操作刷新，会话列表若按它排，改个标题就把旧会话顶到最前。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class Conversation(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "conversations"

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
        comment="归属用户 ID（游客不落本表，会话仅登录态有）",
    )

    title: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="会话标题（首轮取问题前缀，可重命名）"
    )

    # null = 建会话时未限定范围（检索名下全部库）；非 null = 用户显式勾选的库集合
    kb_ids: Mapped[list[str] | None] = mapped_column(
        JSON, nullable=True, comment="检索范围库 ID 列表；NULL=全部库（建会话时固化）"
    )

    last_message_at: Mapped[datetime] = mapped_column(
        DateTime,
        nullable=False,
        comment="最后一条消息时间（会话列表排序键）",
    )
    message_count: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False, comment="消息总数（含 user 与 assistant）"
    )

    messages: Mapped[list["Message"]] = relationship(  # noqa: F821
        back_populates="conversation", cascade="all, delete-orphan", passive_deletes=True
    )

    def __repr__(self) -> str:  # pragma: no cover
        return f"<Conversation id={self.id} user_id={self.user_id} title={self.title!r}>"
