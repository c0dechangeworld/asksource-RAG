"""vector 服务的路由：接收向量化作业 + 代管 Milvus 的维护动作。只接受内部调用。

完整路径 = /vector(服务) + /v1(本服务版本) + 端点。

设计要点：**接收即返回**。嵌入是网络 IO 密集且耗时不可控（几百到几千批），把它放在请求
周期内会让上游 chunk 服务白等一条长连接，也让"发完就走"的触发语义变成同步等待。真正的
逐批作业由 BackgroundTasks 在响应之后跑，进度靠文档 status 供轮询。

Milvus 未启用（MILVUS_URI 空）时维护类端点一律报告 no-op 成功：api 侧的语义本就是
"没配向量层就当这件事做完了"，在这里回 4xx 会把一次正常的删文档变成用户看得见的报错。
检索端点不适用这条：它不返 no-op 成功而是空结果，语义上“没得查”确实就是空。

本服务唯一的读路径是下面的混合召回端点：它只返 (chunk_id, document_id, score)，**不返正文**。
Milvus 里那份 content 只是 BM25 的索引副本，展示与送给 LLM 的正文归回 MySQL 取（api 侧负
责，并记得过滤 vector_id IS NOT NULL）。本服务因此仍是向量层的唯一出口。
"""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, status
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from common.core.config import settings
from vector_service import vector_store

# 路径与 common/core/ingest_client.py 的调用侧同源，改一边必须改另一边
router = APIRouter(prefix="/vector/v1", tags=["vector"])


class EmbedRequest(BaseModel):
    """向量化触发参数。

    purge_vectors：上游**真的重切过**时为真，此时旧 chunk_id 的向量已成孤儿，先清再写。
    续跑（复用已落切片）必须传 False——清了就等于把已经付过账的批次销毁，那正是拆分前
    反复踩过的坑（见 vector_indexer 模块注释）。
    """

    purge_vectors: bool = False


class SearchRequest(BaseModel):
    """混合召回入参。

    top_k 不传就用服务端的 retrieval_top_k；上限抬到候选集大小没意义（两路各取 candidate
    条去融合，要得比它多只会让返回数少于请求数），故在端点里夹到 candidate。
    query 给长度上限：它是直接要进嵌入请求的文本，不该让一个异常长的 body 去撞上游。
    """

    query: str = Field(..., min_length=1, max_length=2000)
    top_k: int | None = Field(None, ge=1)


@router.post(
    "/documents/{doc_id}/embed",
    status_code=status.HTTP_202_ACCEPTED,
    summary="受理向量化作业（接收即返回）",
)
async def embed_document(
    doc_id: int, payload: EmbedRequest, background_tasks: BackgroundTasks
) -> dict[str, object]:
    """登记向量化作业后立即返回；逐批嵌入与 vector_id 回填在响应之后跑。"""
    from common.core.database import AsyncSessionLocal
    from common.repositories.kb_repo import KbDocumentRepository
    from vector_service.processor import run_vector_pipeline

    async with AsyncSessionLocal() as session:
        if await KbDocumentRepository(session).get_by_id(doc_id) is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="文档不存在或已删除"
            )

    background_tasks.add_task(run_vector_pipeline, doc_id, purge_vectors=payload.purge_vectors)
    return {"document_id": doc_id, "purge_vectors": payload.purge_vectors}


@router.post(
    "/bases/{kb_id}/collection",
    summary="确保某库 collection 就绪（懒建，幂等）",
)
async def ensure_collection(kb_id: int) -> dict[str, object]:
    """首次有文档入库时由 api 服务转调。dim 从建库时固化的那一列读，不猜。"""
    if not vector_store.is_enabled():
        return {"enabled": False}
    from common.core.database import AsyncSessionLocal
    from common.repositories.kb_repo import KnowledgeBaseRepository

    async with AsyncSessionLocal() as session:
        kb = await KnowledgeBaseRepository(session).get_by_id(kb_id)
    if kb is None:  # 库已被删除，无需建 collection
        return {"enabled": True, "created": False}
    await run_in_threadpool(vector_store.ensure_collection, kb_id, kb.embedding_dim)
    return {"enabled": True, "created": True}


