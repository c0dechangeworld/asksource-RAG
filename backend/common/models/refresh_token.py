"""刷新令牌表模型：存储令牌哈希，支持吊销与登出。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class RefreshToken(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "refresh_tokens"

    # jti 与刷新令牌 JWT 中的 jti 一一对应
    jti: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    # 存储令牌的 sha256 摘要，避免明文泄露
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("users.id", ondelete="CASCADE"),
        index=True,
        nullable=False,
    )

    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    user: Mapped["User"] = relationship(back_populates="refresh_tokens")  # noqa: F821

    def __repr__(self) -> str:  # pragma: no cover
        return f"<RefreshToken jti={self.jti} user_id={self.user_id} revoked={self.revoked}>"
