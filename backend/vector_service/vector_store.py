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
- content  VARCHAR(enable_analyzer)：BM25 的正文列，同时是 sparse_vector 的唯一来源
- sparse_vector SPARSE_FLOAT_VECTOR：BM25 Function 从 content 服务端生成，**写入方不能自填**

混合检索因此把正文又存了一份进 Milvus，这不是取舍而是原生 BM25 的硬要求：Function 的输入列必须
在 schema 里，实测省略 content 直接拒写("Insert missed an field `content`")，手动塞
sparse_vector 同样被拒("unexpected function output field")，而无 Function 的裸稀疏列压根不许用
BM25 度量。省这份冗余的唯一办法是把全文检索搬出 Milvus，代价见 deploy/README.md 检索那一节。
正文只在**读路径**回 MySQL 取(hybrid_search 不返回 content)，Milvus 那份是索引副本。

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
    """向量层操作失败（Milvus 不可用 / 建删集合异常 / 已有 collection 的 schema 不匹配）。"""


# 字段名集中一处：schema 定义、写入 payload、检索请求三边都从这里取名，不许飘
DENSE_FIELD = "vector"
SPARSE_FIELD = "sparse_vector"
TEXT_FIELD = "content"
DOC_FIELD = "doc_id"
# BM25 Function 的名字只需在 schema 内唯一，不参与任何调用点
BM25_FUNCTION = "content_bm25"
# Milvus VARCHAR 的 max_length 按**字节**算(上限 65535)，而 kb_chunks.content 是 MEDIUMTEXT：
# 一个汉字 3 字节，超限行不截断就是整批 upsert 失败。留余量是因为 server 还按整行算账。
TEXT_MAX_BYTES = 60_000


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


def _clip_utf8(text: str, limit: int = TEXT_MAX_BYTES) -> str:
    """按字节上限截断且不留半个汉字：先按字节切，再丢掉尾部那个残缺码点。

    不能先 `text[:n]` 再 encode：那是按字符数截，一个汉字算三个字节，照样能撞穿 max_length。
    """
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", errors="ignore")


def _schema_problems(fields: dict[str, dict], dim: int) -> list[str]:
    """比对已存在的 collection 与当前代码期望的 schema，返人话问题清单（空列表 = 可用）。

    只看“稀疏列与正文列在不在、维度对不对”这三件会静默出错的事：Function 绑定无法事后补，
    缺列就是写不进去或检不出来；维度不符则老向量与新端点根本不在同一空间。
    """
    problems: list[str] = []
    if SPARSE_FIELD not in fields:
        problems.append(f"缺 {SPARSE_FIELD}（BM25 稀疏列）")
    if TEXT_FIELD not in fields:
        problems.append(f"缺 {TEXT_FIELD}（BM25 分词正文列）")
    actual = ((fields.get(DENSE_FIELD) or {}).get("params") or {}).get("dim")
    if actual is not None and int(actual) != dim:
        problems.append(f"{DENSE_FIELD} 维度为 {actual}、与本库固化的 {dim} 不符")
    return problems


