"""chunk 服务的作业体：① 解析 + ② 切分落行 → status=chunked → HTTP 触发 vector 服务。

依赖子集由 chunk_service/requirements.txt 强制：解析族（pymupdf4llm / python-docx /
python-pptx / openpyxl / rapidocr）+ SQLAlchemy + httpx。**没有 pymilvus，也没有
cryptography**——本模块一旦出现 vector_service 的 import，镜像就装不出来（或起来就崩），
这比拆分前"注释里写着不要"硬得多。四个端口的实现因此一律延迟 import 到装配点
（get_parser / get_splitter 的委托就是为此保留，测试也靠这两个缝注入替身）。

拆分的直接动机：解析是内存大户（整篇 blocks 与切片草稿共存到落库），而它原本与向量写入、
API 同进程同容器同配额——一篇大文档 OOM 会把 API 进程一起带走。拆开后爆炸半径只剩 chunk
服务自己，且能单独拿一份内存配额（compose 里 1g）与并发上限。

成果止于"行 + 行数 + 指纹 + 停点已提交"（检查点一）：
- 触发那一跳**至多重发、不保证送达**：对端重启、网络抖动、超时都会把唤醒丢掉。丢了不销毁
  成果（② 已提交），代价是文档停在 failed 带着可读原因，用户点一次重摄走复用分支只补向量。
  刻意不为此引入队列或扫尾循环——当前量级不值这笔钱。
- 没配 vector 服务地址时降级为就地 ready（见 ChunkProcessor._handoff），等价于拆分前的
  单进程语义，绝不能让文档莫名卡在 chunked。
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from common.core.config import settings
from common.core.ingest_contract import (
    DocumentParser,
    DocumentSource,
    HandoffError,
    IN_FLIGHT_STATUSES,
    LegacyFormatError,
    PipelineBase,
    TextSplitter,
    _ERROR_MSG_MAX,
    chunks_fingerprint,
)
from common.models.kb_document import DocStatus, KbDocument

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from common.core.ingest_contract import VisionExtractor

logger = logging.getLogger(__name__)

# 旧版 Office 二进制格式 → 对应的 OOXML 新格式；解析库（python-docx/pptx/openpyxl）只吃 OOXML，
# 与其在摄取失败时报“未实现”，不如在工厂分派时就明确引导用户手动转换后重新上传。
_LEGACY_CONVERSION_HINTS: dict[str, str] = {"ppt": "pptx", "doc": "docx", "xls": "xlsx"}


def get_parser(
    file_type: str, *, scan_extractor: VisionExtractor | None = None
) -> DocumentParser:
    """按文件类型返回解析器实例（docx/pptx/xlsx/md/txt/csv/tsv/html/json/...）。未注册类型抛错。

    旧版 ppt/doc/xls 抛 LegacyFormatError，消息中提示转换为对应新格式；
    其余未注册类型由注册表抛 ValueError。
    注册表与具体解析器实现落在 chunk_service/parsers；此处延迟委托，既约定装配入口，
    又避免注册表与编排层在载入期相互 import（同包内也不允许载入期成环）。

    scan_extractor 只在 pdf 上有意义，但它**不能在本函数里就地取**：判据要发一次跨服务
    HTTP（异步），而本委托是同步的——同步签名正是测试与各调用方依赖的那个缝。于是
    视觉能力的判定留在作业入口（_run_chunk_with_session），这里只做透传。
    """
    target = _LEGACY_CONVERSION_HINTS.get(file_type.lower())
    if target is not None:
        raise LegacyFormatError(
            f".{file_type} 为旧版二进制格式，暂不支持解析；请先用 Office/WPS 另存为 .{target} 后重新上传"
        )

    from chunk_service.parsers import get_parser as _impl

    return _impl(file_type, scan_extractor=scan_extractor)


def get_splitter(
    strategy: str = "heading_aware", *, file_type: str | None = None, **kwargs
) -> TextSplitter:
    """按策略名返回切分器实例（heading_aware/recursive/semantic/...）。未注册则抛错。

    与 get_parser 对称：注册表与具体实现落在 chunk_service/splitters；此处延迟委托，
    既约定装配入口，又避免注册表与编排层载入期相互 import（标题感知策略已落地）。
    file_type/kwargs 透传给注册表侧：装配时传 doc.file_type 即可按类型解析护栏比例（Settings 驱动）。
    """
    from chunk_service.splitters import get_splitter as _impl

    return _impl(strategy, file_type=file_type, **kwargs)


# ==================== chunk 服务：① 解析 + ② 切分落行 ====================
class ChunkProcessor(PipelineBase):
    """把一篇文档解析、切分并整批落 kb_chunks，然后**触发** vector 服务。

    本类的成果止于“切片 + 指纹 + 行数已提交”（检查点一）。它不碰 Milvus、不碰 embedding
    API —— 所以 chunk 服务的依赖子集里没有 pymilvus，解析 OOM 也不会带走向量写入。

    幂等与并发：任一服务有在途作业（IN_FLIGHT_STATUSES）或文档已删 → 静默跳过；
    重做时 replace_from_drafts 自带“先清后写”，上一轮指纹一致的成果不重做（见 _reusable）。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        parser: DocumentParser,
        splitter: TextSplitter,
        on_chunks_ready: "Callable[[int, bool], Awaitable[None]] | None" = None,
        chunk_size: int | None = None,
        chunk_overlap: int | None = None,
    ) -> None:
        super().__init__(session)
        self.parser = parser
        self.splitter = splitter
        # (document_id, purge_vectors) -> 已触发；None = 没配下游，就地收尾
        self.on_chunks_ready = on_chunks_ready
        # 预算真值只在 Settings 一处（稳定项不进 .env，同 min_chunk_ratio 的 None=读 Settings 惯例）：
        # 这里不留字面量默认值，否则就是同一个旋钮维护两处，改一处忘另一处的开始。
        # 配置事故地板（对齐 chunk_markdown 入口护栏）：真实文档里过小的预算几乎必然是
        # 误配，与其放大成千块碎片白耗 embedding，不如收敛到下限；overlap 超过半预算
        # 会让窗口推进退化（切片几乎不前进）。门槛放编排层而非切分器 split()：split 是
        # 纯函数，单测用小预算驱动装箱是合法用法。
        size = settings.chunk_size if chunk_size is None else chunk_size
        overlap = settings.chunk_overlap if chunk_overlap is None else chunk_overlap
        self._chunk_size = max(100, int(size))
        self._chunk_overlap = max(0, min(int(overlap), self._chunk_size // 2))

    async def run(self, *, document_id: int) -> None:
        """跑完本服务的这一段（status 停在 chunked，由 vector 服务接手推到 ready）。"""
        doc = await self._load(document_id)
        if doc is None:
            return
        if doc.status in IN_FLIGHT_STATUSES:
            # 连“vector 服务正在嵌”也算在途：那时旧行还在被逐批消费，本轮重切等于抽掉脚下的行
            logger.warning("切分跳过：文档 %s 正在处理中（status=%s）", document_id, doc.status)
            return

        try:
            # 失败阶段靠本地变量逐段标，不拿 doc.status 当真相：检查点一的提交里
            # status 已被赋成 chunked（停点、不在在途集），拿它去推就会把“切分段落盘失败”
            # 误报成阶段未知；而复用分支连 parsing 都没进过，更不该被报成解析失败
            stage: DocStatus | None = None
            if await self._reusable(doc):
                logger.info(
                    "切分跳过：doc=%s 指纹一致且切片已在库（%d 行），只补向量",
                    document_id, doc.chunk_count,
                )
                purge = False
            else:
                # ① 解析：只把“文件在哪”交给解析器（DocumentSource），由各格式按需选最省内存的
                # 取法：二进制库按路径增量读盘、文本类嗅编码直读 str；体积上限仍由
                # settings.upload_max_bytes 在上传侧兜住（量级随部署配置变，注释不写死数字）
                purge = True
                stage = DocStatus.PARSING
                await self._advance(doc, DocStatus.PARSING)
                parsed = await self.parser.parse(
                    source=DocumentSource(file_type=doc.file_type, key=doc.file_path)
                )
                # ② 切分（纯函数，无 IO）+ 整批落行。空切片也照跑，以清掉重做前残留的旧行
                stage = DocStatus.CHUNKING
                await self._advance(doc, DocStatus.CHUNKING)
                drafts = self.splitter.split(
                    parsed, chunk_size=self._chunk_size, chunk_overlap=self._chunk_overlap
                )
                # 切片的审计创建人=文档上传者：kb_documents 这两列同样 NOT NULL，已提交行必有值，
                # 直接继承即可（切片没有独立的操作人上下文，也不该去猜“当前登录用户”）
                await self.chunks.replace_from_drafts(
                    kb_id=doc.kb_id,
                    document_id=doc.id,
                    drafts=drafts,
                    create_user_id=doc.create_user_id,
                    create_by=doc.create_by,
                )
                # 行数与指纹同一事务提交：vector 服务拿指纹当“这批行是谁产的”凭据，两者必须一起成立
                # 停点状态也必须同批落：检查点一之后本篇就再没有本服务的写，若留在 chunking（在途态），
                # 唤醒一旦丢失用户重摄会永返 409——chunked 特意不在 IN_FLIGHT 就是为了留这条出路
                doc.chunk_count = len(drafts)
                doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
                doc.status = DocStatus.CHUNKED
                await self._session.commit()  # 检查点一：行 + 行数 + 指纹 + 停点，四样一起成立
                logger.info("切分完成：doc=%s chunks=%d", document_id, len(drafts))
            # 交接这一段（唤醒对端、无下游时就地收尾）属于向量段：再报错不能记回切分头上
            stage = DocStatus.EMBEDDING
            await self._handoff(doc, purge=purge)
        except Exception as exc:  # noqa: BLE001 - 任何异常都归置 failed，绝不穿抛
            logger.exception("切分失败：doc=%s", document_id)
            await self._mark_failed(doc, exc, step=stage)

    async def _reusable(self, doc: KbDocument) -> bool:
        """上一轮的切片能否直接复用（能则本轮不解析不切分）。

        判据只有指纹：版本对不上（解析/切分语义改过）或文件对不上 → 旧行不可信。
        对不上是常态而非异常：首次跑这套代码、版本 bump、历史存量行都走全量重建。
        chunk_count 顺手从现存行数取回：prepare_ingest 会把它复位成 0，复用分支不重切就没人重算它。
        边界：部分行被外力清走本层无从发现（指纹不带行数，那是给对账脚本的活）；整批行全无
        则是下方 count==0 护栏能拒住的——宁可重做也别 ready 成"0 行可检索"。
        """
        if doc.chunks_fingerprint != chunks_fingerprint(doc.file_hash):
            return False
        count = await self.chunks.count_by_document(doc.id)
        # 非空文档不可能切成 0 行：“指纹在而行全无”只剩这一种 cheap 可见的信号
        if count == 0 and doc.file_size > 0:
            logger.warning("复用作废：doc=%s 指纹在而切片行全无，转全量重建", doc.id)
            return False
        doc.chunk_count = count
        return True

    async def _handoff(self, doc: KbDocument, *, purge: bool) -> None:
        """把“切片已就绪”告知 vector 服务（对端接收即返回，不等它嵌完）。

        这是**至多重发、不保证送达**的一跳：对端重启、网络抖动、超时都会把唤醒丢掉。
        丢掉不销毁成果（② 已提交），代价是文档停在 failed 等用户点一次重摄——
        刻意不为此引入队列或扫尾循环，那是当前量级不值的一笔钱（见模块注释）。
        """
        doc.error_message = None
        doc.failed_step = None
        if self.on_chunks_ready is None:
            # 没配下游（单服务开发链路 / 未部 vector 服务）：等价于拆分前的降级语义，
            # 绝不能让文档卡在 chunked 没人推
            await self._advance(doc, DocStatus.READY)
            logger.warning(
                "未配置向量化服务，切片仅落 MySQL（检索不可用）: doc=%s chunks=%d",
                doc.id, doc.chunk_count,
            )
            return
        try:
            await self.on_chunks_ready(doc.id, purge)
        except Exception as exc:  # noqa: BLE001 - 触发失败必须落到用户看得见的地方
            logger.exception("触发向量化服务失败：doc=%s", doc.id)
            # 阶段得显式递 embedding：此刻 status 已停在 chunked，_mark_failed 从状态里推不出来，
            # 不递就会把“切片已成、只是没唤醒”这一类（用户最该看清楚重摄不重付）降级成阶段未知
            await self._mark_failed(
                doc,
                HandoffError(
                    f"切片已完成（{doc.chunk_count} 片），但向量化未能启动：{exc}；"
                    "重新摄取只会补向量，不会重新解析切分"
                ),
                step=DocStatus.EMBEDDING,
            )
            return
        logger.info(
            "已触发向量化：doc=%s chunks=%d purge=%s", doc.id, doc.chunk_count, purge
        )


# ==================== 大文档并发闸门（chunk 服务的内存保护）====================
# 信号量必须按事件循环分桶：3.10+ 的锁类在首次 await 时绑定当前 loop，事后跨 loop 使用
# 会报 "attached to a different loop"——而测试里每个 asyncio.run 都是一个新 loop。
# WeakKeyDictionary 让 loop 回收时闸门随之消失，不往已关的 loop 上挂强引用。
_gates: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = (
    weakref.WeakKeyDictionary()
)


def _large_gate() -> asyncio.Semaphore:
    """当前事件循环的大文档信号量；并发上限变了就重建（旧许可由在途任务自行归还）。"""
    limit = max(1, settings.ingest_large_concurrency)
    loop = asyncio.get_running_loop()
    entry = _gates.get(loop)
    if entry is not None and entry[0] == limit:
        return entry[1]
    if entry is not None and entry[1].locked():
        logger.warning("摄取大文档并发上限由 %d 改为 %d，在途任务仍用旧闸门", entry[0], limit)
    sem = asyncio.Semaphore(limit)
    _gates[loop] = (limit, sem)
    return sem


@asynccontextmanager
async def _memory_gate(file_size: int) -> "AsyncIterator[None]":
    """大文档共用进程内信号量；小文档直接过（不为它付锁成本，也不让它排在大文档后面）。

    真实边界：本闸门只在**本进程本事件循环**内生效——同服务开 n 个 worker 时
    全局大文档并发上限就是 n×ingest_large_concurrency。跨服务已把解析抬到独立
    进程（chunk 服务），配额与并发现在按服务给；跨 worker 的全局闸门仍不做（要 Redis）。
    排队不占 DB 连接（会话已在上层持有，但 MySQL 连接是 per-query 归还的）。
    """
    threshold = settings.ingest_large_file_bytes
    if threshold <= 0 or file_size < threshold:
        yield
        return
    sem = _large_gate()
    t0 = time.perf_counter()
    async with sem:
        waited = time.perf_counter() - t0
        if waited > 0.1:  # 闸门真拦到了人，得在日志里看得见（否则只表现为一篇格外慢）
            logger.info(
                "摄取闸门等待 %.1fs（大文档并发上限=%d）", waited, settings.ingest_large_concurrency
            )
        yield


# ==================== 作业入口：两个服务各装自己那一半 ====================
async def run_chunk_pipeline(document_id: int, *, session: AsyncSession | None = None) -> None:
    """chunk 服务的作业入口：装配解析器/切分器 → 驱动 ChunkProcessor → 触发 vector 服务。

    本函数及其装配链**不得触及 pymilvus / embedding**：那是 vector 服务的依赖子集，
    混进来 chunk 镜像就瘦不下去（而这正是拆分的一半收益）。

    session=None 自开 AsyncSessionLocal（后台作业，请求会话此时已关）；传入则在调用方
    事务内跑（单测/本地直调，读得到同事务内 flush 但未 commit 的文档行）。
    """
    if session is not None:
        await _run_chunk_with_session(session, document_id)
        return

    from common.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as own:
        try:
            await _run_chunk_with_session(own, document_id)
        except Exception:  # noqa: BLE001 - 后台末道防线：processor 已自处理大部分异常，这里兜装配/提交崩溃
            logger.exception("切分作业异常：doc=%s", document_id)


async def _run_chunk_with_session(session: AsyncSession, document_id: int) -> None:
    """装配 ①② 两个适配器并驱动一次切分。装配失败（未注册类型等）也置 failed 让用户可见。"""
    from chunk_service.vision import get_vision_extractor
    from common.core.ingest_client import vector_trigger
    from common.repositories.kb_repo import KbDocumentRepository

    doc = await KbDocumentRepository(session).get_by_id(document_id)
    if doc is None:
        logger.warning("切分跳过：文档 %s 不存在或已删除", document_id)
        return

    try:
        # 视觉提取器只对 pdf 问一句：其余格式在解析阶段没有位图来源，而那一句是一次真实的
        # HTTP——让 vector 的抖动去失败一篇 txt 摄取是凭空新增的耦合。判定本身（注不注入）
        # 在 chunk_service.vision；失败就在下面置 failed，不把它当成“没配”静默降级。
        scan_extractor = await get_vision_extractor() if doc.file_type == "pdf" else None
        parser = get_parser(doc.file_type, scan_extractor=scan_extractor)
        # 按文件类型解析切分参数（如 pptx 护栏=0 保逐页溯源）；具体映射表在 Settings
        splitter = get_splitter(file_type=doc.file_type)
    except Exception as exc:  # noqa: BLE001 - 装配期失败对用户可见地落在文档上，而非只进日志
        logger.warning("切分装配失败：doc=%s (%s)", document_id, exc)
        doc.status = DocStatus.FAILED
        # 解析器/切分器根本没装配起来（旧格式、未注册类型、对端不可达）：失败的必然是解析段
        doc.failed_step = DocStatus.PARSING.value
        doc.error_message = str(exc)[:_ERROR_MSG_MAX]
        await session.commit()
        return

    processor = ChunkProcessor(
        session, parser=parser, splitter=splitter, on_chunks_ready=vector_trigger(),
        # 切片预算跟着 Settings 走（与上面的 min_chunk_ratio 同一类部署调参项）：显式递一次
        # 是为了让“Settings → 切分器 split()”这条链路在装配点就能读通，不必追到构造默认值里
        chunk_size=settings.chunk_size, chunk_overlap=settings.chunk_overlap,
    )
    # 闸门围整条切分作业：解析块流与切片草稿两者共存到落库才释放——那正是峰值所在。
    # 向量侧已不在本进程，这道闸门第一次只兜真正吃内存的那一段
    async with _memory_gate(doc.file_size):
        await processor.run(document_id=document_id)
