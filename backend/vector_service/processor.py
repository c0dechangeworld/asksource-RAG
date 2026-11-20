"""vector 服务的作业体：③ 逐批嵌入 + 写 Milvus + 回填 vector_id → status=ready。

依赖子集由 vector_service/requirements.txt 强制：pymilvus + httpx + cryptography（解嵌入端点
存在库里的 api_key 密文）+ SQLAlchemy。**没有解析族，也没有 PyJWT / argon2-cffi**——解析侧的
重依赖与常驻 ~300MB 的 OCR 模型都不该出现在一个只在等 HTTP 的进程里。

本服务不解析、不切分，唯一的 MySQL 写是 vector_id 回填与状态推进：解析 OOM 与向量写入互不
牵连，正是拆分要拿的那一半收益。

- 检查点二天然是批级：一批的向量与它的 vector_id 同时提交，崩了只重付那一批；
- 每一批除了向量还递上切片正文（attach_vectors 的 contents）：混合检索的 BM25 分词住在
  Milvus 侧，输入列必须与向量同批同序写入（错位不报错，只会让两路召回答非所问）；
- 但"付了账却没落库"这一格靠探针（indexer.ensure_ready）堵：它排在一切向量层动作之前
  （包括 purge 的清孤儿），向量层整个不可用时停在花钱之前，而不是每篇白嵌一批；
- purge_vectors 只在上游**真的重切过**时为真，续跑绝不能清（那会销毁已经付过账的批次）；
- 降级契约：MILVUS_URI 未配置 → embedder=None，照样收尾 ready，行保持 vector_id NULL，
  日后配上 Milvus 重摄走复用分支只补向量；向量层已启用但嵌入端点缺失/维度不符 → 装配期
  显式报错置 failed，静默不写向量是检索质量陷阱。
- 必须与 api 服务同一个 SECRET_KEY：端点 api_key 是 Fernet 密文存在 system_settings，密钥
  派生自 SECRET_KEY，不一致就是"能连库但解不开密钥"。
"""
from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from common.core.ingest_contract import (
    VECTOR_IN_FLIGHT,
    Embedder,
    PipelineBase,
    VectorIndexer,
    _ERROR_MSG_MAX,
    chunks_fingerprint,
)
from common.models.kb_document import DocStatus

logger = logging.getLogger(__name__)

def build_embedder(*, model: str, dim: int, base_url: str, api_key: str) -> Embedder:
    """按选用的嵌入端点配置构造 Embedder（provider 注册表/.env 兜底已退役）。

    与 get_parser/get_splitter 对称：实现落在 vector_service/embedding；此处延迟委托。
    是否需要嵌入由装配侧（_run_vector_with_session）按向量层开关决定，未启用时不会调到这里。
    参数来自超管登记、密文存库的选用端点（embedding_config_service 解出整包）；
    本层不查库，取库职责在编排装配层。
    """
    from vector_service.embedding import build_embedder as _impl

    return _impl(model=model, dim=dim, base_url=base_url, api_key=api_key)


