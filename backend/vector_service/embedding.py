"""Embedding 适配层：端点配置 → Embedder 实现（与 vector_store 同级的外部能力适配层，与 chunk 侧的 parsers 分属两个镜像）。

契约（common/core/ingest_contract.Embedder）：批量文本 → 等长、逐条 dim 维向量；维度不符或调用
失败抛异常，由编排层置 failed。逐批交出的 embed_batches 是断点续跑的粒度（批=检查点）。

唯一实现走 OpenAI 兼容 /embeddings 端点（httpx 异步，无需额外 SDK）。
瞬时错误（429/5xx/网络）按指数退避重试，确定性错误快败；重试参数 Settings 驱动。
模型/地址/密钥不再来自 provider 注册表与 .env（已退役）——装配层从选用端点
（common/services/embedding_config_service）取 model/base_url/api_key 交 build_embedder 构造；
dim 一律用建库时固化的 knowledge_bases.embedding_dim，与端点实测维度不符即在首批报错。
"""
from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator

import httpx

from common.core.config import settings
from common.core.ingest_contract import Embedder


class EmbeddingError(RuntimeError):
    """嵌入调用失败（上游不可用 / 响应结构或维度不符）。编排层置 failed。"""


# 可重试的 HTTP 状态码：429=限流/突发（短暂等待可恢复，常伴 Retry-After）；
# 500/502/503/504=上游或其网关瞬时故障。其余 4xx（400 参数/输入超限、401/403 密钥错）
# 是确定性错误，重试只会白耗配额并拖长摄取作业，不进此表。
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class OpenAICompatEmbedder(Embedder):
    """OpenAI 兼容 /embeddings 客户端（现服务 DashScope 与硅基流动两家）。

    分批串行请求：单批 embedding_batch_size 条。瞬时错误（429/5xx/网络）指数退避
    重试至多 retry_max_attempts 次；重试耗尽或遇确定性错误即抛。
    embed() 仍守"绝不返回半成品"（要么全量要么抛）；逐批交出的 embed_batches 让编排层
    能把已完成批次落库，重跑时不必重付这批的账（也不必重付这批的内存）。
    """

    def __init__(
        self,
        *,
        model: str,
        dim: int,
        api_key: str,
        base_url: str,
        batch_size: int | None = None,
        timeout: float | None = None,
        retry_max_attempts: int | None = None,
        retry_base_delay: float | None = None,
        retry_max_delay: float | None = None,
    ) -> None:
        self._model = model
        self._dim = dim
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._batch_size = batch_size or settings.embedding_batch_size
        self._timeout = timeout or settings.embedding_timeout_seconds
        # 重试参数：None=跟随 Settings（不写死）；显式值供测试钉住 / 装配侧微调。
        # 用 is-not-None 而非 or：0 是 falsy，or 会把“关闭重试”误读成“读 Settings”。
        # 下限 1：传 0/负数收敛为“只试一次”，等价关闭重试而非死循环或跳过请求。
        self._retry_max_attempts = max(
            1,
            retry_max_attempts
            if retry_max_attempts is not None
            else settings.embedding_retry_max_attempts,
        )
        self._retry_base_delay = (
            retry_base_delay if retry_base_delay is not None else settings.embedding_retry_base_delay
        )
        self._retry_max_delay = (
            retry_max_delay if retry_max_delay is not None else settings.embedding_retry_max_delay
        )

    @property
    def model(self) -> str:
        return self._model

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        """整篇取回全部向量（无检查点需求的调用方用这个）。"""
        out: list[list[float]] = []
        async for vectors in self.embed_batches(texts):
            out.extend(vectors)
        return out

    async def embed_batches(self, texts: list[str]) -> AsyncIterator[list[list[float]]]:
        """逐批产出向量：批 = 编排层的检查点，一批失败只作废这一批的请求。

        也是内存契约：整篇向量不在本地攒着——100MB 文档按 chunk_size=800 约 41k 条，
        list[float] 形态下光向量就过 GB（实测超容器 mem_limit，先 OOM 再谈不上调用失败），
        流式交出后峰值只剩当前批。
        """
        if not texts:
            return
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            for start in range(0, len(texts), self._batch_size):
                batch = texts[start : start + self._batch_size]
                vectors = await self._embed_batch(client, batch)
                if len(vectors) != len(batch):
                    raise EmbeddingError(
                        f"嵌入返回条数不符：请求 {len(batch)} 条，收到 {len(vectors)} 条"
                    )
                yield vectors

    async def _embed_batch(self, client: httpx.AsyncClient, batch: list[str]) -> list[list[float]]:
        """发送一批并解析；环内只管“发请求 + 瞬时错误退避”，解析/校验在环外——
        维度不符、响应结构异常这类确定性错误天然不进重试，抛出路径与文案不变。"""
        resp: httpx.Response | None = None
        attempt = 0
        while True:
            attempt += 1
            resp = None
            try:
                # 刻意不发 dimensions 字段：固定维度模型多发可能直接 400，可变维度模型
                # 默认返回原生维度——与端点登记时的实测 dim 口径自洽
                payload: dict = {
                    "model": self._model,
                    "input": batch,
                    "encoding_format": "float",
                }
                resp = await client.post(
                    f"{self._base_url}/embeddings",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json=payload,
                )
            except httpx.TransportError as exc:
                # 含连接/读/写/池超时与连接错误：嵌入是无副作用的只读计算，重试安全
                if attempt >= self._retry_max_attempts:
                    raise EmbeddingError(
                        f"嵌入调用失败（网络错误重试 {attempt} 次）: {exc!r}"
                    ) from exc
            if resp is not None and resp.status_code not in _RETRYABLE_STATUS:
                break  # 2xx 成功，或其它非重试状态码（如 400/401）：交给环外统一报错/解析
            if attempt >= self._retry_max_attempts:
                detail = f"HTTP {resp.status_code}: {resp.text[:200]}" if resp else "网络错误"
                raise EmbeddingError(
                    f"嵌入调用失败（重试 {attempt} 次后仍不可用，{detail}）"
                )
            await asyncio.sleep(self._backoff_delay(attempt, resp))

        assert resp is not None  # 能跳出循环的必是已拿到 resp 的路径
        try:
            resp.raise_for_status()
            data = resp.json()["data"]
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            body = resp.text[:200] if isinstance(exc, httpx.HTTPStatusError) else ""
            raise EmbeddingError(f"嵌入调用失败: {exc} {body}".strip()) from exc
        # OpenAI 兼容契约：data 项带 index；按 index 排序恢复与输入对齐（防御乱序返回）
        data = sorted(data, key=lambda item: item.get("index", 0))
        vectors = [item["embedding"] for item in data]
        for i, vec in enumerate(vectors):
            if len(vec) != self._dim:
                raise EmbeddingError(f"嵌入维度不符：第 {i} 条期望 {self._dim}，收到 {len(vec)}")
        return vectors

    def _backoff_delay(self, attempt: int, resp: httpx.Response | None) -> float:
        """第 attempt 次失败后的等待时长：Retry-After 优先，否则指数上限 + full jitter。

        - 429 带数值形 Retry-After 时听服务器的（封顶 retry_max_delay，防上游用超大值把作业挂死）；
          HTTP-date 形式不解析，退回指数路径。
        - 指数上限 base*2^(n-1) 配 full jitter（均匀落在 [0, 上限]）：多文档并发摄取碰到
          同一限流窗口时，抖动把重试时刻打散，避免上游刚恢复又被我们的同步重试峰打爆。
        """
        if resp is not None and resp.status_code == 429:
            try:
                return min(float(resp.headers["Retry-After"]), self._retry_max_delay)
            except (KeyError, TypeError, ValueError):
                pass  # 无该头或非数值，落到指数退避
        ceiling = min(self._retry_base_delay * 2 ** (attempt - 1), self._retry_max_delay)
        return random.uniform(0.0, ceiling)


# provider 注册表、各家 builder 与 .env 兜底已退役（配置域统一）：嵌入端点的
# 地址/模型/密钥唯一来源是超管在设置页登记并选用的端点，本层只做构造。
def build_embedder(
    *, model: str, dim: int, base_url: str, api_key: str
) -> Embedder:
    """由选用端点配置构造 Embedder。参数全部来自解密后的端点整包，本层不查库。

    dim 传建库时固化的 knowledge_bases.embedding_dim（而非端点实测值）：
    两者不符时首批就会在维度校验处显式报错，绝不静默写错维向量。
    """
    if not api_key:
        raise ValueError("选用嵌入端点缺少 API Key，请在“设置 → AI 服务配置”重新填写")
    return OpenAICompatEmbedder(model=model, dim=dim, api_key=api_key, base_url=base_url)


# 旧名兼容：实现泛化为 OpenAI 兼容协议后保留别名（测试/外部引用不断层）
DashScopeEmbedder = OpenAICompatEmbedder
