"""VectorIndexer 实现：组合 vector_store（Milvus 写删）与 KbChunkRepository（MySQL 落行）。

契约要点（document_processor.VectorIndexer）：
- 写入分两段，与流水线的检查点一一对齐：persist_chunks（② 切分后落行）、
  attach_vectors（③ 逐批写向量并回填）；提交归编排层，本层只 flush/写行；
- 幂等重建：同 document 先清旧向量与旧行，再按 drafts 顺序整批写入；
- chunk_id 复用 kb_chunks.id（collection schema 主键非自增），故 vector_id 只需回填为自身 id，
  充当"是否已入库"标志位；回填因此退化成一条 SET vector_id = id；
- 向量层未启用（embedder 缺席 → 无向量可交）时仅落行（vector_id NULL），
  与 vector_store"纯 MySQL 开发链路可跑"的降级契约一致；之后配好向量层重摄会走续跑，
  只补向量不重解析；
- 单批写向量失败不反向清整篇：upsert 幂等，重跑同一批自然抹平（旧行为是整文档清掉再抛，
  那会把已付过账的批次一并销毁）。

阻塞式 pymilvus 调用统一经 run_in_threadpool 调度（同 tasks/kb_vector 约定）。
"""
from __future__ import annotations

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.core import vector_store
from app.models.kb_chunk import KbChunk
from app.services.document_processor import ChunkDraft, VectorIndexer


class MilvusChunkIndexer(VectorIndexer):
    """一库一 collection 的写入器。dim 取建库时固化的 embedding_dim，由装配侧注入。"""

    def __init__(self, session: AsyncSession, *, dim: int) -> None:
        self._session = session
        self._dim = dim
        # 本作业内已 ensure 过的库：逐批写向量不该每批多一次 has_collection 往返
        self._ensured: set[int] = set()

    async def persist_chunks(
        self,
        *,
        kb_id: int,
        document_id: int,
        drafts: list[ChunkDraft],
        create_user_id: int,
        create_by: str,
    ) -> list[int]:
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
                # 审计列非空且无默认：不填不是“信息缺失”而是整批 INSERT 撞 1048（create_user_id
                # cannot be null）——而失败发生在 flush，会话随之被打坏，连文档状态都落不下去
                create_user_id=create_user_id,
                create_by=create_by,
            )
            for d in drafts
        ]
        self._session.add_all(rows)
        await self._session.flush()  # 拿自增 id 作为 Milvus 主键（vector_id 由后续批回填）
        return [r.id for r in rows]

    async def attach_vectors(
        self,
        *,
        kb_id: int,
        document_id: int,
        chunk_ids: list[int],
        vectors: list[list[float]],
    ) -> None:
        if len(chunk_ids) != len(vectors):
            raise ValueError(f"向量条数({len(vectors)})与切片条数({len(chunk_ids)})不符")
        if not chunk_ids:
            return

        if kb_id not in self._ensured:
            await run_in_threadpool(vector_store.ensure_collection, kb_id, self._dim)
            self._ensured.add(kb_id)
        data = [
            {"chunk_id": cid, "doc_id": document_id, "vector": vec}
            for cid, vec in zip(chunk_ids, vectors, strict=True)
        ]
        # 失败直接向上抛：不整篇清旧，因为这一批之外的向量是已经付过账的检查点
        await run_in_threadpool(vector_store.upsert_vectors, kb_id, data)

        # 主键复用契约（vector_id == chunk_id）让回填退化成一条语句，不必逐行 CASE
        stmt = update(KbChunk).where(KbChunk.id.in_(chunk_ids)).values(vector_id=KbChunk.id)
        await self._session.execute(stmt)

    async def delete_document(self, *, kb_id: int, document_id: int) -> None:
        """按文档清向量 + 硬删切片行（重处理前置动作，缺失即静默）。

        行做物理删除而非软删：kb_chunks 对重处理场景本就按 document_id 重建，
        切片历史无审计价值，且 (document_id, chunk_index) 唯一约束不容旧行占位。
        """
        if vector_store.is_enabled():
            await run_in_threadpool(vector_store.delete_by_doc, kb_id, document_id)
        stmt = delete(KbChunk).where(KbChunk.document_id == document_id)
        await self._session.execute(stmt)
