"""ORM 声明基类、约束命名约定，以及所有表可复用的公共字段 Mixin。"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, Integer, DateTime, MetaData, String, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# MySQL 约束命名约定，Alembic autogenerate 会遵循
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class PrimaryKeyMixin:
    """通用主键：自增 BigInteger id。"""

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)


class TimestampMixin:
    """通用时间戳：创建时间 / 更新时间，由数据库或 ORM 自动维护。"""

    create_time: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    update_time: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AuditMixin:
    """通用审计字段：创建/更新人、逻辑删除标记、乐观锁版本号。"""

    create_user_id: Mapped[int] = mapped_column(
        BigInteger, nullable=False, comment="创建人 ID"
    )
    create_by: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="创建人名称"
    )
    update_user_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="更新人 ID"
    )
    update_by: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="更新人名称"
    )
    del_flag: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False, comment="删除标记：0-未删除，1-已删除"
    )
    version: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False, comment="乐观锁版本号"
    )
