"""摄取跨服务契约：三个服务唯一共用的一份词汇表与状态流转。

原 chunk_service/processor.py 与 vector_service/processor.py 把契约、chunk 编排、vector 编排揉在同一个 912 行模块
里，目录按服务归位后暴露两处别扭：api 服务只想问"哪些状态算在途"，却 import 进整条流水线；
基础设施层（service_app 的启动复位）反过来 import 服务层的实现。所以这条边必须倒过来——
**契约下沉到 common，实现各归其服务**：谁都可以依赖契约，契约不依赖任何人。

本模块刻意只含三类东西：
1. 阶段间数据契约（ParsedBlock / ParsedDocument / ChunkDraft / DocumentSource）与四个可插拔
   端口（DocumentParser / TextSplitter / Embedder / VectorIndexer）——纯声明，顶层不 import
   任何解析库或 pymilvus，否则"契约层"自己就变成依赖泄漏点；
2. 跨服务状态词汇（CHUNK_IN_FLIGHT / VECTOR_IN_FLIGHT / IN_FLIGHT_STATUSES）、切片产物指纹、
   复位文案：三个服务对同一列 status 各写各的区间，归属只能在这里定死；
3. 两个作业体的共同部分 PipelineBase（定位文档、推进状态、异常归置 failed）与启动期复位
   reset_interrupted_ingests。

编排与装配在 chunk_service/processor、vector_service/processor；四个端口的实现随各自服务落在
chunk_service（parsers / splitters / ocr）与 vector_service（embedding / vector_store /
indexer）。**这条边界现在由三份 requirements 强制**：契约与 chunk 侧一旦被 import 到 pymilvus
就构建不出来，而不是靠注释自觉。

状态机（kb_documents.status，见 common.models.kb_document.DocStatus）：
    pending → parsing → chunking → chunked → embedding → ready
                ↘ failed（任一阶段异常）        ↘ failed
chunked 是**稳定停点**而非在途态：它是跨服务交接的落点，唤醒丢失时文档就停在这，必须允许
用户直接点重摄（否则 prepare_ingest 拒绝在途文档、重摄永返 409）。

断点续跑（为什么重摄不必整篇重来）：
- 文档带 chunks_fingerprint = v{INGEST_PIPELINE_VERSION}:{file_hash}。一致 → chunk 段跳过
  ①②（切片行还在库里），vector 段只补 vector_id IS NULL 的那些行；不一致（版本 bump /
  换文件 / 首次跑这套代码）→ 整篇重建。
- 拆服务没有改变单篇文档内的原子性：② 是一次 commit，全有或全无。chunk 服务在落库前 OOM
  就是这一篇白干（拆服务救的是波及面，不是这一半）。
- 向量层未启用（vector 服务装配出 embedder=None）时产物同样是"已落行、未回填"，所以配好
  Milvus 后重摄只补向量、不重解析。
- 重启留下的在途态由各**归属服务**在启动期各自复位（reset_interrupted_ingests 传自己那一
  组状态）：chunk 服务只管 parsing/chunking，vector 服务只管 embedding。api 服务不再复位
  ——它手上已没有在途作业，替别人复位就是误伤。
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from common.models.kb_document import DocStatus, KbDocument

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

logger = logging.getLogger(__name__)

# ==================== 阶段间数据契约 ====================
# 纯内存 DTO，仅在流水线内部流动，不是 HTTP 请求/响应模型（故不放 schemas）。


class BlockKind(StrEnum):
    """解析块的类型判别式：切分器据此选择合并/渲染策略，与来源格式无关。"""

    HEADING = "heading"
    TEXT = "text"
    LIST = "list"
    TABLE = "table"
    CODE = "code"
    IMAGE = "image"


class PaginationKind(StrEnum):
    """页码语义：决定 page_* 该如何解读（引用定位文案据此选“页/幻灯片/无”）。"""

    NONE = "none"          # 流式/无可靠分页：docx/txt/md/xlsx/csv（page_* 恒 None）
    SLIDE = "slide"        # 演示页：pptx（page_* = 1-based slide 序号，真实且有意义）
    PHYSICAL = "physical"  # 固定版式真实页：pdf（page_* = 物理页码）


@dataclass(slots=True)
class ParsedBlock:
    """解析产物单元：一段带类型与溯源的规范化内容(Markdown 友好)。

    text 为用于展示/嵌入的序列化文本；kind 之外的结构字段按需填充：
    - HEADING: level(1..n)
    - TABLE:   rows(结构化网格；text 同时给 markdown 序列化)
    溯源：section_path 为标题栈拼出的层级路径；page_* 仅在固定版式格式（pdf）下给真实页码，
    docx/txt/md 等流式排版无法获取可靠页码，留 None。
    """

    kind: BlockKind
    text: str
    section_path: str | None = None
    page_start: int | None = None
    page_end: int | None = None
    level: int | None = None
    rows: list[list[str]] | None = None


@dataclass(slots=True)
class ParsedDocument:
    """解析阶段产物：有序块序列 + 分页语义 + 文档级元数据。

    归一化的落点——所有格式都收敛成同一种 blocks，切分器只认 blocks 不认来源格式。
    pagination 声明 blocks 里 page_* 的语义（NONE/SLIDE/PHYSICAL），供引用定位静态区分；
    text 提供“扁平拼接”视图(便于整篇嵌入/调试)，常规切分应以 blocks 为准。
    """

    blocks: list[ParsedBlock] = field(default_factory=list)
    pagination: PaginationKind = PaginationKind.NONE
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(b.text for b in self.blocks if b.text)


@dataclass(slots=True)
class ChunkDraft:
    """切分阶段产物：尚未向量化、尚未落库的切片草稿。

    字段对齐 KbChunk 的业务列；kb_id / document_id / vector_id 由编排层补全，
    切片草稿本身不携带（此时尚无 DB/Milvus 主键）。
    """

    chunk_index: int  # 文档内序号，从 0 开始
    content: str
    char_count: int = 0
    token_count: int = 0
    section_path: str | None = None  # 如 "第三章 > 3.2 运维"
    # 块内出现的节结构树（由有序去重路径清单按 PATH_SEP 拆段、共享前缀合并）：让引用展示
    # 按层级看见“本切片涉及哪些小节”，不必自行拼前缀。节点为 {"title": str, "children": [...]}。
    # 仅护栏放行产生的跨节合并块（≥2 条路径）非空，单节块 None（归因同 headers_all）。
    section_paths: list[dict[str, Any]] | None = None
    # 续片标记（表格按行拆 / 超长回退切的第 2..n 片）：与上一片同源同节，引用拼装可
    # 据此缝合/标注“接上”；常规装箱为 False（跨节合并的信息由 section_paths 承担）。
    is_continuation: bool = False
    page_start: int | None = None
    page_end: int | None = None


# ==================== 阶段①：解析文档 ====================
@dataclass(slots=True)
class DocumentSource:
    """解析阶段的输入契约：**文件在哪**，不是**文件是什么**。

    出身：原契约是 `parse(file_type=..., raw: bytes)`，逼编排层先把整个文件读回内存——
    上限（settings.upload_max_bytes）以内还好，越接近上限越危险：`bytearray` 累计 +
    `bytes()` 复制就是两份原文件，而底层库本可按路径增量读盘。故契约下移到源描述符，
    由各阶段按需选择最省内存的取用方式（见 resolve / read_bytes / local_path）。

    两种来源，必须且只能给一个：
    - `key`：已落在 file_store 的文件（生产路径）。后端能给本地路径就给路径，
      给不了（对象存储等）才退回整份字节；
    - `raw`：内存里已有的字节（测试与“手上就有内容”的调用方）。此时不假装自己有路径。
    """

    file_type: str
    key: str | None = None
    raw: bytes | None = None

    def __post_init__(self) -> None:
        if (self.key is None) == (self.raw is None):
            raise ValueError("DocumentSource 需要且只需要 key / raw 之一")

    async def local_path(self) -> str | None:
        """可直读的本地文件路径；无本地形态（仅有 raw / 远端后端未落地）→ None。

        返回 str 而非 Path：下游各库的“文件名”入参一律收 str 最稳（python-docx 对
        Path 的支持依版本而异），且这里只是把位置转告出去，不表达任何文件系统语义。
        """
        if self.raw is not None or not self.key:
            return None
        from common.core.file_store import get_storage  # 延迟 import：装配期不拉存储层（同 get_parser 约定）

        path = await get_storage().local_path(self.key)
        return str(path) if path is not None else None

    async def read_bytes(self) -> bytes:
        """整份字节。兜底取法：二进制解析器应优先 resolve() 拿路径，别走这里。"""
        if self.raw is not None:
            return self.raw
        from common.core.file_store import get_storage

        assert self.key is not None  # __post_init__ 已保证 key/raw 恰有其一
        buf = bytearray()
        async for piece in get_storage().read_stream(self.key):
            buf.extend(piece)
        return bytes(buf)

    async def resolve(self) -> str | bytes:
        """给二进制库的最省内存取用形态：本地路径（str）优先，否则整份字节。

        返回值不直接塞给库：PyMuPDF 收 str/bytes 两者，python-docx/pptx/openpyxl 只
        收“路径或文件对象”，字节得先包成 stream—转换口在 _util.as_library_arg。
        拿到路径时原文件字节不常驻，峰值由库的内部增量行为决定。
        """
        path = await self.local_path()
        return path if path is not None else await self.read_bytes()


class DocumentParser(ABC):
    """解析文档：文件源 → ParsedDocument。按 source.file_type 选择不同实现。"""

    @abstractmethod
    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        """把源指向的文件解析为规范化块序列(ParsedDocument.blocks)。

        约定：解析失败（损坏格式、缺依赖）应抛出异常，由编排层捕获并置 status=failed，
        绝不返回半成品文本。寻址仍归上层：解析器只对 source 给的能力提问
        （resolve/read_bytes），**绝不自行拼路径或 import 存储后端**。
        """
        raise NotImplementedError


class LegacyFormatError(ValueError):
    """旧版二进制格式（OLE）无解析器——消息面自带转换指引，供端点/编排层直接透出给用户。"""


class ScannedPageError(ValueError):
    """PDF 含整页图路由页（无文字层/准扫描）但未注入 VisionExtractor——显式失败而非静默丢页。"""


class VisionExtractor(ABC):
    """视觉提取器：位图 → Markdown 文本（LLM 视觉路线，付费、按需升级）。

    PdfParser 在两类页面上调用它（注入时）：
    1. 整页路由页（无文字层扫描页，或“文字层薄+大居中图”的准扫描页）——整页渲染 PNG 提取；
    2. 混合页内容图——仅当本地 OCR 有效字数超阈（表格/截图类“文字在图里”）才升级提取，
       标签级密度的图停在 OCR 文本，不为它花钱（VLM 成本天花板，见 chunk_service/parsers/pdf 模块注释）。
    返回的 Markdown 与文本页走同一条行解析路径（保证 blocks 归一）。
    具体 LLM 客户端实现属外部能力适配层，由装配侧注入；未注入时扫描页抛 ScannedPageError、
    超阈内容图停在“OCR 文本 + 待结构化”标注，绝不调用空提取器。
    """

    @abstractmethod
    async def extract_markdown(self, *, png: bytes, page_no: int) -> str:
        """单页/单图 PNG → Markdown。page_no 为 1-based 物理页码（仅供提示词/日志定位）。

        约定：提取失败抛异常（编排层置 failed）；返回空串视为该图确无可提取内容。
        """
        raise NotImplementedError


class OcrEngine(ABC):
    """本地 OCR 引擎：图片位图 → 纯文本（分级漏斗第一级，零边际成本、付 CPU/内存）。

    对混合页内容图全量运行：识别文本本身进 embedding 服务召回，其有效字数
    同时是 VLM 升级闸门的计数依据。同步 CPU 推理，调用方（解析器）负责移出事件循环。
    未安装/被配置关闭时装配侧 get_ocr() 返回 None——OCR 是增强而非前提，
    缺席时解析器自动退回旧行为（无提取器=占位块；有提取器=全量送 VLM）。
    """

    @abstractmethod
    def recognize(self, png: bytes) -> str:
        """单图 PNG → 识别文本（低置信行应在实现内过滤；无结果返回空串）。"""
        raise NotImplementedError


# ==================== 阶段②：切分文档 ====================
class TextSplitter(ABC):
    """切分文档：纯文本 → 切片草稿列表。策略可插拔（定长 / 递归 / 语义）。"""

    @abstractmethod
    def split(
        self,
        doc: ParsedDocument,
        *,
        chunk_size: int,
        chunk_overlap: int,
    ) -> list[ChunkDraft]:
        """按预算切分并回填 chunk_index / char_count / token_count / 定位元数据。

        约定：纯函数、无 IO；chunk_size / chunk_overlap 由编排层（来自库或全局配置）注入。
        """
        raise NotImplementedError


# ==================== 阶段③：向量化 ====================
class Embedder(ABC):
    """向量化：文本批次 → 归一化向量。与建库时固化的 embedding_model 绑定。"""

    @property
    @abstractmethod
    def model(self) -> str:
        """本 embedder 对应的模型标识（须与 knowledge_bases.embedding_model 一致）。"""

    @property
    @abstractmethod
    def dim(self) -> int:
        """输出向量维度（须与 knowledge_bases.embedding_dim 一致，入库前用于校验 collection）。"""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """返回与 texts 等长、逐条 dim 维的向量。

        约定：批量调用外部 Embedding API，上游负责分批以控限流/显存；
        维度不符或调用失败应抛异常，由编排层置 failed。
        """
        raise NotImplementedError

    async def embed_batches(
        self, texts: list[str]
    ) -> AsyncIterator[list[list[float]]]:
        """逐批产出向量：默认整篇一批，实现可覆盖成真批量流式。

        编排层用它在每批产出后立刻落库——批就是断点续跑的检查点，也是向量侧的内存上限
        （整篇攒着会撞容器 mem_limit）。默认实现等于"没有中间检查点"：仍正确，只是
        不省账单也不省内存，所以新接入的 embedder 应尽量覆盖它。
        """
        if texts:
            yield await self.embed(texts)


# ==================== 阶段③④：向量层 ====================
class VectorIndexer(ABC):
    """入库：把向量写入向量库（Milvus）并回填 MySQL 的 vector_id。

    **边界**：本端口只管向量这一半，不产生切片行、不删切片行——kb_chunks 的写归
    chunk 服务的 KbChunkRepository.replace_from_drafts。两个实现/两个服务各持一侧，
    所以本端口的实现（vector_service/indexer）只被 vector 服务装配。
    提交始终归编排层，本层只 flush/写。
    """

    @abstractmethod
    async def attach_vectors(
        self,
        *,
        kb_id: int,
        document_id: int,
        chunk_ids: list[int],
        vectors: list[list[float]],
        contents: list[str],
    ) -> None:
        """写一批向量（连带正文）并回填这批行的 vector_id（批 = 编排层的检查点单位）。

        约定：chunk_ids / vectors / contents 三者等长同序；写向量用 upsert，重放同一批不会留
        重复实体，因此失败时不必也不应反向清整篇（那一批之外的向量是已经付过账的成果）。
        前置：本实现自行 ensure_collection（首次用到该库时问一次 server，不是每批一次）。

        contents 为什么得跟着走：混合检索的 BM25 那一路就地分词，而分词器的输入列存在
        向量库里（Milvus 原生 BM25 靠 Function 绑定正文列，实测不递 content 直接拒写）。
        它与向量同源同序是硬要求：正文错位不会报错，只会让 BM25 召回与向量召回答非所问。
        """
        raise NotImplementedError

    async def ensure_ready(self, *, kb_id: int) -> None:
        """开嵌之前的可用性探针：确认向量层现在写得进去（并顺手把 collection 备好）。

        为什么单列一个方法，而不是等第一批 attach 去发现：attach 排在 embed **之后**，
        等它报错时这一批 embedding 的钱已经付掉了。向量层整个不可用（挂了 / URI 配错 /
        建库失败）时，代价是"每篇文档各白嵌一批"，而且用户每点一次重摄再白付一批——
        在开始花钱之前先问一句，这笔就归零。

        默认 no-op 是有意的：正确性从来不依赖它（attach_vectors 自带 ensure 前置），
        少实现一次只是退回"第一批发现在花钱"的原状，不会写坏数据。真正的探针在
        vector_service/indexer.py 的 Milvus 实现里。
        """

    @abstractmethod
    async def delete_vectors(self, *, kb_id: int, document_id: int) -> None:
        """按 doc_id 标量清理该文档向量（重切后清孤儿 / 删文档）。缺失即静默。

        只在 chunk 服务**真的重切过**时随触发下发（purge_vectors=True）：续跑场景清了就等于
        销毁已付过账的批次。MySQL 行不在本方法职责内。
        """
        raise NotImplementedError


# ==================== 编排层：跨服务契约 ====================
# 处理进行中的中间态，按**归属服务**分家：启动期复位只该打自己的尸体，否则 chunk 服务
# 重启会把 vector 服务正在跑的 embedding 作业误标 failed（拆分前这个代价由单进程拓扑
# 自动扛着，拆开后必须显式分界）。
CHUNK_IN_FLIGHT: frozenset[DocStatus] = frozenset({DocStatus.PARSING, DocStatus.CHUNKING})
VECTOR_IN_FLIGHT: frozenset[DocStatus] = frozenset({DocStatus.EMBEDDING})
# 对外（api 的“拒在途/拒删”）仍是全集。**chunked 刻意不在内**：它是跨服务交接的稳定停点，
# 唤醒丢失时文档就停在这，必须在在途集之外才能让用户重摄（否则永返 409）。
IN_FLIGHT_STATUSES: frozenset[DocStatus] = CHUNK_IN_FLIGHT | VECTOR_IN_FLIGHT


class HandoffError(RuntimeError):
    """切片已落库但对端没能唤醒：原因给用户，**成果不回收**（指纹与行都已提交，
    重摄会走复用分支只补向量）。单独建类型是为了在日志里与解析/嵌入失败区分。"""


# ==================== 断点续跑：切片产物指纹 ====================
# 解析/切分的产出语义（版面规则、装箱与碎块护栏、表格分片策略…）一旦变更，已落行的质量
# 就与新逻辑不可比，必须整篇重做。file_hash 只认文件不认逻辑，所以版本另立一个整数：
# **改动 chunk_service/parsers 或 chunk_service/splitters 的产出语义时，这里 +1**（不 +1 就等于把
# 质变腌在缓存里：旧行会静默挡住本该发生的全量重摄）。
INGEST_PIPELINE_VERSION = 1


def chunks_fingerprint(file_hash: str) -> str:
    """切片产物的身份：哪个逻辑版本、就着哪份文件产出的。"""
    return f"v{INGEST_PIPELINE_VERSION}:{file_hash}"


# error_message 列宽 512；异常文本截断入库，防溢出回滚雪上加霜
_ERROR_MSG_MAX = 512


class PipelineBase:
    """两个作业处理器的共同部分：定位文档、推进 status、异常归置 failed。

    刻意不含任何阶段适配器（parser/splitter/embedder/indexer 全部在子类）——chunk 服务与
    vector 服务各自只装配自己那一半，共同部分只有 MySQL 侧的状态流转（也是唯一共享的写对象）。
    提交权始终在编排层：适配器只 flush/写，不知道检查点在哪。
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        # 测试可在构造后替换这些仓储属性（注入 fake）
        from common.repositories.kb_repo import (
            KbChunkRepository,
            KbDocumentRepository,
            KnowledgeBaseRepository,
        )

        self.docs = KbDocumentRepository(session)
        self.kbs = KnowledgeBaseRepository(session)
        self.chunks = KbChunkRepository(session)

    async def _load(self, document_id: int) -> KbDocument | None:
        """按 id 定位文档；已删/不存在 → None（调用方静默跳过，不算失败）。"""
        doc = await self.docs.get_by_id(document_id)
        if doc is None:
            logger.warning("摄取跳过：文档 %s 不存在或已删除", document_id)
        return doc

    async def _advance(self, doc: KbDocument, status: DocStatus) -> None:
        """状态流转独立提交：前端轮询/崩溃现场都能看到中间态。"""
        doc.status = status
        await self._session.commit()

    async def _mark_failed(
        self, doc: KbDocument, exc: Exception, *, step: DocStatus | None = None
    ) -> None:
        """置 failed + 透出给用户的原因与失败阶段；先回滚坏会话，再把状态写下去。

        顺序是关键：任一阶段的 SQL 异常（如 kb_chunks 的 1048 NOT NULL 冲突）会把会话打成
        pending-rollback，此时直接 commit 必抛 PendingRollbackError 且**改动一并作废**——
        旧写法 rollback 后就收工，结果是 status 与 error_message 双双丢失，文档永久停在最后一次
        成功提交的在途态（parsing/chunking/embedding），而 prepare_ingest 拒绝在途文档，重摄只能 409。
        回滚会丢弃未提交的赋值（真 ORM 会把对象整体过期），所以状态必须在回滚**之后**重新赋一次；
        failed_step 同理，但它必须在回滚**之前**取——`doc.status` 到了回滚后就读不到在途阶段了。

        step 由调用点声明（它比谁都知道自己在哪一段）：chunk 侧交接失败时 status 已停在
        chunked，不声明就会被当成“不是三段之一”而丢掉阶段。省略时回退到当前在途 status；
        两者都拿不到（复用判定、指纹拦截这类前置失败）就写 NULL，让读方知道“阶段未知”
        而不是相信一个好看的默认值。
        """
        failed_step = step if step in IN_FLIGHT_STATUSES else None
        if failed_step is None and doc.status in IN_FLIGHT_STATUSES:
            failed_step = DocStatus(doc.status)
        reason = str(exc)[:_ERROR_MSG_MAX]
        try:
            await self._session.rollback()  # 先清坏态；健康会话上回滚也只是空操作，不伤已提交的中间态
        except Exception:  # noqa: BLE001 - 连接本身已断，后面写库必然失败，不再抱期望
            logger.exception("置 failed 前回滚失败（连接已坏）：doc=%s", doc.id)
            return
        doc.status = DocStatus.FAILED
        doc.error_message = reason
        doc.failed_step = failed_step.value if failed_step else None
        try:
            await self._session.commit()
        except Exception:  # noqa: BLE001
            await self._session.rollback()
            logger.exception("置 failed 时会话提交失败：doc=%s", doc.id)