# ==================== vector 服务：③ 逐批嵌入 + 写 Milvus ====================
class VectorProcessor(PipelineBase):
    """把一篇文档尚未向量化的切片逐批嵌入、写进 Milvus 并回填 vector_id。

    唯一的 MySQL 写是 vector_id 回填与状态推进；不解析、不切分，因此依赖子集里没有
    pymupdf/rapidocr——解析 OOM 与向量写入互不牵连，正是拆分的收益。

    embedder=None 表示向量层未启用（装配侧按 MILVUS_URI 判定）：此时不写任何向量，
    直接收尾置 ready，行保持 vector_id NULL，日后配上 Milvus 重摄走复用分支只补向量。
    """

    def __init__(
        self, session: AsyncSession, *, embedder: Embedder | None, indexer: VectorIndexer
    ) -> None:
        super().__init__(session)
        self.embedder = embedder
        self.indexer = indexer

    async def run(self, *, document_id: int, purge_vectors: bool = False) -> None:
        """补完全篇欠账则 ready；purge_vectors 只在上游真的重切过时为真。"""
        doc = await self._load(document_id)
        if doc is None:
            return
        if doc.status in VECTOR_IN_FLIGHT:
            # 跨服务没有锁，靠这道状态准入防双跑；真撞上了多付一次 embedding 也不毁成果
            logger.warning("向量化跳过：文档 %s 已有作业在嵌（status=%s）", document_id, doc.status)
            return

        try:
            if doc.chunks_fingerprint != chunks_fingerprint(doc.file_hash):
                raise RuntimeError("没有可复用的切片，请先完成解析与切分")
            todo = await self.chunks.unvectorized(doc.id)
            doc.error_message = None
            doc.failed_step = None
            if self.embedder is None:
                await self._advance(doc, DocStatus.READY)
                logger.warning(
                    "向量层未启用，切片仅落 MySQL（检索不可用）: doc=%s 待嵌=%d",
                    document_id, len(todo),
                )
                return

            # 只要这一轮真的要碰向量层（有欠账要写，或有旧孤儿要清），就先在动手之前确认它连得上：
            # 一是 attach 排在 embed 之后，等它报错这一批已经付掉了；不探针的代价是"每篇各白嵌一批
            # + 用户每点一次重摄再白付一批"，探一下就归零。二是 purge 分支排在嵌入之前，而
            # delete_by_doc 里的 has_collection 同样写在 try 外，Milvus 整个不可用时它抛的是原始
            # grpc 错，直接落进 error_message 就是一串没有主语的技术噪声，用户看不出该去查什么。
            # 正常路径不多花 RPC（结果记进 indexer._ensured，首批 attach 直接复用）；未启用时
            # 向量层原语自带 no-op、压根不连 Milvus，所以探针留在 embedder 判定之后。
            if todo or purge_vectors:
                try:
                    await self.indexer.ensure_ready(kb_id=doc.kb_id)
                except Exception as exc:  # noqa: BLE001 - 探针的失败面统一就是"向量层现在不能用"
                    raise RuntimeError(
                        f"向量层不可用，已在动手之前停下（本轮未付任何 embedding）: {exc}"
                    ) from exc

            if purge_vectors:
                # 重切后 chunk_id 全变，旧向量已成孤儿；续跑绝不能清（那会销毁已付账批次）
                await self.indexer.delete_vectors(kb_id=doc.kb_id, document_id=doc.id)
            if not todo:
                await self._advance(doc, DocStatus.READY)
                logger.info("向量化无需补做：doc=%s 全部切片已入库", document_id)
                return

            await self._advance(doc, DocStatus.EMBEDDING)
            cursor = 0
            async for vectors in self.embedder.embed_batches([content for _, content in todo]):
                # 一个窗口切片同时供 id 与正文：两者必须来自同一批行、同一顺序，
                # 而“有序交付”是嵌入并发窗口那一轮钉住的契约（错位不会报错，只会静默脏召回）
                window = todo[cursor : cursor + len(vectors)]
                await self.indexer.attach_vectors(
                    kb_id=doc.kb_id,
                    document_id=doc.id,
                    chunk_ids=[cid for cid, _ in window],
                    vectors=vectors,
                    contents=[body for _, body in window],
                )
                cursor += len(vectors)
                # 检查点二（批级）：这一批的请求与 vector_id 同时成立，下一轮不再重付
                await self._session.commit()

            await self._advance(doc, DocStatus.READY)
            logger.info("向量化完成：doc=%s 本轮补 %d 片", document_id, cursor)
        except Exception as exc:  # noqa: BLE001 - 任何异常都归置 failed，绝不穿抛
            logger.exception("向量化失败：doc=%s", document_id)
            # 本处理器只可能败在向量化段（指纹拦截、向量层探针、嵌入、写 Milvus），
            # 所以阶段直接声明而不靠推：失败时 status 未必已经进到 embedding（探针就拦在之前）
            await self._mark_failed(doc, exc, step=DocStatus.EMBEDDING)


