"""跨服务调用客户端：api → chunk → vector 的触发与向量清理（全走 HTTP）。

契约刻意薄到**只传 ID**：切片正文已经在 MySQL 里（那就是 chunk 服务的产物），跨进程再搬
一遍几十 MB JSON 等于把刚隔离掉的内存问题原样搬到对端；而且指纹续跑、unvectorized 查询、
upsert 幂等这一整套机制都建立在"切片已在库里"这个前提上。传 ID 也因此才可能"接收即 202"。

为什么是 REST 而不是 gRPC：这里的调用形态是"传几个 ID、发完就走、低频、内网"，gRPC 的
三项收益（流式、强 schema、高 QPS）一项都用不上，代价却是 protobuf 编译链路与一套新增
运行时依赖。两个服务本来就是 FastAPI，多一个 httpx POST 是最便宜的选择。

失败一律抛 IngestServiceError 而不是静默：触发丢了一篇文章就不会有人再推它，静默的后果
是"文档莫名停在 chunked"，比一次显式报错难查得多。调用方要么转成用户可见的错误，要么
把它落在文档的 error_message 上（见 ChunkProcessor._handoff）。
"""
from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from common.core.config import settings
from common.core.internal_auth import INTERNAL_TOKEN_HEADER

logger = logging.getLogger(__name__)

# 响应体摘要长度：报错时带上游原文便于排查，但不打算把整页 HTML 塞进 error_message(512)
_DETAIL_MAX = 200


class IngestServiceError(RuntimeError):
    """跨服务调用失败（未配置地址、连不上、非 2xx）。消息面向用户可读，故不带堆栈。"""


def _headers() -> dict[str, str]:
    token = settings.internal_api_token
    return {INTERNAL_TOKEN_HEADER: token} if token else {}


async def _call(method: str, url: str, *, json_body: dict[str, Any] | None = None) -> None:
    """发一次内部调用，非 2xx / 传输失败统一转 IngestServiceError（带对端摘要）。

    每次新建 client 而不共享连接池：这些调用是"一篇文档几次"的量级，池化省不下什么，
    却要多管一层生命周期（事件循环按 loop 绑定、测试里每个 asyncio.run 都是新 loop）。
    """
    if not url:
        raise IngestServiceError("对端服务地址未配置")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(settings.internal_call_timeout_seconds)
        ) as client:
            resp = await client.request(method, url, json=json_body, headers=_headers())
            resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = (exc.response.text or "")[:_DETAIL_MAX]
        raise IngestServiceError(
            f"{method} {url} 返回 {exc.response.status_code}：{detail}"
        ) from exc
    except httpx.HTTPError as exc:  # 连接被拒/超时/DNS：对端没起来是这里最常见的形态
        raise IngestServiceError(f"{method} {url} 调用失败：{exc}") from exc


# ==================== api → chunk 服务 ====================
async def trigger_chunk(document_id: int) -> None:
    """把一篇文档推进解析切分队列（对端接收即返回，不等切完）。

    路径与 chunk_service/routes.py 同源，改一边必须改另一边。
    """
    base = settings.chunk_service_url.rstrip("/")
    if not base:
        raise IngestServiceError("未配置 CHUNK_SERVICE_URL，无法发起摄取")
    await _call("POST", f"{base}/chunk/v1/documents/{document_id}/process")


# ==================== chunk 服务 → vector 服务 ====================
async def trigger_vector(document_id: int, purge_vectors: bool) -> None:
    """通知对端"切片已就绪，可以嵌入了"；purge_vectors 只在上游真的重切过时为真。"""
    base = settings.vector_service_url.rstrip("/")
    if not base:
        raise IngestServiceError("未配置 VECTOR_SERVICE_URL，无法触发向量化")
    await _call(
        "POST",
        f"{base}/vector/v1/documents/{document_id}/embed",
        json_body={"purge_vectors": purge_vectors},
    )


def vector_trigger() -> "Callable[[int, bool], Awaitable[None]] | None":
    """给 ChunkProcessor 的下游回调；**未配置 vector 地址时返回 None**。

    None 不是"调用会失败"而是"这条链路根本没有下游"：ChunkProcessor 据此就地收尾置
    ready，等价于拆分前"向量层未启用、切片只落 MySQL"的降级语义——本地只跑一个进程时
    摄取链路照旧完整可用，不会凭空多出一堆卡在 chunked 的文档。
    """
    if not settings.vector_service_url.strip():
        return None
    return trigger_vector


# ==================== api → vector 服务（Milvus 出口收敛在 vector 侧）====================
# api 服务不装 pymilvus：删库/删文档的向量清理、懒建 collection 一律转调对端。
# 语义与拆分前的 tasks/kb_vector.py 一致——post-commit 尽力而为，失败只告警不拖主流程。
async def ensure_kb_collection(kb_id: int) -> None:
    """确保某库 collection 就绪（首次有文档入库时触发，对端幂等）。"""
    base = settings.vector_service_url.rstrip("/")
    if not base:
        logger.info("向量服务未配置，跳过懒建 collection：kb_id=%s", kb_id)
        return
    await _call("POST", f"{base}/vector/v1/bases/{kb_id}/collection")


async def drop_kb_collection(kb_id: int) -> None:
    """物理删除某库 collection（删库时触发）。"""
    base = settings.vector_service_url.rstrip("/")
    if not base:
        return
    await _call("DELETE", f"{base}/vector/v1/bases/{kb_id}/collection")


async def delete_doc_vectors(kb_id: int, document_id: int) -> None:
    """按文档清向量（删文档时触发）。孤儿向量不碍正确性，失败留容量对账时清。"""
    base = settings.vector_service_url.rstrip("/")
    if not base:
        return
    await _call("DELETE", f"{base}/vector/v1/documents/{document_id}/vectors?kb_id={kb_id}")
