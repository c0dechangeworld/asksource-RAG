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
import logging
import random
from collections import deque
from collections.abc import AsyncIterator
from contextlib import nullcontext
from weakref import WeakKeyDictionary

import httpx

from common.core.config import settings
from common.core.ingest_contract import Embedder
from common.core.openai_urls import embeddings_url


class EmbeddingError(RuntimeError):
    """嵌入调用失败（上游不可用 / 响应结构或维度不符）。编排层置 failed。"""


# 可重试的 HTTP 状态码：429=限流/突发（短暂等待可恢复，常伴 Retry-After）；
# 500/502/503/504=上游或其网关瞬时故障。其余 4xx（400 参数/输入超限、401/403 密钥错）
# 是确定性错误，重试只会白耗配额并拖长摄取作业，不进此表。
_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

logger = logging.getLogger(__name__)

# 同一进程内（准确说：同一 event loop 内）所有文档共享的在飞请求闸门。
# 存 (信号量, 容量) 而不是光信号量：容量要留着比对“后来者是不是带了个不同的值”（见 _inflight_gate）。
# 为什么按 loop 存而不是一句模块级 asyncio.Semaphore(n)：Semaphore 一旦发生过争用就永久绑定
# 当时那个 loop，第二个 loop 再 acquire 直接 RuntimeError: bound to a different event loop
# （本机 3.13 实测）。生产侧一个 worker 一个 loop 碰不到，但测试每条用例各起 asyncio.run。
# 用 WeakKeyDictionary：loop 销毁即摘除，不在模块上攒一堆死 loop。
_GATES: WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[asyncio.Semaphore, int]] = (
    WeakKeyDictionary()
)
# 容量不一致只告警一次：同一进程里两个值是分叉配置，逐请求刷日志只会淹没真正的现场
_GATE_MISMATCH_WARNED = False


def _inflight_gate(limit: int) -> asyncio.Semaphore | None:
    """取本 loop 的闸门信号量；limit<=0 返回 None 表示不闸门（调用方落到 nullcontext）。

    容量以**本 loop 第一次建闸时**读到的 limit 为准：后续文档必须复用同一个信号量，否则
    “全局”二字就不成立（重建信号量会让已在飞的请求从总账里消失）。
    运行中改 EMBEDDING_MAX_INFLIGHT 要重启进程才生效；带第二个值过来属分叉配置，这里会告警。
    """
    if limit <= 0:
        return None
    loop = asyncio.get_running_loop()
    global _GATE_MISMATCH_WARNED
    entry = _GATES.get(loop)
    if entry is None:
        entry = (asyncio.Semaphore(limit), limit)
        _GATES[loop] = entry
    elif entry[1] != limit:
        if not _GATE_MISMATCH_WARNED:
            _GATE_MISMATCH_WARNED = True
            logger.warning(
                "在飞闸门容量在本进程内出现了第二个值（%s -> %s）：沿用首次的 %s。"
                "同一进程请只配一个 EMBEDDING_MAX_INFLIGHT（测试需不同容量时请每条用例各起一个 loop）",
                entry[1], limit, entry[1],
            )
        return entry[0]
    return entry[0]


