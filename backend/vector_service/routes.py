"""vector 服务的路由：接收向量化作业 + 代管 Milvus 的维护动作。只接受内部调用。

完整路径 = /vector(服务) + /v1(本服务版本) + 端点。

设计要点：**接收即返回**。嵌入是网络 IO 密集且耗时不可控（几百到几千批），把它放在请求
周期内会让上游 chunk 服务白等一条长连接，也让"发完就走"的触发语义变成同步等待。真正的
逐批作业由 BackgroundTasks 在响应之后跑，进度靠文档 status 供轮询。

Milvus 未启用（MILVUS_URI 空）时维护类端点一律报告 no-op 成功：api 侧的语义本就是
"没配向量层就当这件事做完了"，在这里回 4xx 会把一次正常的删文档变成用户看得见的报错。
"""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, status
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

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