async def run_vector_pipeline(
    document_id: int, *, purge_vectors: bool = False, session: AsyncSession | None = None
) -> None:
    """vector 服务的作业入口：装配 embedder/indexer → 驱动 VectorProcessor。

    本链**不得触及 parsers / splitters / ocr**：那是 chunk 服务的依赖子集。
    purge_vectors 由上游透传：只有真的重切过才清旧向量，续跑绝不能清。
    """
    if session is not None:
        await _run_vector_with_session(session, document_id, purge_vectors)
        return

    from common.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as own:
        try:
            await _run_vector_with_session(own, document_id, purge_vectors)
        except Exception:  # noqa: BLE001 - 后台末道防线
            logger.exception("向量化作业异常：doc=%s", document_id)


async def build_embedder_for_kb(session: AsyncSession, *, dim: int) -> Embedder:
    """按该库固化的维度校验并构造当前选用的嵌入端点；装配失败就地抛错。

    摄取与检索必须同源：两边各自读一遍端点就会长出一套“嵌得进去查不出来”的组合（典型
    是建库后换了不同维度的端点）。维度拦截就那一份文案，两条链路共用。
    端点配置唯一来源：超管登记并选用的嵌入端点（地址/模型/key 整包 DB 密文解出）。
    """
    from common.services.embedding_config_service import EmbeddingConfigService

    ep = await EmbeddingConfigService(session).get_active_endpoint()
    if ep is None:
        raise RuntimeError(
            "未配置嵌入端点：请管理员在“设置 → AI 服务配置”登记并选用后重新摄取"
        )
    if ep.get("dim") != dim:
        # 建库后换错端点（维度不同）在这里显式拦截，而非到首批向量校验才炸
        raise RuntimeError(
            f"当前选用的嵌入端点维度（{ep.get('dim')}）与该库固化维度"
            f"（{dim}）不符，请切换回匹配端点后重新摄取"
        )
    return build_embedder(
        model=ep["model"], dim=dim, base_url=ep["base_url"], api_key=ep["api_key"]
    )


async def _run_vector_with_session(
    session: AsyncSession, document_id: int, purge_vectors: bool
) -> None:
    """装配向量侧适配器并驱动一次向量化。装配失败（缺端点/维度不符）置 failed。"""
    from vector_service import vector_store
    from vector_service.indexer import MilvusVectorIndexer
    from common.repositories.kb_repo import KbDocumentRepository, KnowledgeBaseRepository

    doc = await KbDocumentRepository(session).get_by_id(document_id)
    if doc is None:
        logger.warning("向量化跳过：文档 %s 不存在或已删除", document_id)
        return
    kb = await KnowledgeBaseRepository(session).get_by_id(doc.kb_id)
    if kb is None:  # 库已软删（正常情况下文档行也应已删，防窗口）
        logger.warning("向量化跳过：文档 %s 所属库 %s 不存在", document_id, doc.kb_id)
        return

    try:
        # 向量层启用才需要 embedder；未启用降级为“只落行，vector_id NULL”（仍收尾 ready）
        embedder = None
        if vector_store.is_enabled():
            embedder = await build_embedder_for_kb(session, dim=kb.embedding_dim)
        indexer = MilvusVectorIndexer(session, dim=kb.embedding_dim)
    except Exception as exc:  # noqa: BLE001 - 装配期失败对用户可见地落在文档上，而非只进日志
        logger.warning("向量化装配失败：doc=%s (%s)", document_id, exc)
        doc.status = DocStatus.FAILED
        doc.failed_step = DocStatus.EMBEDDING.value
        doc.error_message = str(exc)[:_ERROR_MSG_MAX]
        await session.commit()
        return

    processor = VectorProcessor(session, embedder=embedder, indexer=indexer)
    await processor.run(document_id=document_id, purge_vectors=purge_vectors)
