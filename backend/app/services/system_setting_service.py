"""系统设置服务：embedding API key 的在线管理（超管面板背后的业务层）。

可见性边界（铁律）：明文只在本文件与 core/embedding（出请求）之间流动——
接口回显永远 masked，落库永远 Fernet 密文，日志永不打明文。
key 消费优先级：本表（超管填写）> provider 的 .env 兜底，由装配层注入 get_embedder。
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import decrypt_secret, encrypt_secret
from app.repositories.system_setting_repo import SystemSettingRepository
from app.schemas.knowledge import ALLOWED_EMBEDDING_MODELS

# 每个 provider 一行：embedding_api_key:siliconflow / :dashscope
KEY_PREFIX = "embedding_api_key:"


class SystemSettingError(Exception):
    """系统设置侧业务错误；routes 转 HTTP，code 透出给用户。"""

    def __init__(self, message: str, code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.code = code


def _provider_of(model_id: str) -> str:
    """模型标识 "provider:Name" → provider（小写归一，与 _BUILDERS 键一致）。"""
    return model_id.partition(":")[0].lower()


def mask_key(plaintext: str) -> str:
    """形如 sk-1…w93x：留前 4 后 4，中间省略号；过短的 key 全遮蔽。

    不做全遮蔽是为了超管"确认存的是哪把"；不暴露长度与中段，防肩窥与截图外泄。
    """
    if len(plaintext) <= 8:
        return "•" * len(plaintext)
    return f"{plaintext[:4]}…{plaintext[-4:]}"


class SystemSettingService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repo = SystemSettingRepository(session)

    # ---------- 消费侧（摄取装配） ----------
    async def get_embedder_api_key(self, model_id: str) -> str | None:
        """按模型标识取 provider 的 DB key（解密明文，供装配注入 get_embedder）。

        未配置或解密失败（SECRET_KEY 变过）→ None：让 builder 落 .env 兜底/显式报错，
        取 key 的坏状态不在这里吞——装配层的错误信息会落在文档 error_message，比此处
        半途抛更靠近用户。
        """
        row = await self._repo.get(KEY_PREFIX + _provider_of(model_id))
        if row is None:
            return None
        try:
            return decrypt_secret(row.value_encrypted)
        except ValueError:
            return None

    # ---------- 管理侧（超管面板） ----------
    async def get_key_status(self, provider: str) -> tuple[str | None, datetime | None]:
        """返回 (masked, 最后更新时间)；未配置 → (None, None)。"""
        row = await self._repo.get(KEY_PREFIX + provider.strip().lower())
        if row is None:
            return None, None
        try:
            return mask_key(decrypt_secret(row.value_encrypted)), row.update_time
        except ValueError:
            # 密文存在但解不开（SECRET_KEY 变更）：如实报告"存在但不可用"，引导重填
            return "（已存储但无法解密，请重新填写）", row.update_time

    async def put_api_key(
        self, provider: str, plaintext: str, *, actor_id: int, actor_name: str
    ) -> str:
        """先实发一次最小嵌入做连通性校验，通过才加密落库；返回 masked。

        校验用该 provider 在注册表中的首个模型（当前每家仅一个，取首即唯一）。
        坏 key 当场 400 给前端，而不是等摄取作业失败在 error_message 里绕一大圈。
        """
        provider = provider.strip().lower()
        plaintext = plaintext.strip()
        if len(plaintext) < 8:
            raise SystemSettingError("API Key 过短，疑似粘贴不完整", 422)
        model_id = next(
            (m for m in ALLOWED_EMBEDDING_MODELS if _provider_of(m) == provider), None
        )
        if model_id is None:
            raise SystemSettingError(
                f"embedding 供应方未接入: {provider}（注册表模型：{sorted(ALLOWED_EMBEDDING_MODELS)}）", 422
            )

        from app.core.embedding import get_embedder  # 延迟导入：避免 services→core 载入期成环

        try:
            embedder = get_embedder(model_id, api_key=plaintext)
            await embedder.embed(["ping"])
        except Exception as exc:
            raise SystemSettingError(
                f"该 key 连通性校验失败，未保存：{str(exc)[:200]}", 400
            ) from exc

        await self._repo.upsert(
            KEY_PREFIX + provider, encrypt_secret(plaintext),
            actor_id=actor_id, actor_name=actor_name,
        )
        await self._session.commit()  # 管理写操作即时生效，不依赖请求级 commit
        return mask_key(plaintext)