# ==================== 启动期复位 ====================
# 复位原因按归属服务分开写：光说“处理被打断”不够——断在解析还是断在向量，
# 用户要不要重跑、会不会重付 embedding 账单，是两件不同的事
CHUNK_INTERRUPTED_MSG = "解析切分被服务重启打断，请重新摄取（上一轮已切好的片段不会重做）"
VECTOR_INTERRUPTED_MSG = "向量化被服务重启打断，请重新摄取（切片已在库，只补向量）"


async def reset_interrupted_ingests(
    session: AsyncSession, statuses: frozenset[DocStatus], *, reason: str
) -> int:
    """进程启动时把**本服务自己**那段残留的在途文档打成 failed，返回影响行数。

    为什么无条件 bulk update 而不是“对账后再决定”：进程刚起时不可能有本进程的在途作业，
    任何属于自己那段的中间态都是崩溃/重启留下的尸体。它们既不会被继续推进，又因
    prepare_ingest 拒绝在途文档而把用户重摄的路焊死（永返 409），所以留着比重跑一次贵得多。

    statuses 必传且只该传自己那组（CHUNK_IN_FLIGHT / VECTOR_IN_FLIGHT）：拆服务后
    “进程刚起不可能有在途作业”这个前提只对自己的段成立，拿全集去复位就是把对端
    正在跑的作业打成 failed（那才是真 bug）。刻意仍不做租约/心跳表，当前量级不值。

    逐状态各发一条 UPDATE 而不是一条 in_() ：尸体断在解析还是断在向量得分开记，
    否则前端只能回到 chunk_count 猜那段的老路。也不能写成 `failed_step = status`：
    MySQL 的 SET 是从左到右就地生效的，先跑 `status='failed'` 再取 status 就只会拿到新值。
    """
    total = 0
    for st in sorted(statuses, key=lambda s: s.value):
        result = await session.execute(
            update(KbDocument)
            .where(
                KbDocument.status == st,
                KbDocument.del_flag == 0,
            )
            .values(status=DocStatus.FAILED, failed_step=st.value, error_message=reason)
        )
        total += result.rowcount or 0
    await session.commit()
    return total