class OpenAICompatEmbedder(Embedder):
    """OpenAI 兼容 /embeddings 客户端（现服务 DashScope 与硅基流动两家）。

    分批请求：单批 embedding_batch_size 条。默认串行（concurrency=1，一问一答）；调大则
    并行发、按批次顺序交出（见 _embed_windowed）。两条路都受进程级在飞闸门
    embedding_max_inflight 约束。瞬时错误（429/5xx/网络）指数退避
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
        concurrency: int | None = None,
        max_inflight: int | None = None,
        retry_max_attempts: int | None = None,
        retry_base_delay: float | None = None,
        retry_max_delay: float | None = None,
    ) -> None:
        self._model = model
        self._dim = dim
        self._api_key = api_key
        # 原样存：URL 拼接与规整（去空白/尾斜杠/已含 /embeddings 不双拼）全部归 embeddings_url。
        # 本层以前自己 rstrip 再裸加 "/embeddings"，与校验侧的容错拼法是两份不同源的实现——
        # 用户照抄厂商文档填 `…/v1/embeddings` 时「测试连接」能过、作业却 404。见 common/core/openai_urls
        self._base_url = base_url
        self._batch_size = batch_size or settings.embedding_batch_size
        self._timeout = timeout or settings.embedding_timeout_seconds
        # 并发度：None=跟随 Settings。用 is-not-None 而非 or：0 是 falsy，or 会把显式的
        # “我要串行”误读成“读 Settings”。下限 1：传 0/负数收敛为串行而非“一个批次都不发”。
        self._concurrency = max(
            1,
            concurrency if concurrency is not None else settings.embedding_concurrency,
        )
        # 闸门容量：0/负数=不设闸。用 is-not-None 而非 or：0 falsy，or 会把“关闭闸门”误读成“读 Settings”。
        self._max_inflight = (
            max_inflight if max_inflight is not None else settings.embedding_max_inflight
        )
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

        也是内存契约：整篇向量不在本地攒着——100MB 中文文档按 chunk_size（Settings 默认 1500 字）
        约 2.2 万条，1024 维 list[float] 形态下光向量就过 GB（实测超容器 mem_limit，
        先 OOM 再谈不上调用失败），
        流式交出后峰值只剩当前批（开着并发时是至多 K 批）。
        """
        if not texts:
            return
        async with httpx.AsyncClient(timeout=self._timeout) as client:
            if self._concurrency <= 1:
                # 串行快路（默认）：不建 task、不进窗口，与加并发之前的行为逐字节一致。
                # 单独立一条而不走“K=1 的窗口”：processor 每批 commit 一次，这条路越朴素越好推理。
                for start in range(0, len(texts), self._batch_size):
                    batch = texts[start : start + self._batch_size]
                    yield await self._embed_checked(client, batch)
                return
            async for vectors in self._embed_windowed(client, texts):
                yield vectors

    async def _embed_windowed(
        self, client: httpx.AsyncClient, texts: list[str]
    ) -> AsyncIterator[list[list[float]]]:
        """长度为 K 的有序窗口：最多并行 K 个请求，产出严格按批次在 texts 里的次序。

        为什么必须有序：processor 拿 cursor + len(vectors) 把向量对回 todo 里的 chunk_id，并逐批
        commit 当检查点（vector_service/processor.py）。乱序交付不会写错数据（attach_vectors 收的
        是显式 chunk_ids），但会让“已付账的批”与“已落库的批”错位，断点续跑就白重付一批。

        顺序保证只有一处：窗口是 deque，永远 popleft 最旧的那个去 await——完成顺序无所谓，
        交付顺序固定。代价是“失败批之前已并行发出的那几个”钱照付但不落库（检查点语义如此）。
        """
        batches = (
            texts[start : start + self._batch_size]
            for start in range(0, len(texts), self._batch_size)
        )
        window: deque[asyncio.Task[list[list[float]]]] = deque()
        try:
            for batch in batches:
                window.append(asyncio.create_task(self._embed_checked(client, batch)))
                if len(window) >= self._concurrency:
                    break  # 灌满即止，剩下的交给下面“弹一个、补一个”
            while window:
                vectors = await window.popleft()
                yield vectors
                batch = next(batches, None)
                if batch is not None:
                    window.append(asyncio.create_task(self._embed_checked(client, batch)))
        finally:
            # 三条退出路径都落到这里：某批报错（含维度不符）、消费方提前 break 或抛异常、作业被取消。
            # 不取消的话这些 task 会在后台把整篇打完（配额照扣），退出时还会刷
            # “Task was destroyed but it is pending”。gather 是为了把取消真正跑完再收场。
            for task in window:
                task.cancel()
            if window:
                # return_exceptions=True：失败与取消都要收干净，否则“exception never retrieved”
                await asyncio.gather(*window, return_exceptions=True)

    async def _embed_checked(
        self, client: httpx.AsyncClient, batch: list[str]
    ) -> list[list[float]]:
        """发一批并校验条数，两条路（串行/窗口）共用同一份判据与文案。

        条数校验原本写在 embed_batches 里，现在下沉到本方法：并发路径下 await 点已不在调用方手上，
        条数不符必须在成批的当场定下来，不能指望窗口去数它自己发了几条。
        """
        vectors = await self._embed_batch(client, batch)
        if len(vectors) != len(batch):
            raise EmbeddingError(
                f"嵌入返回条数不符：请求 {len(batch)} 条，收到 {len(vectors)} 条"
            )
        return vectors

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
                # 默认返回原生维度——与端点登记时的实测 dim 口径自洽。
                # model 同理：端点登记时留空则不携带（部分代理/自建服务不需模型名）
                payload: dict = {
                    "input": batch,
                    "encoding_format": "float",
                }
                if self._model:
                    payload["model"] = self._model
                # 闸门只圈这一次 HTTP 往返，不圈重试间隔：退避 sleep 时让出槽位。否则一个卡在
                # Retry-After 上的批能把整个闸门占满，全局闸门就退化成了串行。
                async with _inflight_gate(self._max_inflight) or nullcontext():
                    resp = await client.post(
                        embeddings_url(self._base_url),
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

    model 可为空串（选填）：空则请求体不携带 model 字段。
    dim 传建库时固化的 knowledge_bases.embedding_dim（而非端点实测值）：
    两者不符时首批就会在维度校验处显式报错，绝不静默写错维向量。
    """
    if not api_key:
        raise ValueError("选用嵌入端点缺少 API Key，请在“设置 → AI 服务配置”重新填写")
    return OpenAICompatEmbedder(model=model, dim=dim, api_key=api_key, base_url=base_url)


# 旧名兼容：实现泛化为 OpenAI 兼容协议后保留别名（测试/外部引用不断层）
DashScopeEmbedder = OpenAICompatEmbedder
