"""向量层副作用的后台任务（api 服务侧）：一律转调 vector 服务，post-commit 尽力而为。

api 服务不装 pymilvus——Milvus 的写/删出口已收敛到 vector 服务（见 vector_service/routes.py）。
本模块因此只剩一层壳：把已提交事务的副作用投出去，失败只记日志。

为什么仍然"尽力而为不抛"：MySQL 事务已提交、响应已生成，这里失败只应表现为日志里一条
warning，绝不能把一次已经成功的删除回报成 500（懒建语义的核心：向量层故障不拖垮主流程）。
孤儿向量不碍正确性——检索按 MySQL del_flag 过滤，留容量对账时清。
"""
from __future__ import annotations

import logging

from common.core import ingest_client

logger = logging.getLogger(__name__)


async def ensure_collection_for_kb(kb_id: int) -> None:
    """确保某库 collection 就绪（首次有文档入库时触发，对端幂等）。"""
    try:
        await ingest_client.ensure_kb_collection(kb_id)
    except Exception:  # noqa: BLE001 - 后台副作用失败仅告警，绝不向上抛
        logger.exception("请求建 collection 失败 kb_id=%s（将在写向量阶段重试）", kb_id)


async def drop_collection_for_kb(kb_id: int) -> None:
    """物理删除某库 collection（删库时触发）。"""
    try:
        await ingest_client.drop_kb_collection(kb_id)
    except Exception:  # noqa: BLE001 - 删除向量失败仅告警，交由对账/重试兜底
        logger.exception("请求删除 collection 失败 kb_id=%s", kb_id)


async def delete_vectors_for_doc(kb_id: int, document_id: int) -> None:
    """按文档清向量（删文档时触发）：与删库同款尽力而为。"""
    try:
        await ingest_client.delete_doc_vectors(kb_id, document_id)
    except Exception:  # noqa: BLE001 - 向量清理失败仅告警，绝不拖已提交的删除
        logger.exception("请求清理文档向量失败 kb_id=%s doc_id=%s", kb_id, document_id)
