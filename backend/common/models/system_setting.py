"""系统设置表：平台级运行配置的 KV 存储（超管前端填写的密钥、开关等）。

只放"因部署而异、需在线管理"的少量全局项，业务配置不放这里（走 Settings）。
value_encrypted 存 Fernet 密文（common.core.crypto.encrypt_secret）：本表当前唯一
消费方是 embedding API key，密钥代查代填都以 masked 形态过界，明文不落库不入日志。
"""
from __future__ import annotations

from sqlalchemy import String
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlalchemy.orm import Mapped, mapped_column

from common.db.base import AuditMixin, Base, PrimaryKeyMixin, TimestampMixin


class SystemSetting(Base, PrimaryKeyMixin, TimestampMixin, AuditMixin):
    __tablename__ = "system_settings"

    setting_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False,
        comment="配置键，如 llm_endpoint:<id> / embedding_active",
    )
    value_encrypted: Mapped[str] = mapped_column(
        MEDIUMTEXT, nullable=False, comment="配置值（Fernet 密文）",
    )
