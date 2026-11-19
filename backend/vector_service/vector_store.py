"""Milvus 向量层封装：一库一 collection，懒建 + 物理 drop。

设计契约（与知识库表结构决策对齐）：
- collection 名 = f"{prefix}{kb_id}"，kb_id 为 MySQL 自增主键(永不复用)，天然稳定唯一。
- 懒建(B)：ensure_collection 幂等，由"首次有文档入库/写向量前"调用；建库本身不触碰 Milvus。
- 物理 drop(决策③)：删库即 drop_collection 回收向量空间(与 MySQL 软删并存：元数据留、向量走)。
- 降级：MILVUS_URI 为空 → 视为向量层未启用，所有操作优雅 no-op，保证纯 MySQL 开发链路可跑。
- 后端形态：Milvus Standalone（独立服务器），URI 必为 http(s)://；无 milvus-lite（已下线）。

每库 schema 一致，dim 取建库时固化的 knowledge_bases.embedding_dim：
- chunk_id INT64 主键：直接复用 kb_chunks.id，故 MySQL 侧 vector_id 退化为"是否已入库"标志位
- vector   FLOAT_VECTOR(dim)：COSINE 度量(DashScope text-embedding-v3)
- doc_id   INT64：删文档时按 doc_id 标量清理

注意：pymilvus 客户端为同步阻塞实现。本模块函数均为同步，调用方(后台任务)应经
run_in_threadpool 调度，避免阻塞事件循环。
"""
from __future__ import annotations

import logging
import threading

from common.core.config import settings

logger = logging.getLogger(__name__)

_client = None
_lock = threading.Lock()


class VectorStoreError(Exception):
    """向量层操作失败（Milvus 不可用 / 建删集合异常）。"""


def is_enabled() -> bool:
    """向量层是否启用：以 MILVUS_URI 是否配置为准。"""
    return bool(settings.milvus_uri)


def collection_name(kb_id: int) -> str:
    return f"{settings.milvus_collection_prefix}{kb_id}"


def _get_client():
    """懒加载单例 MilvusClient；未启用返回 None。双重检查加锁防并发重复建连。"""
    global _client
    if not is_enabled():
        return None
    if _client is None:
        with _lock:
            if _client is None:
                # 延迟导入：未启用向量层时完全不加载 pymilvus，保持轻量启动
                # （注：pymilvus import 时会 load_dotenv 把 MILVUS_URI 当默认 http 连接解析；
                #   现在 URI 只会是合法的 http(s):// 形态，不再有 lite 文件路径抛 Illegal uri 的问题）
                from pymilvus import MilvusClient

                kwargs: dict[str, str] = {"uri": settings.milvus_uri}
                if settings.milvus_token:
                    kwargs["token"] = settings.milvus_token
                _client = MilvusClient(**kwargs)
                logger.info("Milvus 客户端已连接: %s", settings.milvus_uri)
    return _client


def ensure_collection(kb_id: int, dim: int) -> None:
    """幂等确保某库 collection 存在（已存在则直接返回）。同步阻塞，供线程池调度。"""
    client = _get_client()
    if client is None:
        return
    name = collection_name(kb_id)
    if client.has_collection(name):
        return

    from pymilvus import DataType

    schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("chunk_id", DataType.INT64, is_primary=True)
    schema.add_field("vector", DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field("doc_id", DataType.INT64)
    index_params = client.prepare_index_params()
    index_params.add_index("vector", index_type="FLAT", metric_type="COSINE")
    try:
        client.create_collection(name, schema=schema, index_params=index_params)
        logger.info("已创建 collection：%s (dim=%d)", name, dim)
    except Exception as exc:  # noqa: BLE001 - 并发下可能被别的请求抢先建好，需二次确认
        if client.has_collection(name):
            return
        raise VectorStoreError(f"创建 collection {name} 失败: {exc}") from exc


def drop_collection(kb_id: int) -> None:
    """物理删除某库 collection（不存在则忽略）。同步阻塞。"""
    client = _get_client()
    if client is None:
        return
    name = collection_name(kb_id)
    if not client.has_collection(name):
        return
    client.drop_collection(name)
    logger.info("已删除 collection：%s", name)


def upsert_vectors(kb_id: int, rows: list[dict]) -> None:
    """批量写入实体并 flush（保证写后即可检索）。同步阻塞。

    用 upsert 而非 insert：chunk_id 复用 kb_chunks.id（主键非自增），upsert 让“同一批重放”
    天然幂等——断点续跑时上一轮可能已把这批 id 写进了 Milvus 却没来得及回填 MySQL 的
    vector_id，重放只会覆盖而不会留下同主键的重复实体（那会在 top-k 里制造近重复）。
    因此写失败时也不必反向清残留：下一轮重跑同一批自然把它抹平。

    rows 由调用方按 schema 构造：{"chunk_id": int, "doc_id": int, "vector": list[float]}
    ——chunk_id 直接复用 kb_chunks.id（主键非自增，见模块 docstring）。
    未启用向量层或 rows 为空 → no-op；写入失败抛 VectorStoreError（编排层负责置 failed）。
    """
    client = _get_client()
    if client is None or not rows:
        return
    name = collection_name(kb_id)
    try:
        client.upsert(name, rows)
        # server 侧显式 flush：Milvus 默认周期性落盘，不 flush 则新向量短时间查不到
        client.flush(name)
    except Exception as exc:
        raise VectorStoreError(f"写入向量到 collection {name} 失败: {exc}") from exc


def delete_by_doc(kb_id: int, document_id: int) -> None:
    """按 doc_id 标量删除该文档向量（删文档/重处理前置动作）。同步阻塞。

    未启用或 collection 不存在 → 静默（幂等，与契约“缺失即静默”一致）。
    """
    client = _get_client()
    if client is None:
        return
    name = collection_name(kb_id)
    if not client.has_collection(name):
        return
    try:
        client.delete(name, filter=f"doc_id == {document_id}")
    except Exception as exc:
        raise VectorStoreError(f"清理 collection {name} 中 doc_id={document_id} 向量失败: {exc}") from exc