@router.delete(
    "/bases/{kb_id}/collection",
    summary="物理删除某库 collection（删库时触发）",
)
async def drop_collection(kb_id: int) -> dict[str, object]:
    if not vector_store.is_enabled():
        return {"enabled": False}
    await run_in_threadpool(vector_store.drop_collection, kb_id)
    return {"enabled": True}


@router.delete(
    "/documents/{doc_id}/vectors",
    summary="按文档清向量（删文档时触发）",
)
async def delete_doc_vectors(
    doc_id: int, kb_id: int = Query(..., description="向量按库分 collection，必须给库号")
) -> dict[str, object]:
    """只清向量，不动 MySQL 行（行的软删归 api 服务）。缺失即静默，天然幂等。"""
    if not vector_store.is_enabled():
        return {"enabled": False}
    await run_in_threadpool(vector_store.delete_by_doc, kb_id, doc_id)
    return {"enabled": True}


@router.post(
    "/bases/{kb_id}/search",
    summary="混合召回（dense + BM25）：只返 id 与分数，不返正文",
)
async def search_kb(kb_id: int, payload: SearchRequest) -> dict[str, object]:
    """一次查询 = 一个 dense 向量 + 一句原文，两路各取 candidate 条后 RRF 融合留 top_k。

    为什么本端点不包成 api 侧的对外接口：没有消费方的 client 函数就是死代码，问答那一轮
    再加。现在的交付物是一个可 curl 验收（带 X-Internal-Token）的召回入口。
    """
    if not vector_store.is_enabled():
        return {"enabled": False, "results": []}
    if not payload.query.strip():
        # min_length 挡不住全是空白：那串东西进了分词器什么也匹配不上，不如直接拒
        # 422 用裸数字：starlette 的 HTTP_422_UNPROCESSABLE_ENTITY 已弃用，且全项目一致
        raise HTTPException(status_code=422, detail="查询文本不能为空")

    from common.core.database import AsyncSessionLocal
    from common.repositories.kb_repo import KnowledgeBaseRepository
    from vector_service.embedding import EmbeddingError
    from vector_service.processor import build_embedder_for_kb

    async with AsyncSessionLocal() as session:
        kb = await KnowledgeBaseRepository(session).get_by_id(kb_id)
        if kb is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="知识库不存在或已删除"
            )
        try:
            # 维度拦截与摄取同源：端点不对就挡在嵌之前，而不是拿新空间的向量去查老空间
            embedder = await build_embedder_for_kb(session, dim=kb.embedding_dim)
        except RuntimeError as exc:
            # 没配端点 / 维度与本库不符：都是配置态问题，409 + 原文案（直接穿出去就是 500 traceback）
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    try:
        dense = (await embedder.embed([payload.query]))[0]
    except EmbeddingError as exc:
        # 查询侧嵌入失败与向量层查不了同一归类：上游/依赖的问题，不是调用方请求写错了
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"查询向量化失败：{exc}",
        ) from exc
    k = min(payload.top_k or settings.retrieval_top_k, settings.retrieval_candidate_k)
    try:
        hits = await run_in_threadpool(
            vector_store.hybrid_search,
            kb_id,
            dense=dense,
            query_text=payload.query,
            k=k,
            candidate=settings.retrieval_candidate_k,
            rrf_k=settings.retrieval_rrf_k,
        )
    except vector_store.VectorStoreError as exc:
        # 向量层查不到是依赖不可用，不是用户请求写错了；503 与 4xx 分开才不会让人去改查询
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return {
        "enabled": True,
        "results": [
            {"chunk_id": cid, "document_id": did, "score": score}
            for cid, did, score in hits
        ],
    }
