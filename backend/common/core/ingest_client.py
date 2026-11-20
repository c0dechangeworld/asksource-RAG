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

import base64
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


async def _call_json(
    url: str,
    *,
    method: str = "POST",
    json_body: dict[str, Any] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """发一次**需要读响应体**的内部调用，返回解析后的 JSON。

    与 _call 分写而不是给它加个 return_json 开关：触发类调用返回 202 且无人关心
    body，把两种错误语义挤进一个函数只会让"没 body 算不算失败"这种问题变得说不清。
    method 默认 POST（本模块绝大多数读体调用都是 POST body），GET 只有状态查询一例。
    """
    if not url:
        raise IngestServiceError("对端服务地址未配置")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout or settings.internal_call_timeout_seconds)
        ) as client:
            resp = await client.request(method, url, json=json_body, headers=_headers())
            resp.raise_for_status()
    except httpx.HTTPStatusError as exc:
        detail = (exc.response.text or "")[:_DETAIL_MAX]
        raise IngestServiceError(f"{method} {url} 返回 {exc.response.status_code}：{detail}") from exc
    except httpx.HTTPError as exc:
        raise IngestServiceError(f"{method} {url} 调用失败：{exc}") from exc
    try:
        parsed = resp.json()
    except ValueError as exc:
        raise IngestServiceError(f"{method} {url} 响应不是合法 JSON") from exc
    if not isinstance(parsed, dict):
        raise IngestServiceError(
            f"{method} {url} 响应形态不符（期望对象，实得 {type(parsed).__name__}）"
        )
    return parsed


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


async def vision_configured() -> bool:
    """对端登记过 VLM 端点吗？（chunk 问一句，不自己去读那张密文表）

    为什么把“有没有配 VLM”做成一次 HTTP 而不是就地查库：这条真值归 vector（它是凭据的
    消费方），而 chunk 镜像按设计不装 cryptography、compose 不注入 SECRET_KEY（见
    chunk_service/requirements.txt 头部），读不了 system_settings 里的整包密文。在本侧
    复写一份 key 前缀去裸查行，等于把同一个域的判断标准开成两处（而 vector 那一处才是活的）。

    调用失败显式报错而不是回 False：回 False 会让扫描件按“没配 VLM”的路径把占位块落库
    并提交切片指纹，之后重摄直接复用那份残缺产物——一次对端抖动就把降级结果腌成永久。
    “没得用”与“问不出答案”必须区分开，前者可以降级，后者只能失败重试。
    """
    base = settings.vector_service_url.rstrip("/")
    if not base:
        raise IngestServiceError("未配置 VECTOR_SERVICE_URL，无法确认 VLM 可用性")
    payload = await _call_json(f"{base}/vector/v1/vision/status", method="GET")
    return payload.get("configured") is True


async def vision_extract(png: bytes, page_no: int) -> str:
    """一张 PNG 换一页 Markdown：由 vector 代解 VLM 凭据、代充上游超时与退避。

    路径与 vector_service/routes.py 的 /vector/v1/vision/extract 同源，改一边必须改另一边。
    走 base64 JSON 而不加 python-multipart：两个内部镜像刻意用不带 extras 的 fastapi，
    一张 200dpi 整页 PNG（MB 量级）多 33% 体积是这笔交易的全部代价，比多一层依赖便宜。

    超时用 vlm_call_timeout_seconds 而不是 10s 受理超时：对端那一跳内部要等一次真实的
    带图 chat（含重试与退避），沿用受理超时会出现“这边报超时、那边已把付费调用发出去”
    ——账单照付、结果丢掉、整篇重摄再付一遍（两个旋钮的配对关系见 Settings 里的注释）。
    """
    base = settings.vector_service_url.rstrip("/")
    if not base:
        raise IngestServiceError("未配置 VECTOR_SERVICE_URL，无法进行视觉转写")
    payload = await _call_json(
        f"{base}/vector/v1/vision/extract",
        json_body={"png_b64": base64.b64encode(png).decode("ascii"), "page_no": page_no},
        timeout=settings.vlm_call_timeout_seconds,
    )
    markdown = payload.get("markdown")
    if not isinstance(markdown, str):
        raise IngestServiceError(
            f"VLM 转写响应缺少 markdown 字符串字段（实得 {type(markdown).__name__}）"
        )
    return markdown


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


async def search_kb(kb_id: int, query: str, top_k: int | None = None) -> list[dict[str, Any]]:
    """一跳混合召回：返回 `[{chunk_id, document_id, score}]`，**不含正文**。

    读响应体的调用在这里只有三组（本函数 + 视觉转写那对），其余全是发完就走的触发。
    正文回 MySQL 取（vector 侧那份 content 只是 BM25 索引副本），所以调用方拿到 id 后自己再去
    KbChunkRepository 拼正文——这条分工与 vector/routes.py 的注释同源。

    超时单独给 retrieval_call_timeout_seconds：对端那一跳内部还要发一次 query 嵌入请求，
    沿用 10s 的受理超时会把冷启动误判成“对端挂了”。向量层未启用时对端报
    `enabled=false` + 空结果，这里就回空列表（“没得查”语义上就是空，不是失败）。
    """
    base = settings.vector_service_url.rstrip("/")
    if not base:
        raise IngestServiceError("未配置 VECTOR_SERVICE_URL，无法检索知识库")
    body: dict[str, Any] = {"query": query}
    if top_k is not None:
        body["top_k"] = top_k
    payload = await _call_json(
        f"{base}/vector/v1/bases/{kb_id}/search",
        json_body=body,
        timeout=settings.retrieval_call_timeout_seconds,
    )
    results = payload.get("results") or []
    if not isinstance(results, list):
        raise IngestServiceError(f"检索响应 results 形态不符（期望数组）：{type(results).__name__}")
    return [r for r in results if isinstance(r, dict)]
