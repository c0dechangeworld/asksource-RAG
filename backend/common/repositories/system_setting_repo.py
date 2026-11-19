"""系统设置仓储：SystemSetting 按键读写。

upsert 按 setting_key 匹配；审计字段按项目约定由调用方（service 层）传入操作人
显式填充——这里不猜上下文，写动作的"谁改的"必须来自认证过的请求。
"""
from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from common.models.system_setting import SystemSetting


class SystemSettingRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get(self, setting_key: str) -> SystemSetting | None:
        stmt = select(SystemSetting).where(
            SystemSetting.setting_key == setting_key,
            SystemSetting.del_flag == 0,
        )
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def upsert(
        self, setting_key: str, value_encrypted: str, *, actor_id: int, actor_name: str
    ) -> SystemSetting:
        """存在即覆盖（记 update 审计），不存在则新建（记 create 审计）。不 commit，事务归调用方。"""
        row = await self.get(setting_key)
        if row is None:
            row = SystemSetting(
                setting_key=setting_key,
                value_encrypted=value_encrypted,
                create_user_id=actor_id,
                create_by=actor_name,
            )
            self._session.add(row)
        else:
            row.value_encrypted = value_encrypted
            row.update_user_id = actor_id
            row.update_by = actor_name
        await self._session.flush()
        return row

    async def list_by_prefix(self, key_prefix: str) -> list[SystemSetting]:
        """按键前缀列出未删行（如 llm_endpoint: 下的全部端点配置），按创建序。"""
        stmt = (
            select(SystemSetting)
            .where(SystemSetting.setting_key.like(f"{key_prefix}%"), SystemSetting.del_flag == 0)
            .order_by(SystemSetting.id)
        )
        return list((await self._session.execute(stmt)).scalars())

    async def soft_delete(self, setting_key: str, *, actor_id: int, actor_name: str) -> bool:
        """按键软删（del_flag=1）；命中返回 True。KV 行无历史审计价值，不做硬删。"""
        stmt = (
            update(SystemSetting)
            .where(SystemSetting.setting_key == setting_key, SystemSetting.del_flag == 0)
            .values(del_flag=1, update_user_id=actor_id, update_by=actor_name)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return result.rowcount > 0
