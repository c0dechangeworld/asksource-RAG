"""文档处理流水线：解析文档 → 切分文档 → 向量化 → 入库（接口契约 + 编排实现）。

本模块前半部定义阶段间数据契约与四个可插拔适配器接口（具体实现落 app/core：
parsers/splitters/embedding/vector_indexer）；后半部 DocumentProcessor/ingest_document_pipeline
实现**编排与状态流转**：读文件、驱动四阶段、读写 MySQL、异常归置为 failed。

状态机（kb_documents.status，见 models.kb_document.DocStatus）：
    pending → parsing → chunking → embedding → ready
                                    ↘ failed（任一阶段异常）
四个关键词与状态一一映射：解析=parsing、切分=chunking、向量化+入库=embedding、
收尾=ready。入库不再是独立一段：② 切分完就整批落行（chunk_count 与指纹同批提交），
③ 每嵌完一批就回填一次 vector_id——行与批就是断点续跑的两个检查点。
每阶段流转后立即 commit：后台作业的运行态前端轮询可见，崩溃残留也定得住 failed。

断点续跑（为什么重摄不必整篇重来）：
- 文档带 chunks_fingerprint = v{INGEST_PIPELINE_VERSION}:{file_hash}。一致 → 跳过 ①②，
  只补 vector_id IS NULL 的那些行；不一致（版本 bump / 换文件 / 首次跑这套代码）→ 整篇重建。
- 向量层未启用时产物同样是"已落行、未回填"，所以配好 Milvus 后重摄只补向量、不重解析。
- 检查点只在**瞬时失败**（网络/限流/OOM）上有价值；确定性错误重跑照样失败，只是快一点。
- 重启留下的在途态（parsing/chunking/embedding）由启动期复位统一打成 failed（见
  reset_interrupted_ingests），否则 prepare_ingest 会拒绝在途文档、重摄永远 409。

分层约定（与既有 core/services 边界对齐）：
- 四阶段是**可插拔适配器**（DocumentParser / TextSplitter / Embedder / VectorIndexer），
  其具体实现置于 app/core（与 file_store、vector_store 同级的"外部能力适配层"）；
  装配侧对 core 的 import 一律延迟到函数内，避免载入期环依赖（同 get_parser 模式）。
- 内存契约（阶段①）：编排层递给解析器的是 DocumentSource（文件在哪），不是文件字节——
  二进制库按路径增量读盘、文本类嗅编码直读 str，整份字节只是"无本地形态"时的兜底；
  大文档另受进程内信号量限并发（见 _memory_gate），因为摄取跑在 API 进程里。
- 降级契约（与 vector_store 的"优雅 no-op"同源）：MILVUS_URI 未配置 → 向量层未启用，
  流水线照跑，只跳嵌入与 Milvus 写（切片落 MySQL、vector_id NULL，开向量层后走续跑）；
  向量层启用但 DASHSCOPE_API_KEY 缺失 → 装配期显式报错置 failed，静默不写向量是检索质量陷阱。
- 触发：两个入口都复用统一作业入口 ingest_document_pipeline（见文末）——
  上传端点 payload.immediate_index=True 传请求会话同步跑；False 与 ingest 端点走 post-commit 后台
  作业（BackgroundTasks / Celery），届时 ingest_document_pipeline 自开独立会话。
"""
from __future__ import annotations

