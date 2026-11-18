"""VectorIndexer 实现：组合 vector_store（Milvus 写删）与 KbChunkRepository（MySQL 落行）。

契约要点（document_processor.VectorIndexer）：
- 幂等重建：同 document 先清旧向量与旧行，再按 drafts 顺序整批写入；
- chunk_id 复用 kb_chunks.id（collection schema 主键非自增），故 vector_id 只需回填为自身 id，
  充当"是否已入库"标志位；
- 向量层未启用（embedder 缺席 → vectors 空）时仍落 MySQL 行（vector_id NULL），
  与 vector_store"纯 MySQL 开发链路可跑"的降级契约一致；
- 写入半途失败自我自愈：清掉本文档残向量与残行后再抛，保证编排层不面对孤儿状态。

阻塞式 pymilvus 调用统一经 run_in_threadpool 调度（同 tasks/kb_vector 约定）。
"""
from __future__ import annotations

import logging

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core import vector_store
from app.models.kb_chunk import KbChunk
from app.services.document_processor import ChunkDraft, VectorIndexer

logger = logging.getLogger(__name__)


class MilvusChunkIndexer(VectorIndexer):
    """一库一 collection 的写入器。dim 取建库时固化的 embedding_dim，由装配侧注入。"""

    def __init__(self, session: AsyncSession, *, dim: int) -> None:
        self._session = session
        self._dim = dim

    async def index(
        self,
        *,
        kb_id: int,
        document_id: int,
        drafts: list[ChunkDraft],
        vectors: list[list[float]],
    ) -> list[int]:
        if vectors and len(vectors) != len(drafts):
            raise ValueError(f"向量条数({len(vectors)})与切片条数({len(drafts)})不符")

        # 幂等前置：旧向量 + 旧行整体清掉（重处理不残留）
        await self.delete_document(kb_id=kb_id, document_id=document_id)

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
                section_paths=d.section_paths,   # 跨节合并块的节结构树（headers_all 语义），单节 None
                is_continuation=d.is_continuation,  # 表格/超长续片标记，引用拼装缝合用
                page_start=d.page_start,
                page_end=d.page_end,
            )
            for d in drafts
        ]
        self._session.add_all(rows)
        await self._session.flush()  # 拿自增 id 作为 Milvus 主键

        if not vectors:  # 向量层未启用：只落行，vector_id 保持 NULL
            logger.warning(
                "向量层未启用，切片仅落 MySQL（检索不可用）: kb_id=%s doc_id=%s chunks=%d",
                kb_id, document_id, len(rows),
            )
            return [r.id for r in rows]

        await run_in_threadpool(vector_store.ensure_collection, kb_id, self._dim)
        data = [
            {"chunk_id": r.id, "doc_id": document_id, "vector": vec}
            for r, vec in zip(rows, vectors, strict=True)
        ]
        try:
            await run_in_threadpool(vector_store.insert_vectors, kb_id, data)
        except Exception:
            # 部分写入不可知：整文档清掉再抛，编排层只需置 failed
            await self.delete_document(kb_id=kb_id, document_id=document_id)
            raise

        for r in rows:
            r.vector_id = r.id  # 主键复用契约：vector_id == chunk_id，标志位语义
        await self._session.flush()
        return [r.id for r in rows]

    async def delete_document(self, *, kb_id: int, document_id: int) -> None:
        """按文档清向量 + 硬删切片行（重处理前置动作，缺失即静默）。

        行做物理删除而非软删：kb_chunks 对重处理场景本就按 document_id 重建，
        切片历史无审计价值，且 (document_id, chunk_index) 唯一约束不容旧行占位。
        """
        if vector_store.is_enabled():
            await run_in_threadpool(vector_store.delete_by_doc, kb_id, document_id)
        stmt = delete(KbChunk).where(KbChunk.document_id == document_id)
        await self._session.execute(stmt)
