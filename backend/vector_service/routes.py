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


class VisionExtractRequest(BaseModel):
    """整页/候选图的转写请求（chunk 侧 RemoteVisionExtractor 的对面）。

    png_b64：标准 base64（无 data: 前缀，前缀是 vector 侧拼进上游请求体的那一段）。
    max_length 是给 base64 文本长度设的天花板（≈15MB 原图）：它不是为了防外人——这条路
    已有内部 token——而是防一张异常大的渲染把 384m 的容器顶穿（解码后的字节与
    json 里的字符串同时存活）。
    page_no：只用于错误文案与日志定位，不进提示词（见 vector_service/vision 模块注释）。
    """

    png_b64: str = Field(..., min_length=8, max_length=20_000_000)
    page_no: int = Field(..., ge=1)


@router.get("/vision/status", summary="VLM 端点是否已登记（供 chunk 决定注不注入提取器）")
async def vision_status() -> dict[str, object]:
    """存在性查询，**不解密**：把“配了但解不开”留给真正要用的那一次调用去报。

    为什么需要这一跳：PdfParser 在解析开始前就要决定 scan_extractor 注不注入——那个 None
    直接决定了扫描页是走转写还是抛 ScannedPageError、文字密集的内容图是付费结构化还是停在
    OCR 占位块（见 chunk_service/parsers/pdf 的漏斗）。而 chunk 镜像没有 cryptography，
    解不了端点表里的密文，也拿不到这个域的 key 前缀——真值在本服务，就问本服务。

    只看行在不在而不用 get_active_endpoint：后者要跳进 decrypt_secret，把 SECRET_KEY 变更
    这类配置事故在这里抹平成“没配”，于是扫描件会静默停在占位块路径而不是报错。
    """
    from common.core.database import AsyncSessionLocal
    from common.services.vlm_config_service import VlmConfigService

    async with AsyncSessionLocal() as session:
        return {"configured": await VlmConfigService(session).has_any_endpoint()}


@router.post(
    "/vision/extract",
    summary="图片→Markdown（代 chunk 服务发一次带图 chat：本服务持有 VLM 凭据）",
)
async def vision_extract(payload: VisionExtractRequest) -> dict[str, object]:
    """解析侧的视觉转写入口：chunk 不装 cryptography、不读密文，所以由本服务代解代发。

    为什么不做成“整篇图一次传”的批量端点：提取器契约是逐图的（PdfParser 逐页/逐候选 await），
    而一张 200dpi 整页 PNG 就是 MB 量级——批量等于把 N 张图同时拉进本进程的内存，
    而本服务的 mem_limit 只有 384m。逐图另外两个好处：单图失败不牵连同篇其余页，
    以及上游限流时退避只挡住一张。

    错误归类与检索端点同口径：配置态（没选用端点/密文解不开）409，上游不可用 503。
    两者都不能返 2xx + 空串：空转写与“这页真的没字”在下游不可区分，会静默抹掉一页正文。
    """
    import base64
    import binascii

    from common.core.database import AsyncSessionLocal
    from vector_service.vision import VisionError, build_extractor_for_use

    try:
        png = base64.b64decode(payload.png_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise HTTPException(status_code=422, detail=f"png_b64 不是合法 base64：{exc}") from exc
    if not png:
        raise HTTPException(status_code=422, detail="png_b64 解码后为空")

    async with AsyncSessionLocal() as session:
        try:
            extractor = await build_extractor_for_use(session)
        except VisionError as exc:
            # 配置态：重试无用，该去设置页；与“对端现在忙”分开才不会被当成网络问题去查
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    try:
        md = await extractor.extract_markdown(png=png, page_no=payload.page_no)
    except VisionError as exc:
        # 上游/超时/形状异常/输出被截断：都是“现在不行”，不是调用方请求写错了
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    return {"page_no": payload.page_no, "markdown": md}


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