import asyncio
import logging
import time
import weakref
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.kb_document import DocStatus, KbDocument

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
        from app.core.file_store import get_storage  # 延迟 import：装配期不拉存储层（同 get_parser 约定）

        path = await get_storage().local_path(self.key)
        return str(path) if path is not None else None

    async def read_bytes(self) -> bytes:
        """整份字节。兜底取法：二进制解析器应优先 resolve() 拿路径，别走这里。"""
        if self.raw is not None:
            return self.raw
        from app.core.file_store import get_storage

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
    写入分两段（persist_chunks / attach_vectors）以对齐检查点；提交始终归编排层。
    """

    @abstractmethod
    async def persist_chunks(
        self,
        *,
        kb_id: int,
        document_id: int,
        drafts: list[ChunkDraft],
        create_user_id: int,
        create_by: str,
    ) -> list[int]:
        """② 切分后整批落行（vector_id 保持 NULL），按 drafts 顺序返回 chunk id 列表。

        约定：
        - 幂等：同 document 先清旧向量与旧行再写，重处理不残留（返回的 id 全为新值）。
        - 审计归属：create_user_id/create_by 由编排层从所属文档继承（切片没有自己的操作人）。
          kb_chunks 这两列 NOT NULL 且无默认，漏传不是“审计信息缺失”而是整批 INSERT 崩掉。
        - 只 flush 不 commit：行与 doc.chunks_fingerprint / chunk_count 必须同批提交。
        """
        raise NotImplementedError

    @abstractmethod
    async def attach_vectors(
        self,
        *,
        kb_id: int,
        document_id: int,
        chunk_ids: list[int],
        vectors: list[list[float]],
    ) -> None:
        """写一批向量并回填这批行的 vector_id（批 = 编排层的检查点单位）。

        约定：chunk_ids 与 vectors 等长同序；写向量用 upsert，重放同一批不会留重复实体，
        因此失败时不必也不应反向清整篇（那一批之外的向量是已经付过账的成果）。
        前置：本实现自行 ensure_collection（首次用到该库时问一次 server，不是每批一次）。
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

# ==================== 断点续跑：切片产物指纹 ====================
# 解析/切分的产出语义（版面规则、装箱与碎块护栏、表格分片策略…）一旦变更，已落行的质量
# 就与新逻辑不可比，必须整篇重做。file_hash 只认文件不认逻辑，所以版本另立一个整数：
# **改动 app/core/parsers 或 app/core/splitters 的产出语义时，这里 +1**（不 +1 就等于把
# 质变腌在缓存里：旧行会静默挡住本该发生的全量重摄）。
INGEST_PIPELINE_VERSION = 1


def chunks_fingerprint(file_hash: str) -> str:
    """切片产物的身份：哪个逻辑版本、就着哪份文件产出的。"""
    return f"v{INGEST_PIPELINE_VERSION}:{file_hash}"


# error_message 列宽 512；异常文本截断入库，防溢出回滚雪上加霜
_ERROR_MSG_MAX = 512


