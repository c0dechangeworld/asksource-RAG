"""知识库向量 collection 的后台维护任务。

均为 post-commit 尽力而为：MySQL 事务已提交、响应已生成，这里失败只记日志，
不影响已向用户返回的成功结果（懒建语义 B 的核心——向量层故障绝不拖垮主流程）。
阻塞式 pymilvus 调用统一经 run_in_threadpool 调度，避免占用事件循环。
"""
from __future__ import annotations

import logging

from starlette.concurrency import run_in_threadpool

from app.core import vector_store
from app.core.database import AsyncSessionLocal
from app.repositories.kb_repo import KnowledgeBaseRepository

logger = logging.getLogger(__name__)


async def ensure_collection_for_kb(kb_id: int) -> None:
    """确保某库 collection 就绪（首次有文档入库时触发，幂等）。"""
    if not vector_store.is_enabled():
        return
    try:
        # 后台任务用独立会话：请求事务已提交，此处只读取建库时固化的 embedding_dim
        async with AsyncSessionLocal() as session:
            kb = await KnowledgeBaseRepository(session).get_by_id(kb_id)
            dim = kb.embedding_dim if kb is not None else None
        if dim is None:  # 库已被删除，无需建 collection
            return
        await run_in_threadpool(vector_store.ensure_collection, kb_id, dim)
    except Exception:  # noqa: BLE001 - 后台副作用失败仅告警，绝不向上抛
        logger.exception("确保 collection 失败 kb_id=%s（将在写向量阶段重试）", kb_id)


async def drop_collection_for_kb(kb_id: int) -> None:
    """物理删除某库 collection（删库时触发，决策③）。"""
    if not vector_store.is_enabled():
        return
    try:
        await run_in_threadpool(vector_store.drop_collection, kb_id)
    except Exception:  # noqa: BLE001 - 删除向量失败仅告警，交由对账/重试兜底
        logger.exception("删除 collection 失败 kb_id=%s", kb_id)


async def delete_vectors_for_doc(kb_id: int, document_id: int) -> None:
    """按文档清向量（删文档时触发）：与删库同款 post-commit 尽力而为。

    collection 不存在/向量层未启用 → delete_by_doc 内部静默（幂等）；失败只告警，
    孤儿向量不碍正确性（检索按 MySQL del_flag 过滤），留容量对账时清。"""
    if not vector_store.is_enabled():
        return
    try:
        await run_in_threadpool(vector_store.delete_by_doc, kb_id, document_id)
    except Exception:  # noqa: BLE001 - 向量清理失败仅告警，绝不拖已提交的删除
        logger.exception("清理文档向量失败 kb_id=%s doc_id=%s", kb_id, document_id)
