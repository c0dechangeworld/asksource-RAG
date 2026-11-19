"""知识库三表的数据访问层。查询一律走基类的 del_flag 过滤规则。"""
from __future__ import annotations

from sqlalchemy import func, select, update
from sqlalchemy.sql import Select

from app.models.kb_chunk import KbChunk
from app.models.kb_document import KbDocument
from app.models.knowledge_base import KnowledgeBase
from app.repositories.base import BaseRepository


class KnowledgeBaseRepository(BaseRepository):
    model = KnowledgeBase

    async def list_by_owner(self, owner_id: int) -> list[KnowledgeBase]:
        return list(await self.list(KnowledgeBase.owner_id == owner_id))

    async def name_taken(self, owner_id: int, name: str, *, exclude_id: int | None = None) -> bool:
        """同用户下库名唯一性检查（应用层保证，不建 DB 约束以兼容软删除）。"""
        stmt: Select = (
            self.base_select()
            .where(KnowledgeBase.owner_id == owner_id, KnowledgeBase.name == name)
        )
        if exclude_id is not None:
            stmt = stmt.where(KnowledgeBase.id != exclude_id)
        return (await self._session.execute(stmt)).first() is not None


class KbDocumentRepository(BaseRepository):
    model = KbDocument

    async def list_by_kb(self, kb_id: int) -> list[KbDocument]:
        return list(await self.list(KbDocument.kb_id == kb_id))

    async def get_by_kb_and_name(self, kb_id: int, name: str) -> KbDocument | None:
        """同名重传覆盖语义的查找入口：(kb_id, name) 定位现存记录。"""
        stmt = self.base_select().where(KbDocument.kb_id == kb_id, KbDocument.name == name)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def count_by_kb(self, kb_id: int) -> int:
        """库内未删除文档数（同样遵循 del_flag 过滤规则）。"""
        stmt = (
            select(func.count())
            .select_from(KbDocument)
            .where(KbDocument.kb_id == kb_id, KbDocument.del_flag == 0)
        )
        return int((await self._session.execute(stmt)).one()[0])

    async def soft_delete_all(self, kb_id: int) -> int:
        """整库删除时连带软删其全部文档，返回影响行数。"""
        stmt = (
            update(KbDocument)
            .where(KbDocument.kb_id == kb_id, KbDocument.del_flag == 0)
            .values(del_flag=1)
        )
        result = await self._session.execute(stmt)
        return result.rowcount or 0


class KbChunkRepository(BaseRepository):
    model = KbChunk

    async def count_by_document(self, document_id: int) -> int:
        """文档现存切片行数（断点续跑时用来回填 chunk_count）。"""
        stmt = (
            select(func.count())
            .select_from(KbChunk)
            .where(KbChunk.document_id == document_id, KbChunk.del_flag == 0)
        )
        return int((await self._session.execute(stmt)).one()[0])

    async def unvectorized(self, document_id: int) -> list[tuple[int, str]]:
        """待向量化清单 (chunk_id, content)，按 chunk_index 升序——续跑只重做这一部分。

        只取两列而非 ORM 实体：续跑时这块可能仍是几万条，载整个对象图的开销没意义。
        不走 base_select()（它按模型整行构造），故 del_flag 过滤在此手写，规则保持一致。
        """
        stmt = (
            select(KbChunk.id, KbChunk.content)
            .where(
                KbChunk.document_id == document_id,
                KbChunk.del_flag == 0,
                KbChunk.vector_id.is_(None),
            )
            .order_by(KbChunk.chunk_index)
        )
        return [(row[0], row[1]) for row in (await self._session.execute(stmt)).all()]

    async def soft_delete_by_document(self, document_id: int) -> int:
        """文档删除/覆盖时连带软删其全部切片，返回影响行数。"""
        stmt = (
            update(KbChunk)
            .where(KbChunk.document_id == document_id, KbChunk.del_flag == 0)
            .values(del_flag=1)
        )
        result = await self._session.execute(stmt)
        return result.rowcount or 0

    async def soft_delete_by_kb(self, kb_id: int) -> int:
        """整库删除时连带软删其全部切片。"""
        stmt = (
            update(KbChunk)
            .where(KbChunk.kb_id == kb_id, KbChunk.del_flag == 0)
            .values(del_flag=1)
        )
        result = await self._session.execute(stmt)
        return result.rowcount or 0
