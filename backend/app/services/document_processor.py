"""文档处理流水线接口定义：解析文档 → 切分文档 → 向量化 → 入库。

本模块**只定义接口契约**（签名 / 类型 / 语义），不含任何具体实现：抽象方法留空、
具体占位方法一律 `raise NotImplementedError`。待解析器、切分策略、Embedding 客户端、
向量写入分别落地后填充。

状态机（kb_documents.status，见 models.kb_document.DocStatus）：
    pending → parsing → chunking → embedding → ready
                                    ↘ failed（任一阶段异常）
四个关键词与状态一一映射：解析=parsing、切分=chunking、向量化=embedding、
入库=embedding 尾→ready（写入向量库 + 落 kb_chunks 并回填 chunk_count）。

分层约定（与既有 core/services 边界对齐）：
- 四阶段是**可插拔适配器**（DocumentParser / TextSplitter / Embedder / VectorIndexer），
  其具体实现宜置于 app/core（与 file_store、vector_store 同级的"外部能力适配层"），
  本文件仅约定其接口。
- DocumentProcessor 负责**编排与状态流转**：读文件、驱动四阶段、读写 MySQL
  （kb_documents / kb_chunks）、异常归置为 failed；通过依赖注入持有上述适配器，便于替换与单测。
- 触发：两个入口都复用统一作业入口 ingest_document_pipeline（见文末）——
  上传端点 payload.immediate_index=True 传请求会话同步跑；False 与 ingest 端点走 post-commit 后台
  作业（BackgroundTasks / Celery），届时 ingest_document_pipeline 自开独立会话。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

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


def get_splitter(strategy: str = "heading_aware") -> TextSplitter:
    """按策略名返回切分器实例（heading_aware/recursive/semantic/...）。未注册则抛错。

    与 get_parser 对称：注册表与具体实现落在 app/core/splitters；此处延迟委托，
    既约定装配入口，又避免 core↔services 载入期相互 import（标题感知策略已落地）。
    """
    from app.core.splitters import get_splitter as _impl

    return _impl(strategy)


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


# ==================== 阶段④：入库 ====================
class VectorIndexer(ABC):
    """入库：把"切片 + 向量"写入向量库（Milvus）并回填 MySQL 关联。

    落点：内部组合 app/core/vector_store（补 insert/query 原语）与 KbChunkRepository
    （落 kb_chunks 行）；此处仅约定语义，编排层不直接触碰 Milvus。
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
class DocumentProcessor:
    """流水线编排：载入文档 → 解析 → 切分 → 向量化 → 入库，逐步推进 status，异常置 failed。

    通过依赖注入持有四阶段适配器；持有 AsyncSession 以按 document_id 定位文档、
    流转 status / error_message、回填 chunk_count 并落 kb_chunks。
    """

    def __init__(
        self,
        session: AsyncSession,
        *,
        parser: DocumentParser,
        splitter: TextSplitter,
        embedder: Embedder,
        indexer: VectorIndexer,
        chunk_size: int = 800,
        chunk_overlap: int = 100,
    ) -> None:
        raise NotImplementedError

    async def ingest_document(self, *, document_id: int) -> None:
        """端到端处理一篇已上传（status=pending）的文档。

        待实现的步骤骨架（每步前后驱动 status，见模块 docstring 的状态机）：
          1. 载入 KbDocument，校验存在与归属；非 pending/已 ready 的幂等处理策略在此定。
          2. parsing   ：storage.read_stream(file_path) 汇聚为 raw → parser.parse。
          3. chunking  ：splitter.split(parsed, chunk_size, chunk_overlap)。
          4. embedding ：embedder.embed([d.content for d in drafts])。
          5. index/ready：indexer.index(...) 落向量+切片 → 回填 chunk_count、status=ready。
        任一阶段异常：捕获 → 记录 error_message → status=failed；
        若已写入部分切片/向量，按 document_id 清理，保证不残留脏数据。
        """
        raise NotImplementedError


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
    raise NotImplementedError
