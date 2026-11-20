"""知识库三表的数据访问层。查询一律走基类的 del_flag 过滤规则。"""
from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import delete, func, select, update
from sqlalchemy.sql import Select

from common.models.kb_chunk import KbChunk
from common.models.kb_document import KbDocument
from common.models.knowledge_base import KnowledgeBase
from common.repositories.base import BaseRepository

if TYPE_CHECKING:  # 仅类型注解：仓储层不在运行时依赖契约层的 DTO（方向只能是 服务/编排→repo）
    from common.core.ingest_contract import ChunkDraft


class KnowledgeBaseRepository(BaseRepository):
    model = KnowledgeBase

    async def list_by_owner(self, owner_id: int) -> list[KnowledgeBase]:
        return list(await self.list(KnowledgeBase.owner_id == owner_id))

    async def list_public(self) -> list[KnowledgeBase]:
        """已公开且可用的库：游客问答的检索范围。

        这是 **全项目第一条跨用户读库路径**（此前 visibility 只是落库标记）：范围严格
        限问答检索，不跟到库/文档的浏览接口——那些仍只按 owner_id 过滤。
        archived 库一并排除：停用即表示不再对外提供依据。
        """
        return list(
            await self.list(
                KnowledgeBase.visibility == "public",
                KnowledgeBase.status == "active",
            )
        )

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

    async def page_by_kb(self, kb_id: int, *, offset: int, limit: int) -> list[KbDocument]:
        """分页取库内文档：主序与 list 一致（create_time 倒序）；同秒并列时补 id
        次级序保证全序——否则 offset 分页跨页会重漏。"""
        stmt = (
            self.base_select()
            .where(KbDocument.kb_id == kb_id)
            .order_by(KbDocument.create_time.desc(), KbDocument.id.desc())
            .offset(offset)
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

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

    async def replace_from_drafts(
        self,
        *,
        kb_id: int,
        document_id: int,
        drafts: "list[ChunkDraft]",
        create_user_id: int,
        create_by: str,
    ) -> list[int]:
        """② 切分产物整批落行（vector_id 保持 NULL），按 drafts 顺序返回 chunk id。

        为什么在仓储层而不在向量索引器（vector_service.indexer）：这一步**只写 MySQL**，而 MySQL 行归
        chunk 服务、Milvus 向量归 vector 服务——旧实现把“先清旧向量 + 硬删旧行 + 插新行”
        揉进一个 persist_chunks，害得 chunk 服务不得不装 pymilvus。现在它清自己的行，
        旧向量的清理由 chunk 服务在触发时显式告知 vector 服务（purge_vectors）。

        约定：
        - 行做物理删除而非软删：重处理按 document_id 整体重建，切片历史无审计价值，
          且 (document_id, chunk_index) 唯一约束不容旧行占位。
        - 幂等：先清后写，空 drafts 也照跑（等价于清旧），重做不残留。
        - 审计创建人由编排层从所属文档继承：kb_chunks 这两列 NOT NULL 且无默认，
          漏传不是“审计信息缺失”而是整批 INSERT 撞 1048——而失败发生在 flush，
          会话随之被打坏，连文档状态都落不下去。
        - 只 flush 不 commit：行与 doc.chunks_fingerprint / chunk_count 必须同批提交。
        """
        await self._session.execute(
            delete(KbChunk).where(KbChunk.document_id == document_id)
        )
        if not drafts:
            return []

        rows = [
            KbChunk(
                kb_id=kb_id,
                document_id=document_id,
                chunk_index=d.chunk_index,
                content=d.content,
                char_count=d.char_count or len(d.content),
                token_count=d.token_count,
                section_path=d.section_path,
                section_paths=d.section_paths,     # 跨节合并块的节结构树（headers_all 语义），单节 None
                is_continuation=d.is_continuation,  # 表格/超长续片标记，引用拼装缝合用
                page_start=d.page_start,
                page_end=d.page_end,
                create_user_id=create_user_id,
                create_by=create_by,
            )
            for d in drafts
        ]
        self._session.add_all(rows)
        await self._session.flush()  # 拿自增 id 作为 Milvus 主键（vector_id 由 vector 服务逐批回填）
        return [r.id for r in rows]

    async def list_searchable_by_ids(self, chunk_ids: list[int]) -> list[KbChunk]:
        """按 id 取切片正文（问答拼装上下文用）：**只给向量已形成的行**。

        为什么必带 `vector_id IS NOT NULL`：断点续跑决策里写明的读路径义务——向量化
        失败的切片在 MySQL 有行、在 Milvus 无向量，它根本不可能出现在召回结果里；
        即使上游传了脏 id（或 chunk_id 与向量已不一致），也不能把没入索引的正文送进 prompt。
        不走 base_select() 以外的过滤叠加，故 del_flag 仍靠 base_select 默认注入。
        """
        if not chunk_ids:
            return []
        stmt = (
            self.base_select()
            .where(KbChunk.id.in_(chunk_ids), KbChunk.vector_id.is_not(None))
        )
        return list((await self._session.execute(stmt)).scalars().all())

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