def ensure_collection(kb_id: int, dim: int) -> None:
    """幂等确保某库 collection 存在且 schema 可用（已存在则做校验）。同步阻塞，供线程池调度。

    已存在的 collection 不再“命中即返回”：schema 演进过一次，老库不校验就会静默缺字段，
    直到首次 upsert/search 才在 server 侧报出一串看不懂的技术噪声（而 BM25 的 Function 绑定
    只能在 create_collection 时定义，代码永远无法就地补上）。校验不过就抛错并把修复三步
    写进文案，比写坏一批检不出来的实体便宜。
    """
    client = _get_client()
    if client is None:
        return
    name = collection_name(kb_id)
    if client.has_collection(name):
        fields = {f["name"]: f for f in client.describe_collection(name).get("fields", [])}
        if problems := _schema_problems(fields, dim):
            raise VectorStoreError(
                f"collection {name} 与当前检索 schema 不符（{'；'.join(problems)}）；"
                f"BM25 的 Function 绑定只能建表时定义，无法就地补列。修复三步："
                f"drop 该库 collection → UPDATE kb_chunks SET vector_id = NULL WHERE kb_id = {kb_id}"
                f" → 重新摄取（不清 vector_id 会让续跑判定为“无欠账”，Milvus 从此空着且照不出来）"
            )
        return

    from pymilvus import DataType, Function, FunctionType

    schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
    schema.add_field("chunk_id", DataType.INT64, is_primary=True)
    schema.add_field(DENSE_FIELD, DataType.FLOAT_VECTOR, dim=dim)
    schema.add_field(DOC_FIELD, DataType.INT64)
    # 中文必须显式指定 chinese 分词器（内建 jieba）：默认的 standard 按 unicode 切，
    # 对中文等于不切，BM25 会退化到近乎无效；ik 更细但要服务端装插件
    schema.add_field(
        TEXT_FIELD,
        DataType.VARCHAR,
        max_length=TEXT_MAX_BYTES,
        enable_analyzer=True,
        analyzer_params={"type": "chinese"},
    )
    schema.add_field(SPARSE_FIELD, DataType.SPARSE_FLOAT_VECTOR)
    schema.add_function(
        Function(
            name=BM25_FUNCTION,
            function_type=FunctionType.BM25,
            input_field_names=[TEXT_FIELD],
            output_field_names=[SPARSE_FIELD],
        )
    )
    index_params = client.prepare_index_params()
    index_params.add_index(DENSE_FIELD, index_type="FLAT", metric_type="COSINE")
    index_params.add_index(
        SPARSE_FIELD, index_type="SPARSE_INVERTED_INDEX", metric_type="BM25"
    )
    try:
        client.create_collection(name, schema=schema, index_params=index_params)
        logger.info("已创建 collection：%s (dim=%d、dense+BM25)", name, dim)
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

    rows 由调用方按 schema 构造：{"chunk_id": int, "doc_id": int, "vector": list[float],
    "content": str}——chunk_id 直接复用 kb_chunks.id（主键非自增，见模块 docstring）；
    **content 必给**：它是 BM25 那一路的唯一来源，没有 nullable/default，缺了就是整批拒写。
    本函数只负责把它装得下（按字节截断），不管正文从哪来。
    未启用向量层或 rows 为空 → no-op；写入失败抛 VectorStoreError（编排层负责置 failed）。
    """
    client = _get_client()
    if client is None or not rows:
        return
    name = collection_name(kb_id)
    # 字节上限是 Milvus 的硬约束，所以截断住在这一层：上游（indexer）不必知道 TEXT_MAX_BYTES
    payload = [{**row, TEXT_FIELD: _clip_utf8(row[TEXT_FIELD])} for row in rows]
    try:
        client.upsert(name, payload)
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


def hybrid_search(
    kb_id: int,
    *,
    dense: list[float],
    query_text: str,
    k: int,
    candidate: int,
    rrf_k: int,
) -> list[tuple[int, int, float]]:
    """混合召回：dense + BM25 两路各取 candidate 条，RRF 融合后留前 k 条。

    返 [(chunk_id, document_id, score)]，**不返正文**：Milvus 那份 content 只是索引副本，
    展示与送给 LLM 的正文必须回 MySQL 取（回时记得过滤 vector_id IS NOT NULL，那里存着
    “Milvus 已有行但 MySQL 未回填”的窗口）。

    融合选 RRF 而不是加权和：BM25 分数无上界、COSINE 在 0~1，两者量级不可比，只名次可比。
    稀疏那一路递的是**原始查询文本**：分词与查询侧 BM25 编码都在 server 的 Function 上做。
    未启用、collection 不存在 → 空列表不抛错：没摄过的库检索就该是空结果。
    """
    client = _get_client()
    if client is None:
        return []
    name = collection_name(kb_id)
    try:
        exists = client.has_collection(name)
    except Exception as exc:  # noqa: BLE001 - 问不到存在性就是连不上，不能当成“没建过”
        raise VectorStoreError(f"查询 collection {name} 失败: {exc}") from exc
    if not exists:
        return []

    from pymilvus import AnnSearchRequest, RRFRanker

    requests = [
        AnnSearchRequest(
            data=[dense], anns_field=DENSE_FIELD,
            param={"metric_type": "COSINE"}, limit=candidate,
        ),
        AnnSearchRequest(
            data=[query_text], anns_field=SPARSE_FIELD,
            param={"metric_type": "BM25"}, limit=candidate,
        ),
    ]
    try:
        hits = client.hybrid_search(
            name, requests, ranker=RRFRanker(rrf_k), limit=k, output_fields=[DOC_FIELD]
        )
    except Exception as exc:
        raise VectorStoreError(f"在 collection {name} 上混合检索失败: {exc}") from exc
    return [
        (int(hit["chunk_id"]), int(hit["entity"][DOC_FIELD]), float(hit["distance"]))
        for hit in (hits[0] if hits else [])
    ]
