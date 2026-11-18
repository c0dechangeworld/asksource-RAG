"""文档处理流水线：解析文档 → 切分文档 → 向量化 → 入库（接口契约 + 编排实现）。

本模块前半部定义阶段间数据契约与四个可插拔适配器接口（具体实现落 app/core：
parsers/splitters/embedding/vector_indexer）；后半部 DocumentProcessor/ingest_document_pipeline
实现**编排与状态流转**：读文件、驱动四阶段、读写 MySQL、异常归置为 failed。

状态机（kb_documents.status，见 models.kb_document.DocStatus）：
    pending → parsing → chunking → embedding → ready
                                    ↘ failed（任一阶段异常）
四个关键词与状态一一映射：解析=parsing、切分=chunking、向量化=embedding、
入库=embedding 尾→ready（写入向量库 + 落 kb_chunks 并回填 chunk_count）。
每阶段流转后立即 commit：后台作业的运行态前端轮询可见，崩溃残留也定得住 failed。

分层约定（与既有 core/services 边界对齐）：
- 四阶段是**可插拔适配器**（DocumentParser / TextSplitter / Embedder / VectorIndexer），
  其具体实现置于 app/core（与 file_store、vector_store 同级的"外部能力适配层"）；
  装配侧对 core 的 import 一律延迟到函数内，避免载入期环依赖（同 get_parser 模式）。
- 降级契约（与 vector_store 的"优雅 no-op"同源）：MILVUS_URI 未配置 → 向量层未启用，
  流水线照跑，只跳嵌入与 Milvus 写（切片落 MySQL、vector_id NULL）；向量层启用但
  DASHSCOPE_API_KEY 缺失 → 装配期显式报错置 failed，静默不写向量是检索质量陷阱。
- 触发：两个入口都复用统一作业入口 ingest_document_pipeline（见文末）——
  上传端点 payload.immediate_index=True 传请求会话同步跑；False 与 ingest 端点走 post-commit 后台
  作业（BackgroundTasks / Celery），届时 ingest_document_pipeline 自开独立会话。
"""
from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kb_document import DocStatus, KbDocument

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
class DocumentParser(ABC):
    """解析文档：原始文件字节 → ParsedDocument。按 file_type 选择不同实现。"""

    @abstractmethod
    async def parse(self, *, file_type: str, raw: bytes) -> ParsedDocument:
        """把原始字节解析为规范化块序列(ParsedDocument.blocks)。

        约定：解析失败（损坏格式、缺依赖）应抛出异常，由编排层捕获并置 status=failed，
        绝不返回半成品文本。raw 由上层从 file_store 读回后传入，解析器不自行寻址文件。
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
       标签级密度的图停在 OCR 文本，不为它花钱（VLM 成本天花板，见 core/parsers/pdf 模块注释）。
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


# 旧版 Office 二进制格式 → 对应的 OOXML 新格式；解析库（python-docx/pptx/openpyxl）只吃 OOXML，
# 与其在摄取失败时报“未实现”，不如在工厂分派时就明确引导用户手动转换后重新上传。
_LEGACY_CONVERSION_HINTS: dict[str, str] = {"ppt": "pptx", "doc": "docx", "xls": "xlsx"}


def get_parser(file_type: str) -> DocumentParser:
    """按文件类型返回解析器实例（docx/pptx/xlsx/md/txt/csv/tsv/html/json/...）。未注册类型抛错。

    旧版 ppt/doc/xls 抛 LegacyFormatError，消息中提示转换为对应新格式；
    其余未注册类型由 core 注册表抛 ValueError。
    注册表与具体解析器实现落在 app/core/parsers；此处延迟委托，既约定装配入口，
    又避免 core↔services 在载入期相互 import。
    """
    target = _LEGACY_CONVERSION_HINTS.get(file_type.lower())
    if target is not None:
        raise LegacyFormatError(
            f".{file_type} 为旧版二进制格式，暂不支持解析；请先用 Office/WPS 另存为 .{target} 后重新上传"
        )

    from app.core.parsers import get_parser as _impl

    return _impl(file_type)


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


def get_splitter(
    strategy: str = "heading_aware", *, file_type: str | None = None, **kwargs
) -> TextSplitter:
    """按策略名返回切分器实例（heading_aware/recursive/semantic/...）。未注册则抛错。

    与 get_parser 对称：注册表与具体实现落在 app/core/splitters；此处延迟委托，
    既约定装配入口，又避免 core↔services 载入期相互 import（标题感知策略已落地）。
    file_type/kwargs 透传给 core 侧：装配时传 doc.file_type 即可按类型解析护栏比例（Settings 驱动）。
    """
    from app.core.splitters import get_splitter as _impl

    return _impl(strategy, file_type=file_type, **kwargs)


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


def get_embedder(model: str, *, api_key: str | None = None) -> Embedder:
    """按模型标识（如 dashscope:text-embedding-v3）返回 Embedder。未接入/缺凭据抛 ValueError。

    与 get_parser/get_splitter 对称：实现落在 app/core/embedding；此处延迟委托。
    是否需要嵌入由装配侧（_run_with_session）按向量层开关决定，未启用时不会调到这里。
    api_key：超管在系统设置页填写、密文存库的 key（装配层解出后显式传入）；
    传 None 时 builder 落各自 .env 兜底，core 不查库。
    """
    from app.core.embedding import get_embedder as _impl

    return _impl(model, api_key=api_key)


# ==================== 阶段④：入库 ====================
class VectorIndexer(ABC):
    """入库：把"切片 + 向量"写入向量库（Milvus）并回填 MySQL 关联。

    落点：内部组合 app/core/vector_store（insert/delete 原语已备）与 kb_chunks 行写入
    （实现见 app/core/vector_indexer）；此处仅约定语义，编排层不直接触碰 Milvus。
    """

    @abstractmethod
    async def index(
        self,
        *,
        kb_id: int,
        document_id: int,
        drafts: list[ChunkDraft],
        vectors: list[list[float]],
    ) -> list[int]:
        """写入向量并落 kb_chunks 行，按 drafts 顺序返回各切片的 vector_id（Milvus 主键）。

        约定：
        - drafts 与 vectors 等长、按 chunk_index 对齐；写入时 vector_id 回填到对应行。
        - 幂等：同 document 重处理须先 delete_document 再重建，避免孤儿向量/切片。
        - 前置：调用方（或本实现）须已 ensure_collection(kb_id, dim)。
        """
        raise NotImplementedError

    @abstractmethod
    async def delete_document(self, *, kb_id: int, document_id: int) -> None:
        """按 doc_id 标量清理该文档向量（删文档 / 重处理的前置动作）。缺失即静默。"""
        raise NotImplementedError


# ==================== 编排层 ====================
# 处理进行中的中间态：后台作业据此互斥（同文档并发摄取只跑一个）
IN_FLIGHT_STATUSES: frozenset[DocStatus] = frozenset(
    {DocStatus.PARSING, DocStatus.CHUNKING, DocStatus.EMBEDDING}
)

# error_message 列宽 512；异常文本截断入库，防溢出回滚雪上加霜
_ERROR_MSG_MAX = 512


class DocumentProcessor:
    """流水线编排：载入文档 → 解析 → 切分 → 向量化 → 入库，逐步推进 status，异常置 failed。

    通过依赖注入持有四阶段适配器（便于替换与单测）；持有 AsyncSession 以按 document_id
    定位文档、流转 status / error_message、回填 chunk_count。embedder 为 None 表示
    向量层未启用（装配侧决定），此时跳过嵌入阶段、切片仅落 MySQL。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        parser: DocumentParser,
        splitter: TextSplitter,
        embedder: Embedder | None,
        indexer: VectorIndexer,
        chunk_size: int = 800,
        chunk_overlap: int = 100,
    ) -> None:
        self._session = session
        self.parser = parser
        self.splitter = splitter
        self.embedder = embedder
        self.indexer = indexer
        # 配置事故地板（对齐 chunk_markdown 入口护栏）：真实文档里过小的预算几乎必然是
        # 误配，与其放大成千块碎片白耗 embedding，不如收敛到下限；overlap 超过半预算
        # 会让窗口推进退化（切片几乎不前进）。门槛放编排层而非切分器 split()：split 是
        # 纯函数，单测用小预算驱动装箱是合法用法。
        self._chunk_size = max(100, int(chunk_size))
        self._chunk_overlap = max(0, min(int(chunk_overlap), self._chunk_size // 2))
        # 测试可在构造后替换这些仓储属性（注入 fake）
        from app.repositories.kb_repo import KbDocumentRepository, KnowledgeBaseRepository

        self.docs = KbDocumentRepository(session)
        self.kbs = KnowledgeBaseRepository(session)

    async def ingest_document(self, *, document_id: int) -> None:
        """端到端处理一篇已上传（status=pending/failed/ready 重做）的文档。

        幂等与并发：处于中间态（别的作业在跑）或文档已删 → 静默跳过；
        重做时 index 自带"先清后写"，失败由 index 实现自愈清理，本层只负责置 failed。
        """
        doc = await self.docs.get_by_id(document_id)
        if doc is None:
            logger.warning("摄取跳过：文档 %s 不存在或已删除", document_id)
            return
        if doc.status in IN_FLIGHT_STATUSES:
            logger.warning("摄取跳过：文档 %s 正在处理中（status=%s）", document_id, doc.status)
            return

        try:
            # ① 解析：流式读回原始字节（上限 upload_max_bytes，50MB 级可整体入内存）
            await self._advance(doc, DocStatus.PARSING)
            raw = await self._read_raw(doc)
            parsed = await self.parser.parse(file_type=doc.file_type, raw=raw)

            # ② 切分（纯函数，无 IO）
            await self._advance(doc, DocStatus.CHUNKING)
            drafts = self.splitter.split(
                parsed, chunk_size=self._chunk_size, chunk_overlap=self._chunk_overlap
            )

            # ③ 向量化：向量层未启用（embedder=None）时整段跳过
            vectors: list[list[float]] = []
            if drafts and self.embedder is not None:
                await self._advance(doc, DocStatus.EMBEDDING)
                vectors = await self.embedder.embed([d.content for d in drafts])

            # ④ 入库 + 回填：空切片也走 index，以清掉重做前可能残留的旧行/旧向量
            await self.indexer.index(
                kb_id=doc.kb_id, document_id=doc.id, drafts=drafts, vectors=vectors
            )
            doc.chunk_count = len(drafts)
            doc.error_message = None
            await self._advance(doc, DocStatus.READY)
            logger.info("摄取完成：doc=%s chunks=%d", document_id, len(drafts))
        except Exception as exc:  # noqa: BLE001 - 流水线任何异常都归置 failed，绝不穿抛
            logger.exception("摄取失败：doc=%s", document_id)
            await self._mark_failed(doc, exc)

    async def _advance(self, doc: KbDocument, status: DocStatus) -> None:
        """状态流转独立提交：前端轮询/崩溃现场都能看到中间态。"""
        doc.status = status
        await self._session.commit()

    async def _read_raw(self, doc: KbDocument) -> bytes:
        from app.core.file_store import get_storage

        buf = bytearray()
        async for chunk in get_storage().read_stream(doc.file_path):
            buf.extend(chunk)
        return bytes(buf)

    async def _mark_failed(self, doc: KbDocument, exc: Exception) -> None:
        """置 failed + 透出给用户的原因；会话已坏时只记日志，不再抱期望写库。"""
        doc.status = DocStatus.FAILED
        doc.error_message = str(exc)[:_ERROR_MSG_MAX]
        try:
            await self._session.commit()
        except Exception:  # noqa: BLE001
            await self._session.rollback()
            logger.exception("置 failed 时会话提交失败：doc=%s", doc.id)


# ==================== 通用作业入口 ====================
async def ingest_document_pipeline(document_id: int, *, session: AsyncSession | None = None) -> None:
    """摄取作业的统一入口：upload(immediate_index) 与 ingest 两个端点、后台/Celery 都复用它。

    职责=装配四阶段适配器 + 会话管理 + 调 DocumentProcessor.ingest_document；
    “后台”只是它的一种运行上下文而非定义本身——是否独立开会话由 session 参数决定：

    - session=None：自开 AsyncSessionLocal（BackgroundTasks / Celery worker 场景，请求会话此时已
      关闭）。须 post-commit 触发才能读到已提交的文档行；失败仅记日志并置 status=failed，
      绝不回滚已返回给用户的响应。
    - session 传入：在调用方既有会话/事务内同步跑完（upload 的 immediate_index=True 走这条，
      直接复用请求事务，读得到同事务内 flush 但尚未 commit 的文档行）。

    2C4G 下同步入口会阻塞请求直至解析+嵌入完成，仅适合小文档“返回即就绪”；大文档宜异步。
    """
    if session is not None:
        await _run_with_session(session, document_id)
        return

    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as own:
        try:
            await _run_with_session(own, document_id)
        except Exception:  # noqa: BLE001 - 后台末道防线：processor 已自处理大部分异常，这里兜住装配/提交崩溃
            logger.exception("后台摄取异常：doc=%s", document_id)


async def _run_with_session(session: AsyncSession, document_id: int) -> None:
    """装配四阶段适配器并驱动一次摄取。装配失败（旧格式/未注册类型/缺 key）也置 failed。"""
    from app.core import vector_store
    from app.repositories.kb_repo import KbDocumentRepository, KnowledgeBaseRepository

    docs = KbDocumentRepository(session)
    doc = await docs.get_by_id(document_id)
    if doc is None:
        logger.warning("摄取跳过：文档 %s 不存在或已删除", document_id)
        return
    kb = await KnowledgeBaseRepository(session).get_by_id(doc.kb_id)
    if kb is None:  # 库已软删（正常情况下文档行也应已删，防窗口）
        logger.warning("摄取跳过：文档 %s 所属库 %s 不存在", document_id, doc.kb_id)
        return

    try:
        parser = get_parser(doc.file_type)
        # 按文件类型解析切分参数（如 pptx 护栏=0 保逐页溯源）；具体映射表在 Settings
        splitter = get_splitter(file_type=doc.file_type)
        # 向量层启用才需要 embedder；未启用降级为“只切分落 MySQL，vector_id NULL”
        embedder = None
        if vector_store.is_enabled():
            # key 优先级：超管前端填写（DB 密文）> provider 的 .env 兜底（传 None 即落兜底）
            from app.services.system_setting_service import SystemSettingService

            db_api_key = await SystemSettingService(session).get_embedder_api_key(
                kb.embedding_model
            )
            embedder = get_embedder(kb.embedding_model, api_key=db_api_key)
        from app.core.vector_indexer import MilvusChunkIndexer

        indexer = MilvusChunkIndexer(session, dim=kb.embedding_dim)
    except Exception as exc:  # noqa: BLE001 - 装配期失败对用户可见地落在文档上，而非只进日志
        logger.warning("摄取装配失败：doc=%s (%s)", document_id, exc)
        doc.status = DocStatus.FAILED
        doc.error_message = str(exc)[:_ERROR_MSG_MAX]
        await session.commit()
        return

    processor = DocumentProcessor(
        session, parser=parser, splitter=splitter, embedder=embedder, indexer=indexer
    )
    await processor.ingest_document(document_id=document_id)