class DocumentProcessor:
    """流水线编排：载入文档 → 解析 → 切分 → 向量化 → 入库，逐步推进 status，异常置 failed。

    通过依赖注入持有四阶段适配器（便于替换与单测）；持有 AsyncSession 以按 document_id
    定位文档、流转 status / error_message、回填 chunk_count。embedder 为 None 表示
    向量层未启用（装配侧决定），此时跳过嵌入阶段、切片仅落 MySQL（vector_id NULL）。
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
        from app.repositories.kb_repo import (
            KbChunkRepository,
            KbDocumentRepository,
            KnowledgeBaseRepository,
        )

        self.docs = KbDocumentRepository(session)
        self.kbs = KnowledgeBaseRepository(session)
        self.chunks = KbChunkRepository(session)

    async def ingest_document(self, *, document_id: int) -> None:
        """端到端处理一篇已上传（status=pending/failed/ready 重做）的文档。

        幂等与并发：处于中间态（别的作业在跑）或文档已删 → 静默跳过。
        重做时 persist_chunks 自带"先清后写"，向量写入靠 upsert 保证重放幂等；
        上一轮指纹一致的成果不重做（见 _resume_todo），所以 failed 文档重摄只补未向量化的那部分。
        """
        doc = await self.docs.get_by_id(document_id)
        if doc is None:
            logger.warning("摄取跳过：文档 %s 不存在或已删除", document_id)
            return
        if doc.status in IN_FLIGHT_STATUSES:
            logger.warning("摄取跳过：文档 %s 正在处理中（status=%s）", document_id, doc.status)
            return

        try:
            todo = await self._resume_todo(doc)
            if todo is None:
                # ① 解析：只把“文件在哪”交给解析器（DocumentSource），由各格式按需选最省内存的
                # 取法：二进制库按路径增量读盘、文本类嗅编码直读 str；体积上限仍由
                # settings.upload_max_bytes 在上传侧兜住（量级随部署配置变，注释不写死数字）
                await self._advance(doc, DocStatus.PARSING)
                parsed = await self.parser.parse(
                    source=DocumentSource(file_type=doc.file_type, key=doc.file_path)
                )

                # ② 切分（纯函数，无 IO）+ 整批落行：解析与切分的成果从此不再受后段成败牵连
                # 空切片也走 persist_chunks，以清掉重做前可能残留的旧行/旧向量
                await self._advance(doc, DocStatus.CHUNKING)
                drafts = self.splitter.split(
                    parsed, chunk_size=self._chunk_size, chunk_overlap=self._chunk_overlap
                )
                # 切片的审计创建人=文档上传者：kb_documents 这两列同样 NOT NULL，已提交行必有值，
                # 直接继承即可（切片没有独立的操作人上下文，也不该去猜“当前登录用户”）
                chunk_ids = await self.indexer.persist_chunks(
                    kb_id=doc.kb_id,
                    document_id=doc.id,
                    drafts=drafts,
                    create_user_id=doc.create_user_id,
                    create_by=doc.create_by,
                )
                # 行数与指纹同一事务提交：续跑侧拿指纹当“这批行是谁产的”的凭据，两者必须一起成立
                doc.chunk_count = len(drafts)
                doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
                await self._session.commit()  # 检查点一：切片已在库里
                todo = list(zip(chunk_ids, (d.content for d in drafts), strict=True))
            else:
                logger.info("摄取续跑：doc=%s 待补向量 %d 片（指纹一致，跳过解析与切分）",
                            document_id, len(todo))

            # ③ 向量化 + 逐批入库：向量层未启用（embedder=None）时整段跳过，行保持 vector_id NULL
            if todo and self.embedder is not None:
                await self._advance(doc, DocStatus.EMBEDDING)
                cursor = 0
                async for vectors in self.embedder.embed_batches(
                    [content for _, content in todo]
                ):
                    ids = [cid for cid, _ in todo[cursor : cursor + len(vectors)]]
                    await self.indexer.attach_vectors(
                        kb_id=doc.kb_id, document_id=doc.id, chunk_ids=ids, vectors=vectors
                    )
                    cursor += len(vectors)
                    # 检查点二（批级）：这一批的请求与 vector_id 同时成立，下一轮不再重付
                    await self._session.commit()

            if todo and self.embedder is None:
                logger.warning(
                    "向量层未启用，切片仅落 MySQL（检索不可用）: kb_id=%s doc_id=%s chunks=%d",
                    doc.kb_id, document_id, len(todo),
                )

            # ④ 收尾：上一轮的失败原因在此清空（chunk_count 要么 ② 已写要么续跑侧已补）
            doc.error_message = None
            await self._advance(doc, DocStatus.READY)
            logger.info("摄取完成：doc=%s chunks=%d", document_id, doc.chunk_count)
        except Exception as exc:  # noqa: BLE001 - 流水线任何异常都归置 failed，绝不穿抛
            logger.exception("摄取失败：doc=%s", document_id)
            await self._mark_failed(doc, exc)

    async def _resume_todo(self, doc: KbDocument) -> list[tuple[int, str]] | None:
        """可续跑则返回待向量化清单 [(chunk_id, content)]；不可续跑返回 None（走全量重建）。

        判据只看指纹：版本对不上（解析/切分语义改过）或文件对不上 → 旧行不可信。
        指纹对不上是常态而非异常：首次跑这套代码、版本 bump、历史存量行都走全量重建。
        chunk_count 顺手从现存行数取回：prepare_ingest 会把它复位成 0，续跑侧不重切分就没人重算它。
        边界：部分行被外力清走本层无从发现（指纹不带行数，那是要给对账脚本的活）；整批行全无
        则是下方一句 count==0 护栏能拒住的，宁可重做也别 ready 成"0 行可检索"。
        """
        if doc.chunks_fingerprint != chunks_fingerprint(doc.file_hash):
            return None
        count = await self.chunks.count_by_document(doc.id)
        # 非空文档不可能切成 0 行：“指纹在而行全无”只剩这一种 cheap 可见的信号
        if count == 0 and doc.file_size > 0:
            logger.warning("续跑作废：doc=%s 指纹在而切片行全无，转全量重建", doc.id)
            return None
        doc.chunk_count = count
        return await self.chunks.unvectorized(doc.id)

    async def _advance(self, doc: KbDocument, status: DocStatus) -> None:
        """状态流转独立提交：前端轮询/崩溃现场都能看到中间态。"""
        doc.status = status
        await self._session.commit()

    async def _mark_failed(self, doc: KbDocument, exc: Exception) -> None:
        """置 failed + 透出给用户的原因；先回滚坏会话，再把状态写下去。

        顺序是关键：任一阶段的 SQL 异常（如 kb_chunks 的 1048 NOT NULL 冲突）会把会话打成
        pending-rollback，此时直接 commit 必抛 PendingRollbackError 且**改动一并作废**——
        旧写法 rollback 后就收工，结果是 status 与 error_message 双双丢失，文档永久停在最后一次
        成功提交的在途态（parsing/chunking/embedding），而 prepare_ingest 拒绝在途文档，重摄只能 409。
        回滚会丢弃未提交的赋值（真 ORM 会把对象整体过期），所以状态必须在回滚**之后**重新赋一次。
        """
        reason = str(exc)[:_ERROR_MSG_MAX]
        try:
            await self._session.rollback()  # 先清坏态；健康会话上回滚也只是空操作，不伤已提交的中间态
        except Exception:  # noqa: BLE001 - 连接本身已断，后面写库必然失败，不再抱期望
            logger.exception("置 failed 前回滚失败（连接已坏）：doc=%s", doc.id)
            return
        doc.status = DocStatus.FAILED
        doc.error_message = reason
        try:
            await self._session.commit()
        except Exception:  # noqa: BLE001
            await self._session.rollback()
            logger.exception("置 failed 时会话提交失败：doc=%s", doc.id)


# ==================== 通用作业入口 ====================
# ---- 大文档并发闸门（内存保护）----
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

    真实边界：本闸门只在**本进程本事件循环**内生效——uvicorn 开 n 个 worker 时
    全局大文档并发上限就是 n×ingest_large_concurrency，要真隔离得换独立 worker。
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


# ==================== 启动期复位 ====================
# 复位原因要给用户可读的行动指引，而不是堆栈：文档本身没坏，重摄一次即可
_INTERRUPTED_MSG = "处理被服务重启打断，请重新摄取"


async def reset_interrupted_ingests(session: AsyncSession) -> int:
    """进程启动时把上一代残留的在途文档打成 failed，返回影响行数。

    为什么无条件 bulk update 而不是“对账后再决定”：进程刚起时不可能有**本进程**的在途作业，
    任何中间态都是崩溃/重启留下的尸体。它们既不会被继续推进，又因 prepare_ingest 拒绝在途
    文档而把用户重摄的路焊死（永远 409），所以留着比重跑一次贵得多。

    已知代价：多 worker 部署下，重启其中一个 worker 会把**别的 worker 正在跑**的作业也误标
    failed。这里刻意不区分归属（那要租约/心跳表，当前量级不值）：误标只影响状态展示，作业
    收尾时自己的 _advance 会把它覆盖回 ready；且没有自动重摄机制，不会因此双跑同一篇文档。
    """
    result = await session.execute(
        update(KbDocument)
        .where(
            KbDocument.status.in_(sorted(IN_FLIGHT_STATUSES)),
            KbDocument.del_flag == 0,
        )
        .values(status=DocStatus.FAILED, error_message=_INTERRUPTED_MSG)
    )
    await session.commit()
    return result.rowcount or 0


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
    # 闸门围整条作业而非只围解析：解析块流、切片草稿与向量列三者共存到入库才释放；
    # 嵌入的网络等待也在闸门内，那是拿内存安全换吞吐、当前量级下可接受的代价
    async with _memory_gate(doc.file_size):
        await processor.ingest_document(document_id=document_id)
