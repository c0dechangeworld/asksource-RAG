"""VectorIndexer 实现：Milvus 写删 + MySQL 侧的 vector_id 回填（纯向量层，不碰切片行）。

契约要点（common/core/ingest_contract.VectorIndexer）：
- 只负责“向量”这一半：写一批向量（upsert）并回填对应行的 vector_id；MySQL 切片行的
  写入/清理由 chunk 服务的 KbChunkRepository.replace_from_drafts 负责——两半分属两个服务，
  本模块因此**只被 vector 服务装配**，chunk 服务与 api 服务都不该 import 它（省下 pymilvus）；
  写向量时顺带递上切片正文：那是 Milvus 原生 BM25 的输入列，不是多余副本（见 vector_store）；
- 重放幂等靠 upsert：续跑的定义就是“同一批重做”，chunk_id 复用 kb_chunks.id 作 Milvus 主键，
  故不需要每批预删，单批失败也不反向清整篇（那会销毁已付过账的批次）；
- vector_id 回填退化成一条 SET vector_id = id（主键复用契约的直接红利）；
- 旧向量清理是独立动作（delete_vectors）：重切后 chunk_id 全变，旧向量成孤儿，
  由 chunk 服务在触发时显式告知 purge_vectors=True 才清——续跑场景绝不能清。

阻塞式 pymilvus 调用统一经 run_in_threadpool 调度（同 tasks/kb_vector 约定）。
"""
from __future__ import annotations

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from vector_service import vector_store
from common.models.kb_chunk import KbChunk
from common.core.ingest_contract import VectorIndexer


class MilvusVectorIndexer(VectorIndexer):
    """一库一 collection 的向量写入器。dim 取建库时固化的 embedding_dim，由装配侧注入。"""

    def __init__(self, session: AsyncSession, *, dim: int) -> None:
        self._session = session
        self._dim = dim
        # 本作业内已 ensure 过的库：逐批写向量不该每批多一次 has_collection 往返
        self._ensured: set[int] = set()

    async def attach_vectors(
        self,
        *,
        kb_id: int,
        document_id: int,
        chunk_ids: list[int],
        vectors: list[list[float]],
        contents: list[str],
    ) -> None:
        if len(chunk_ids) != len(vectors):
            raise ValueError(f"向量条数({len(vectors)})与切片条数({len(chunk_ids)})不符")
        if len(chunk_ids) != len(contents):
            # 正文错位不报错、只静默污染 BM25 召回，所以条数必须在这一层就卡住
            raise ValueError(f"正文条数({len(contents)})与切片条数({len(chunk_ids)})不符")
        if not chunk_ids:
            return

        await self.ensure_ready(kb_id=kb_id)
        data = [
            {"chunk_id": cid, "doc_id": document_id, "vector": vec, "content": body}
            for cid, vec, body in zip(chunk_ids, vectors, contents, strict=True)
        ]
        # 失败直接向上抛：不整篇清旧，因为这一批之外的向量是已经付过账的检查点
        await run_in_threadpool(vector_store.upsert_vectors, kb_id, data)

        # 主键复用契约（vector_id == chunk_id）让回填退化成一条语句，不必逐行 CASE
        stmt = update(KbChunk).where(KbChunk.id.in_(chunk_ids)).values(vector_id=KbChunk.id)
        await self._session.execute(stmt)

    async def ensure_ready(self, *, kb_id: int) -> None:
        """把 collection 备好，并借此确认 Milvus 现在连得上（一作业一次，attach 复用结果）。

        幂等靠 self._ensured：探针问过一遍，首批 attach 就不再重复 has_collection 往返，
        所以正常路径下这个探针**不多花一次 RPC**——它只是把原本第一次 attach 里的那次
        确认提前到了掏 embedding 钱包之前。
        """
        if kb_id in self._ensured:
            return
        await run_in_threadpool(vector_store.ensure_collection, kb_id, self._dim)
        self._ensured.add(kb_id)

    async def delete_vectors(self, *, kb_id: int, document_id: int) -> None:
        """按 doc_id 标量清该文档的向量（只删向量，不动 MySQL 行）。缺失即静默。

        两个调用场景：① chunk 服务重切后通知 purge（旧 chunk_id 的向量已成孤儿）；
        ② 删文档（行由 api 侧软删，向量归本服务清）。两者都不需要 session，
        保留 session 只为与 attach_vectors 同源装配（同一个 indexer 实例）。
        """
        await run_in_threadpool(vector_store.delete_by_doc, kb_id, document_id)
