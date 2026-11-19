"""仓储层基类：统一会话注入与 del_flag 软删除全局查询过滤。

技术债偿还说明：此前 del_flag 仅有字段、查询层不过滤。现约定——
所有 SELECT 必须经由 base_select() 发起（get_by_id/list 等内部均走它），
默认附加 del_flag == 0；确需读取已软删记录（审计、对账、恢复）时显式传
include_deleted=True。新增表只要继承 AuditMixin 即自动纳入该规则。
"""
from __future__ import annotations

from typing import Generic, Sequence, TypeVar

from sqlalchemy import Select, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

M = TypeVar("M")


class DuplicateRecordError(Exception):
    """写入撞车 DB 唯一索引（典型为并发下的 check-then-act 竞态）。

    由 BaseRepository 在 SAVEPOINT 内捕获 IntegrityError 后翻译而来；
    抛出前已回滚到保存点，外层事务仍存活，service 层可直接转 409。
    """


class BaseRepository(Generic[M]):
    """按 model 类提供基础 CRUD 查询；del_flag 过滤在查询构造时强制注入。"""

    #: 子类声明具体模型，需同时具备 id / del_flag 字段（即挂了 PrimaryKeyMixin + AuditMixin）
    model: type

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ---------- 查询构造 ----------
    def base_select(self, *, include_deleted: bool = False) -> Select:
        """所有查询的唯一起点：默认排除已软删除记录。"""
        stmt = select(self.model)
        if not include_deleted:
            stmt = stmt.where(self.model.del_flag == 0)
        return stmt

    async def get_by_id(self, obj_id: int, *, include_deleted: bool = False) -> object | None:
        """按主键读取；已软删记录默认视为不存在（返回 None）。"""
        stmt = self.base_select(include_deleted=include_deleted).where(self.model.id == obj_id)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list(self, *conditions, include_deleted: bool = False) -> Sequence[object]:
        """按附加条件列表查询，创建时间倒序。"""
        stmt = self.base_select(include_deleted=include_deleted)
        if conditions:
            stmt = stmt.where(*conditions)
        return (await self._session.execute(stmt.order_by(self.model.create_time.desc()))).scalars().all()

    # ---------- 写入 ----------
    async def create(self, obj: object) -> object:
        self._session.add(obj)
        try:
            # 嵌套事务=SAVEPOINT：唯一冲突时仅回滚本次插入，不波及外层请求事务
            async with self._session.begin_nested():
                await self._session.flush()  # 获得自增 id
        except IntegrityError as exc:
            raise DuplicateRecordError(str(exc.orig)) from exc
        await self._session.refresh(obj)  # 拉回 server_default 字段(create_time 等)
        return obj

    async def flush(self) -> None:
        """带唯一冲突翻译的 flush：用于更新/重命名撞上 DB 唯一索引时抛领域异常。"""
        try:
            async with self._session.begin_nested():
                await self._session.flush()
        except IntegrityError as exc:
            raise DuplicateRecordError(str(exc.orig)) from exc

    async def soft_delete(self, obj: object) -> object:
        """标记软删除；调用方负责 update_by/update_user_id 等审计更新。"""
        obj.del_flag = 1
        await self._session.flush()
        return obj
