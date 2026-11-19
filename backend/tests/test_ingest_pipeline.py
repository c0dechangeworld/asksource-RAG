"""摄取流水线测试：编排状态机与检查点、Embedder、vector_store 原语、MilvusChunkIndexer。

覆盖点：
- DocumentProcessor：pending→parsing→chunking→embedding→ready 的逐步提交；
  两个检查点的落库顺序（② 行+指纹先提交，③ 每批向量回填后提交）；
  embedder=None（向量层未启用）跳过嵌入态；异常→failed+error_message；
  阶段异常把会话打断（pending-rollback）时也必须先回滚再把 failed 写下去；
  指纹一致 → 续跑只补未向量化行、不重解析切分；指纹过期 → 全量重建；
  靠后批次失败时之前批次的提交不回退；切片行的审计归属继承文档；
  在途/已删文档幂等跳过；空切片也走 persist_chunks 清旧。
- reset_interrupted_ingests：启动期把在途态打成 failed（不让 prepare_ingest 恒 409）。
- DashScopeEmbedder：分批、按 index 恢复顺序、条数/维度校验、HTTP 错误透出。
- get_embedder：模型注册表拦截 + 缺 DASHSCOPE_API_KEY 显式报错。
- vector_store.upsert_vectors/delete_by_doc：payload 形状、flush、过滤串、未启用 no-op。
- MilvusChunkIndexer：先清后写、vector_id 回填=chunk_id、upsert 失败不反向清整篇、降级只落行。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_ingest_pipeline.py -v
"""
from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy.exc import IntegrityError, PendingRollbackError

from app.core import vector_store
from app.core.embedding import DashScopeEmbedder, EmbeddingError, get_embedder
from app.core.config import settings
from app.core.vector_indexer import MilvusChunkIndexer
from app.models.kb_document import DocStatus, KbDocument
from app.repositories.kb_repo import KbChunkRepository
from app.services.document_processor import (
    INGEST_PIPELINE_VERSION,
    BlockKind,
    ChunkDraft,
    DocumentParser,
    DocumentProcessor,
    DocumentSource,
    Embedder,
    ParsedBlock,
    ParsedDocument,
    TextSplitter,
    VectorIndexer,
    _run_with_session,
    chunks_fingerprint,
    reset_interrupted_ingests,
)
from app.core.splitters import get_splitter


# ==================== 测试替身 ====================
class FakeParser(DocumentParser):
    def __init__(self, parsed: ParsedDocument | None = None, exc: Exception | None = None) -> None:
        self._parsed = parsed or ParsedDocument(blocks=[])
        self._exc = exc
        self.calls = 0
        self.sources: list[DocumentSource] = []

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        self.calls += 1
        self.sources.append(source)  # 供断言编排层递的是 key（文件在哪），不是整份字节
        if self._exc:
            raise self._exc
        return self._parsed


class FakeEmbedder(Embedder):
    """向量替身：batch_size=None 走基类默认（整篇一批），给定则真逐批产出，fail_at 控制在第几批炸。"""

    def __init__(
        self,
        dim: int = 4,
        exc: Exception | None = None,
        *,
        batch_size: int | None = None,
        fail_at: int = -1,
    ) -> None:
        self._dim = dim
        self._exc = exc
        self._batch_size = batch_size
        self._fail_at = fail_at
        self.texts: list[list[str]] = []

    @property
    def model(self) -> str:
        return "fake:model"

    @property
    def dim(self) -> int:
        return self._dim

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if self._exc:
            raise self._exc
        self.texts.append(list(texts))
        return [[0.1] * self._dim for _ in texts]

    async def embed_batches(self, texts: list[str]):
        if self._batch_size is None:  # 不覆盖：基类默认“整篇一批”也得能跑通
            yield await self.embed(texts)
            return
        for n, start in enumerate(range(0, len(texts), self._batch_size)):
            if n == self._fail_at:
                assert self._exc is not None
                raise self._exc
            batch = texts[start : start + self._batch_size]
            self.texts.append(batch)
            yield [[0.1] * self._dim for _ in batch]


class FakeSplitter(TextSplitter):
    """直接交出处方：需要精确控制切片条数/正文的用例不必去推真切分器的装箱行为。"""

    def __init__(self, drafts: list[ChunkDraft]) -> None:
        self._drafts = drafts
        self.calls = 0

    def split(self, doc: ParsedDocument, *, chunk_size: int, chunk_overlap: int) -> list[ChunkDraft]:
        self.calls += 1
        return self._drafts


class RecordingIndexer(VectorIndexer):
    """两段式入库替身：分别记录落行与逐批回填，并可在调用点把会话打断（模拟 flush 现场炸）。"""

    def __init__(
        self,
        exc: Exception | None = None,
        on_call: Callable[[], None] | None = None,
        *,
        attach_exc: Exception | None = None,
        start_id: int = 1,
        events: list[str] | None = None,
    ) -> None:
        self._exc = exc  # persist_chunks 抛：② 落行现场
        self._attach_exc = attach_exc  # attach_vectors 抛：③ 写向量现场
        self._on_call = on_call  # 报错前先改会话状态（模拟 flush 现场把会话打断）
        self._start_id = start_id
        self.events: list[str] = events if events is not None else []
        self.persist_calls: list[tuple] = []
        self.attach_calls: list[tuple] = []
        self.audits: list[tuple] = []

    async def persist_chunks(
        self, *, kb_id, document_id, drafts, create_user_id, create_by
    ) -> list[int]:
        self.persist_calls.append((kb_id, document_id, len(drafts)))
        self.audits.append((create_user_id, create_by))
        self.events.append("persist")
        if self._on_call:
            self._on_call()
        if self._exc:
            raise self._exc
        return [self._start_id + i for i in range(len(drafts))]

    async def attach_vectors(self, *, kb_id, document_id, chunk_ids, vectors) -> None:
        self.attach_calls.append((kb_id, document_id, list(chunk_ids), len(vectors)))
        self.events.append("attach")
        if self._attach_exc:
            raise self._attach_exc

    async def delete_document(self, *, kb_id, document_id) -> None:  # pragma: no cover - 未被编排直调
        pass


def make_doc(status: str = DocStatus.PENDING) -> KbDocument:
    return KbDocument(
        id=1, kb_id=9, name="a.txt", file_type="txt", file_path="kb/9/x/a.txt",
        file_hash="h", file_size=10, status=status, chunk_count=0,
        # 审计列非空且无默认：已提交的行必有值，替身也得带上（否则测不出切片继承归属）
        create_user_id=5, create_by="admin",
    )


def make_chunk_repo(*, count: int = 3, todo: list[tuple[int, str]] | None = None) -> SimpleNamespace:
    """续跑判定要读的两条仓储查询：行数统计 + 待向量化清单。"""
    return SimpleNamespace(
        count_by_document=AsyncMock(return_value=count),
        unvectorized=AsyncMock(return_value=todo if todo is not None else [(11, "a"), (13, "c")]),
    )


def make_storage(monkeypatch, raw: bytes) -> None:
    storage = SimpleNamespace(
        read_stream=lambda key, chunk_size=0: _one_shot(raw),
        # 假存储无本地形态（与远端后端同语义）：要字节只能走 read_stream
        local_path=lambda key: _no_local(),
    )
    monkeypatch.setattr("app.core.file_store.get_storage", lambda: storage)


async def _no_local():
    return None


async def _one_shot(raw: bytes):
    yield raw


def build_processor(
    doc, monkeypatch, *, raw=b"body", parser=None, splitter=None, embedder=None,
    indexer=None, chunks=None, events: list[str] | None = None,
):
    """编排测试的公共装配：真切分器 + 注入替身，记录每次 commit 时的 status。

    events 传入时同时记录 commit/persist/attach 的发生顺序（检查点顺序的唯一裁判）。
    """
    make_storage(monkeypatch, raw)
    session = AsyncMock()
    seen: list[str] = []

    def _on_commit() -> None:
        seen.append(doc.status)
        if events is not None:
            events.append(f"commit:{doc.status}")

    session.commit.side_effect = _on_commit
    if indexer is None:
        indexer = RecordingIndexer(events=events)
    p = DocumentProcessor(
        session,
        parser=parser or FakeParser(),
        splitter=splitter or get_splitter("heading_aware"),
        embedder=embedder,
        indexer=indexer,
    )
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
    if chunks is not None:
        p.chunks = chunks
    return p, seen


# ==================== 编排：状态机 ====================
def test_happy_path_status_sequence(monkeypatch):
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="hello world")]))
    emb = FakeEmbedder()
    idx = RecordingIndexer()
    p, seen = build_processor(doc, monkeypatch, parser=parser, embedder=emb, indexer=idx)

    asyncio.run(p.ingest_document(document_id=1))

    # 编排层递的是“文件在哪”（key）而不是整份字节：内存取法由解析器自己选
    assert parser.sources[0].key == doc.file_path
    assert parser.sources[0].raw is None
    assert parser.sources[0].file_type == doc.file_type

    assert seen == ["parsing", "chunking", "chunking", "embedding", "embedding", "ready"]
    assert doc.status == DocStatus.READY and doc.chunk_count == 1
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)  # 与行同批提交
    assert emb.texts == [["hello world"]]           # 嵌入收到的正是切片正文
    assert idx.persist_calls == [(9, 1, 1)]
    assert idx.attach_calls == [(9, 1, [1], 1)]     # 回填的 id 就是 persist_chunks 返回的那批


def test_checkpoints_order_rows_then_vectors(monkeypatch):
    """检查点的定义就是顺序：行+指纹先提交，向量每批回填后再提交，两者不能颠倒。"""
    doc = make_doc()
    events: list[str] = []
    idx = RecordingIndexer(start_id=100, events=events)
    p, _ = build_processor(
        doc, monkeypatch,
        parser=FakeParser(), embedder=FakeEmbedder(batch_size=1), indexer=idx, events=events,
        splitter=FakeSplitter(
            [ChunkDraft(chunk_index=0, content="a"), ChunkDraft(chunk_index=1, content="b")]
        ),
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert events == [
        "commit:parsing", "commit:chunking",           # 状态先行：崩溃现场看得到跑到哪
        "persist", "commit:chunking",                    # 检查点一：行与指纹一起落库
        "commit:embedding", "attach", "commit:embedding",  # 检查点二逐批
        "attach", "commit:embedding", "commit:ready",
    ]
    assert idx.attach_calls == [(9, 1, [100], 1), (9, 1, [101], 1)]


def test_no_embedder_skips_embedding_stage(monkeypatch):
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    idx = RecordingIndexer()
    p, seen = build_processor(doc, monkeypatch, parser=parser, embedder=None, indexer=idx)

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "chunking", "ready"]  # 向量层未启用：不进 embedding 态
    assert idx.persist_calls == [(9, 1, 1)]                        # ② 照常落行
    assert idx.attach_calls == []                                   # 没向量可回填，vector_id 留 NULL


def test_parser_error_marks_failed(monkeypatch):
    doc = make_doc()
    idx = RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, parser=FakeParser(exc=ValueError("PDF 已加密（需要密码），暂不支持解析")),
        embedder=FakeEmbedder(), indexer=idx,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "failed"]
    assert doc.status == DocStatus.FAILED
    assert "加密" in (doc.error_message or "")
    assert idx.persist_calls == []


def test_embedder_error_marks_failed(monkeypatch):
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    idx = RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, parser=parser,
        embedder=FakeEmbedder(exc=EmbeddingError("嵌入调用失败: 429")), indexer=idx,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "chunking", "embedding", "failed"]
    assert doc.status == DocStatus.FAILED
    # ② 的成果不随 ③ 失败而作废：行与指纹已提交，下轮只重嵌
    assert idx.persist_calls == [(9, 1, 1)]
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)


def test_in_flight_doc_skipped(monkeypatch):
    doc = make_doc(status=DocStatus.PARSING)
    parser = FakeParser()
    p, seen = build_processor(doc, monkeypatch, parser=parser)

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == [] and parser.calls == 0
    assert doc.status == DocStatus.PARSING  # 原样不动，另一作业在跑


def test_missing_doc_noop(monkeypatch):
    p, seen = build_processor(make_doc(), monkeypatch)
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=None))

    asyncio.run(p.ingest_document(document_id=404))

    assert seen == []


def test_empty_document_still_clears_old_chunks(monkeypatch):
    doc = make_doc(status=DocStatus.READY)  # 重做场景：上次遗留的行要被 persist_chunks 先清后写兜住
    idx = RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, parser=FakeParser(ParsedDocument(blocks=[])),
        embedder=FakeEmbedder(), indexer=idx,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "chunking", "ready"]
    assert doc.chunk_count == 0
    assert idx.persist_calls == [(9, 1, 0)]  # 空切片也要走：清旧就在它里面


def test_chunk_audit_inherited_from_document(monkeypatch):
    """切片的创建人继承文档上传者，不另起上下文（编排层手上有 doc，不必去猜“当前用户”）。"""
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    idx = RecordingIndexer()
    p, _ = build_processor(doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx)

    asyncio.run(p.ingest_document(document_id=1))

    assert idx.audits == [(doc.create_user_id, doc.create_by)]


class PoisonedSession:
    """按 SQLAlchemy 契约建模“会话已坏”：未回滚前 commit 必抛 PendingRollbackError。

    替身必须同时复刻两点，否则测不出真约束：
    1. poisoned 期间 commit 直接报错（一次都不会成功）；
    2. rollback 丢弃未提交的赋值（真 ORM 把对象整体过期）——这条正是
       “failed 状态必须在回滚之后重新赋一次”的依据。
    """

    def __init__(self, doc: KbDocument) -> None:
        self.doc = doc
        self.poisoned = False
        self.ops: list[str] = []
        self._status = doc.status
        self._error = doc.error_message

    async def rollback(self) -> None:
        self.ops.append("rollback")
        self.poisoned = False
        self.doc.status, self.doc.error_message = self._status, self._error  # 丢弃在途改动

    async def commit(self) -> None:
        if self.poisoned:
            self.ops.append("commit-raise")
            raise PendingRollbackError("This Session's transaction has been rolled back")
        self.ops.append("commit")
        self._status, self._error = self.doc.status, self.doc.error_message


def test_ingest_db_failure_still_lands_failed(monkeypatch):
    """线上事故复现：② 落行撞 1048 打断会话后，failed 与原因仍要写下去。

    旧写法（先 commit 失败再 rollback）在此处会双双丢失：文档停在在途态，
    而 prepare_ingest 拒绝在途文档（恒 409），等于这篇再也不能重摄。
    真正锁住的是顺序：回滚会丢弃未提交的赋值，所以 status 必须在 rollback **之后**重新赋一次。
    """
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    session = PoisonedSession(doc)
    idx = RecordingIndexer(
        exc=IntegrityError(
            "INSERT INTO kb_chunks ...", None,
            Exception("(1048, \"Column 'create_user_id' cannot be null\")"),
        ),
        on_call=lambda: setattr(session, "poisoned", True),
    )
    p, _ = build_processor(doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx)
    p._session = session

    asyncio.run(p.ingest_document(document_id=1))

    # parsing/chunking 两次已成失败 → ② 抛错时会话已坏 → 先回滚清坏态 → 再把 failed 提交成功
    assert session.ops == ["commit", "commit", "rollback", "commit"]
    assert doc.status == DocStatus.FAILED
    assert "1048" in (doc.error_message or "")


def test_checkpoint_commit_on_poisoned_session_still_lands_failed(monkeypatch):
    """检查点一自己撞上已坏会话（如连接中途断）：commit 必抛，同样得落在 failed 上。

    多一个带写库的 commit 就多一个报错口；这里验证它不会把异常漏到流水线外。
    """
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    session = PoisonedSession(doc)
    # 落行本身不抛，只把会话打成 pending-rollback（真 ORM 里 flush 后的 commit 正是这么炸）
    idx = RecordingIndexer(on_call=lambda: setattr(session, "poisoned", True))
    p, _ = build_processor(doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx)
    p._session = session

    asyncio.run(p.ingest_document(document_id=1))

    assert session.ops == ["commit", "commit", "commit-raise", "rollback", "commit"]
    assert doc.status == DocStatus.FAILED
    assert "rolled back" in (doc.error_message or "")  # 原因透出的是真正报错，不是默默卡在 chunking


# ==================== 编排：断点续跑 ====================
def test_fingerprint_format():
    assert chunks_fingerprint("abc") == f"v{INGEST_PIPELINE_VERSION}:abc"


def test_resume_skips_parse_and_split(monkeypatch):
    """指纹一致 → 只补未向量化行：解析与切分的成果已经在库里。"""
    doc = make_doc(status=DocStatus.FAILED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser()
    emb = FakeEmbedder()
    idx = RecordingIndexer()
    chunks = make_chunk_repo(count=5, todo=[(11, "a"), (13, "c")])
    p, seen = build_processor(
        doc, monkeypatch, parser=parser, embedder=emb, indexer=idx, chunks=chunks,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert parser.calls == 0 and idx.persist_calls == []
    assert emb.texts == [["a", "c"]]                    # 只嵌缺向量的那两片
    assert idx.attach_calls == [(9, 1, [11, 13], 2)]
    assert seen == ["embedding", "embedding", "ready"]  # 没有 parsing/chunking：根本不跑
    assert doc.chunk_count == 5                          # 从现存行数取回（prepare_ingest 把它复位过）
    assert doc.status == DocStatus.READY


def test_resume_nothing_left_to_vectorize(monkeypatch):
    """全部行都已有 vector_id：不嵌不写直接 ready（白跑一次 embedding 计费是最大的浪费）。"""
    doc = make_doc(status=DocStatus.FAILED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    emb, idx = FakeEmbedder(), RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, embedder=emb, indexer=idx, chunks=make_chunk_repo(count=2, todo=[]),
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["ready"] and emb.texts == [] and idx.attach_calls == []
    assert doc.chunk_count == 2


def test_resume_abandoned_when_rows_vanished(monkeypatch):
    """僵尸指纹（行被外力清光而指纹还在）不得 ready 成 0 行：转全量重建。

    只拦得住"整批全无"，部分行被清仍需对账脚本——指纹不带行数是刻意取舍。
    """
    doc = make_doc(status=DocStatus.FAILED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = make_chunk_repo(count=0, todo=[])
    idx = RecordingIndexer()
    p, _ = build_processor(
        doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx, chunks=chunks,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert parser.calls == 1 and idx.persist_calls == [(9, 1, 1)]
    assert chunks.unvectorized.await_count == 0  # 既然不续跑，待补清单就不该去查


def test_resume_keeps_empty_document_as_is(monkeypatch):
    """空文件本来就该 0 行：不触发上面的护栏，否则每轮都要重解一遍空文件。"""
    doc = make_doc(status=DocStatus.FAILED)
    doc.file_size = 0
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser()
    idx = RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx,
        chunks=make_chunk_repo(count=0, todo=[]),
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert parser.calls == 0 and idx.persist_calls == [] and seen == ["ready"]


@pytest.mark.parametrize(
    "stale",
    [f"v{INGEST_PIPELINE_VERSION - 1}:h", f"v{INGEST_PIPELINE_VERSION}:other-hash"],
)
def test_stale_fingerprint_forces_full_rebuild(monkeypatch, stale):
    """版本 bump 或换了文件：旧行不可信，整篇重做（连待补清单都不必去查）。"""
    doc = make_doc()
    doc.chunks_fingerprint = stale
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = make_chunk_repo()
    idx = RecordingIndexer()
    p, _ = build_processor(
        doc, monkeypatch, parser=parser, embedder=FakeEmbedder(), indexer=idx, chunks=chunks,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert parser.calls == 1 and idx.persist_calls == [(9, 1, 1)]
    assert chunks.count_by_document.await_count == 0
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)  # 新指纹覆盖旧账


def test_later_batch_failure_keeps_earlier_checkpoint(monkeypatch):
    """第 2 批炸：第 1 批的向量与 vector_id 已经提交，不跟着陪葬（旧行为是整篇清掉）。"""
    doc = make_doc()
    idx = RecordingIndexer(start_id=100)
    p, seen = build_processor(
        doc, monkeypatch,
        embedder=FakeEmbedder(batch_size=1, exc=EmbeddingError("嵌入调用失败: 500"), fail_at=1),
        indexer=idx,
        splitter=FakeSplitter(
            [ChunkDraft(chunk_index=0, content="a"), ChunkDraft(chunk_index=1, content="b")]
        ),
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert idx.attach_calls == [(9, 1, [100], 1)]
    assert seen == ["parsing", "chunking", "chunking", "embedding", "embedding", "failed"]
    assert doc.status == DocStatus.FAILED


# ==================== 启动期复位 ====================
def test_startup_reset_marks_in_flight_failed():
    from app.services.document_processor import IN_FLIGHT_STATUSES

    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=2)

    out = asyncio.run(reset_interrupted_ingests(session))

    assert out == 2
    stmt = session.execute.await_args.args[0]
    params = stmt.compile().params
    assert "UPDATE kb_documents" in str(stmt) and "del_flag" in str(stmt)
    assert params["status"] == DocStatus.FAILED
    assert set(params["status_1"]) == set(IN_FLIGHT_STATUSES)
    session.commit.assert_awaited()  # 复位得真落库，否则下个进程看到的还是同一堆僵尸


def test_startup_reset_tolerates_missing_rowcount():
    """驱动不给 rowcount（None）也不能在启动路径上抛 TypeError。"""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=None)
    assert asyncio.run(reset_interrupted_ingests(session)) == 0


# ==================== 续跑查询的语句形状 ====================
def test_unvectorized_query_only_missing_vectors():
    """待补清单的三条硬条件：本篇、没删、没向量；按 chunk_index 升序保证与旧批次同序。"""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(all=lambda: [(11, "a")])

    out = asyncio.run(KbChunkRepository(session).unvectorized(5))

    sql = str(session.execute.await_args.args[0])
    assert "kb_chunks.id, kb_chunks.content" in sql  # 只取两列，不载整行 ORM
    assert "vector_id IS NULL" in sql and "del_flag" in sql
    assert "ORDER BY kb_chunks.chunk_index" in sql
    assert out == [(11, "a")]


def test_count_by_document_excludes_deleted():
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(one=lambda: (3,))

    assert asyncio.run(KbChunkRepository(session).count_by_document(5)) == 3
    sql = str(session.execute.await_args.args[0])
    assert "count" in sql.lower() and "del_flag" in sql


# ==================== 装配入口：_run_with_session ====================
def _patch_repos(monkeypatch, doc, kb):
    docs = AsyncMock()
    docs.get_by_id = AsyncMock(return_value=doc)
    kbs = AsyncMock()
    kbs.get_by_id = AsyncMock(return_value=kb)
    import app.repositories.kb_repo as kb_repo

    monkeypatch.setattr(kb_repo, "KbDocumentRepository", Mock(return_value=docs))
    monkeypatch.setattr(kb_repo, "KnowledgeBaseRepository", Mock(return_value=kbs))
    return docs, kbs


def test_assembly_failure_lands_on_doc(monkeypatch):
    """旧格式（.ppt）在装配期就被挡下：不跑流水线，直接 failed + 转换指引透出。"""
    doc = make_doc()
    doc.file_type = "ppt"
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=4))

    asyncio.run(_run_with_session(session, 1))

    assert doc.status == DocStatus.FAILED
    assert "另存为 .pptx" in (doc.error_message or "")
    session.commit.assert_awaited()


def test_missing_doc_skipped(monkeypatch):
    session = AsyncMock()
    _patch_repos(monkeypatch, None, None)
    asyncio.run(_run_with_session(session, 404))
    session.commit.assert_not_awaited()


# ==================== Embedder ====================
def _embed_response(items: list[tuple[int, list[float]]]) -> httpx.Response:
    return httpx.Response(
        200,
        request=httpx.Request("POST", "https://x/embeddings"),
        json={"data": [{"index": i, "embedding": v} for i, v in items]},
    )


def _make_embedder(**kw) -> DashScopeEmbedder:
    return DashScopeEmbedder(
        model="text-embedding-v3", dim=2, api_key="sk-test",
        base_url="https://x/v1", batch_size=kw.pop("batch_size", 10), **kw,
    )


def _capture_sleeps(monkeypatch) -> list[float]:
    """拿住 asyncio.sleep 的等待时长且不真等；同时把 full jitter 钉到上限，使断言确定。"""
    import random as _random

    delays: list[float] = []

    async def _sleep(d):
        delays.append(d)

    monkeypatch.setattr(asyncio, "sleep", _sleep)  # monkeypatch 会恢复，不污染其他用例
    monkeypatch.setattr(_random, "uniform", lambda a, b: b)
    return delays


def test_embed_batches_and_restores_order(monkeypatch):
    emb = _make_embedder(batch_size=2)
    posts: list[list[str]] = []

    async def fake_post(url, headers=None, json=None, **_):
        posts.append(list(json["input"]))
        # 故意乱序返回，验证按 index 复原
        return _embed_response([(i, [0.5, 0.5]) for i in reversed(range(len(json["input"])))])

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=fake_post))
    out = asyncio.run(emb.embed(["a", "b", "c"]))

    assert posts == [["a", "b"], ["c"]]
    assert len(out) == 3 and all(len(v) == 2 for v in out)


def test_embed_dim_mismatch_raises(monkeypatch):
    emb = _make_embedder()
    post = AsyncMock(side_effect=lambda *a, **k: _embed_response([(0, [1.0])]))  # 期望 2 维
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(EmbeddingError, match="维度不符"):
        asyncio.run(emb.embed(["a"]))
    # 结构性错误（响应能解析但内容不对）不重试：确定性故障再发 N 次也是同样结果
    assert post.await_count == 1


def test_embed_http_error_raises(monkeypatch):
    """5xx 属瞬时错误：退避重试耗尽后才抛，且能拿到响应体片段。"""
    emb = _make_embedder(retry_max_attempts=3, retry_base_delay=0.5, retry_max_delay=8.0)
    bad = httpx.Response(500, request=httpx.Request("POST", "https://x/embeddings"), text="oops")
    post = AsyncMock(side_effect=lambda *a, **k: bad)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    sleeps = _capture_sleeps(monkeypatch)
    with pytest.raises(EmbeddingError, match="嵌入调用失败（重试 3 次后.*HTTP 500"):
        asyncio.run(emb.embed(["a"]))
    assert post.await_count == 3      # 含首次，共 3 次尝试
    assert len(sleeps) == 2           # 尝试之间退避 2 次


def test_embed_retry_succeeds_after_transient_500(monkeypatch):
    """首次 500、重试 200：作业应自愈，不留痕。"""
    emb = _make_embedder()
    bad = httpx.Response(503, request=httpx.Request("POST", "https://x/embeddings"), text="busy")
    seq = [bad, _embed_response([(0, [0.1, 0.2])])]
    post = AsyncMock(side_effect=lambda *a, **k: seq.pop(0))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    _capture_sleeps(monkeypatch)
    out = asyncio.run(emb.embed(["a"]))
    assert out == [[0.1, 0.2]] and post.await_count == 2


def test_embed_429_honors_retry_after(monkeypatch):
    """429 带数值形 Retry-After：等待时长听服务器的，不用自算指数值。"""
    emb = _make_embedder(retry_max_attempts=2, retry_base_delay=0.5)
    limited = httpx.Response(
        429, request=httpx.Request("POST", "https://x/embeddings"),
        headers={"Retry-After": "2.5"}, text="throttled",
    )
    seq = [limited, _embed_response([(0, [0.1, 0.2])])]
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=lambda *a, **k: seq.pop(0)))
    sleeps = _capture_sleeps(monkeypatch)
    out = asyncio.run(emb.embed(["a"]))
    assert out == [[0.1, 0.2]]
    assert sleeps == [2.5]


def test_embed_400_fails_fast_no_retry(monkeypatch):
    """400（参数/输入超限）是确定性错误：不进重试，快败反馈。"""
    emb = _make_embedder()
    bad = httpx.Response(400, request=httpx.Request("POST", "https://x/embeddings"), text="too long")
    post = AsyncMock(side_effect=lambda *a, **k: bad)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(EmbeddingError, match="嵌入调用失败"):
        asyncio.run(emb.embed(["a"]))
    assert post.await_count == 1


def test_embed_network_error_retries_then_succeeds(monkeypatch):
    """连接错误属可恢复范畴：首次抛 TransportError，重试拿到响应即成功。"""
    emb = _make_embedder()
    seq: list = [httpx.ConnectError("boom")]

    async def _side_effect(url, headers=None, json=None, **_):
        if seq:
            raise seq.pop(0)
        return _embed_response([(0, [0.3, 0.4])])

    # 必须包 AsyncMock：裸 async 函数 patch 上类属性会被绑定传入 self
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=_side_effect))
    _capture_sleeps(monkeypatch)
    out = asyncio.run(emb.embed(["a"]))
    assert out == [[0.3, 0.4]]


def test_backoff_exponential_and_capped(monkeypatch):
    """退避序列 0.5,1,2,4…按 base*2^n 增长并被 max_delay 封顶（jitter 已钉到上限）。"""
    emb = _make_embedder(retry_max_attempts=6, retry_base_delay=0.5, retry_max_delay=4.0)
    bad = httpx.Response(500, request=httpx.Request("POST", "https://x/embeddings"), text="e")
    post = AsyncMock(side_effect=lambda *a, **k: bad)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    sleeps = _capture_sleeps(monkeypatch)
    with pytest.raises(EmbeddingError):
        asyncio.run(emb.embed(["a"]))
    assert sleeps == [0.5, 1.0, 2.0, 4.0, 4.0]  # 6 次尝试、5 段等待；第 4 段起被封顶


def test_retry_disabled_single_attempt(monkeypatch):
    """max_attempts=1（含非法 0 收敛）：行为退回旧版“失败即抛”，不退避不重复请求。"""
    emb = _make_embedder(retry_max_attempts=0)
    bad = httpx.Response(500, request=httpx.Request("POST", "https://x/embeddings"), text="e")
    post = AsyncMock(side_effect=lambda *a, **k: bad)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with pytest.raises(EmbeddingError):
        asyncio.run(emb.embed(["a"]))
    assert post.await_count == 1


def test_get_embedder_registry_and_key_gate(monkeypatch):
    with pytest.raises(ValueError, match="不支持的 embedding 模型"):
        get_embedder("openai:text-embedding-3-small")
    monkeypatch.setattr(settings, "dashscope_api_key", "")
    with pytest.raises(ValueError, match="DASHSCOPE_API_KEY 未配置"):
        get_embedder("dashscope:text-embedding-v3")
    monkeypatch.setattr(settings, "dashscope_api_key", "sk-test")
    emb = get_embedder("dashscope:text-embedding-v3")
    assert emb.model == "text-embedding-v3" and emb.dim == 1024


# ==================== vector_store 原语 ====================
class FakeMilvusClient:
    def __init__(self, has: bool = True) -> None:
        self.upserted: list[tuple[str, list[dict]]] = []
        self.flushed: list[str] = []
        self.deleted: list[tuple[str, str]] = []
        self.has = has

    def has_collection(self, name): return self.has
    def upsert(self, name, rows): self.upserted.append((name, rows))
    def flush(self, name): self.flushed.append(name)
    def delete(self, name, filter=None): self.deleted.append((name, filter))


@pytest.fixture()
def milvus_env(monkeypatch):
    client = FakeMilvusClient()
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)
    monkeypatch.setattr(vector_store, "_client", client)
    # collection 前缀写断言依赖默认值，钉住免受宿主 .env 覆盖
    monkeypatch.setattr(vector_store.settings, "milvus_collection_prefix", "kb_")
    return client


def test_upsert_vectors_payload_and_flush(milvus_env):
    rows = [{"chunk_id": 1, "doc_id": 2, "vector": [0.1, 0.2]}]
    vector_store.upsert_vectors(9, rows)
    assert milvus_env.upserted == [("kb_9", rows)]
    assert milvus_env.flushed == ["kb_9"]  # 写后显式 flush，新向量立刻可检


def test_upsert_vectors_empty_and_disabled_noop(monkeypatch, milvus_env):
    vector_store.upsert_vectors(9, [])
    assert milvus_env.upserted == []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)
    monkeypatch.setattr(vector_store, "_client", None)
    vector_store.upsert_vectors(9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1]}])  # 不抛即通过


def test_delete_by_doc_filter_and_missing_collection(milvus_env):
    vector_store.delete_by_doc(9, 7)
    assert milvus_env.deleted == [("kb_9", "doc_id == 7")]
    milvus_env.has = False
    vector_store.delete_by_doc(9, 8)
    assert len(milvus_env.deleted) == 1  # collection 不存在 → 静默


def test_upsert_vectors_replay_hits_same_primary_key(milvus_env):
    """续跑幂等的根：同 chunk_id 重放上走的是 upsert 语义（一次 RPC，不产生重复实体）。"""
    rows = [{"chunk_id": 1, "doc_id": 2, "vector": [0.1, 0.2]}]
    vector_store.upsert_vectors(9, rows)
    vector_store.upsert_vectors(9, rows)
    assert milvus_env.upserted == [("kb_9", rows), ("kb_9", rows)]  # 交给 server 按主键覆盖


def test_upsert_vectors_wraps_error(milvus_env):
    def boom(name, rows): raise RuntimeError("segfault")
    milvus_env.upsert = boom
    with pytest.raises(vector_store.VectorStoreError):
        vector_store.upsert_vectors(9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1]}])


# ==================== MilvusChunkIndexer（两段式）====================
def _indexer_env(monkeypatch, *, enabled=True, upsert_exc=None):
    """替身环境：calls 记向量层调用，executed 记 SQL 语句（按形状断言，不模拟行数据）。"""
    calls: list[str] = []
    upserted: list[list[dict]] = []
    executed: list = []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: enabled)
    monkeypatch.setattr(vector_store, "ensure_collection", lambda kb, dim: calls.append(f"ensure:{kb}:{dim}"))

    def _upsert(kb, rows):
        calls.append(f"upsert:{kb}")
        upserted.append(rows)
        if upsert_exc:
            raise upsert_exc
    monkeypatch.setattr(vector_store, "upsert_vectors", _upsert)
    monkeypatch.setattr(vector_store, "delete_by_doc", lambda kb, doc: calls.append(f"delvec:{kb}:{doc}"))

    session = AsyncMock()
    rows_added: list = []
    # add_all 被同步调用：用普通 Mock，避免 AsyncMock 产生未 await 的冷回调
    session.add_all = Mock(side_effect=lambda rows: rows_added.extend(rows))
    ids = itertools.count(100)

    async def _flush():
        for r in rows_added:
            if getattr(r, "id", None) is None:
                r.id = next(ids)
    session.flush.side_effect = _flush

    async def _execute(stmt):
        executed.append(stmt)
        return SimpleNamespace(rowcount=0)
    session.execute.side_effect = _execute

    indexer = MilvusChunkIndexer(session, dim=2)
    return indexer, rows_added, calls, executed, upserted


def _drafts(*contents: str) -> list[ChunkDraft]:
    return [ChunkDraft(chunk_index=i, content=c) for i, c in enumerate(contents)]


def test_persist_chunks_clears_old_and_returns_ids(monkeypatch):
    indexer, rows_added, calls, executed, _ = _indexer_env(monkeypatch)
    out = asyncio.run(indexer.persist_chunks(
        kb_id=9, document_id=5, drafts=_drafts("a", "b"), create_user_id=5, create_by="admin",
    ))
    assert calls == ["delvec:9:5"]                     # 旧向量先清
    assert "DELETE FROM kb_chunks" in str(executed[0])  # 旧行硬删：唯一约束不容占位
    assert out == [100, 101]                           # 顺序即 drafts 顺序，编排层据此配向量
    assert [r.vector_id for r in rows_added] == [None, None]  # ② 只落行，向量下一段
    indexer._session.commit.assert_not_awaited()        # 提交权在编排层（行要等指纹同批）


def test_persist_chunks_empty_still_clears(monkeypatch):
    """空产物也走一遇：重做场景的旧行/旧向量就靠这一次调用清掉。"""
    indexer, rows_added, calls, _, _ = _indexer_env(monkeypatch)
    out = asyncio.run(indexer.persist_chunks(
        kb_id=9, document_id=5, drafts=[], create_user_id=5, create_by="admin",
    ))
    assert out == [] and rows_added == [] and calls == ["delvec:9:5"]


def test_persist_chunks_fills_not_null_audit_columns(monkeypatch):
    """kb_chunks.create_user_id/create_by 非空且无默认：不填就是整批 INSERT 撞 1048。

    这条不是为“审计好看”：失败发生在 flush，会话随之被打断，连文档的 failed 状态都会连带丢。
    """
    indexer, rows_added, *_ = _indexer_env(monkeypatch)
    asyncio.run(indexer.persist_chunks(
        kb_id=9, document_id=5, drafts=_drafts("a", "b"), create_user_id=5, create_by="admin",
    ))
    assert [(r.create_user_id, r.create_by) for r in rows_added] == [(5, "admin"), (5, "admin")]


def test_persist_chunks_disabled_vector_layer_rows_only(monkeypatch):
    """向量层未启用：不碰 Milvus，但 MySQL 侧清理与落行照跑（降级只降级向量）。"""
    indexer, rows_added, calls, executed, _ = _indexer_env(monkeypatch, enabled=False)
    out = asyncio.run(indexer.persist_chunks(
        kb_id=9, document_id=5, drafts=_drafts("a"), create_user_id=5, create_by="admin",
    ))
    assert calls == [] and out == [100]
    assert rows_added[0].vector_id is None
    assert "DELETE FROM kb_chunks" in str(executed[0])


def test_attach_vectors_upserts_and_backfills(monkeypatch):
    indexer, _, calls, executed, upserted = _indexer_env(monkeypatch)
    asyncio.run(indexer.attach_vectors(
        kb_id=9, document_id=5, chunk_ids=[100, 101], vectors=[[0.1, 0.2], [0.3, 0.4]],
    ))
    assert calls == ["ensure:9:2", "upsert:9"]
    assert upserted == [[
        {"chunk_id": 100, "doc_id": 5, "vector": [0.1, 0.2]},
        {"chunk_id": 101, "doc_id": 5, "vector": [0.3, 0.4]},
    ]]
    # 主键复用契约（vector_id == chunk_id）：回填退化成一条 SET，不必逐行 CASE
    assert "UPDATE kb_chunks SET vector_id=kb_chunks.id" in str(executed[-1])


def test_attach_vectors_ensures_collection_once(monkeypatch):
    """逐批写向量不该每批多一次 has_collection 往返。"""
    indexer, _, calls, _, _ = _indexer_env(monkeypatch)
    for chunk_ids, vecs in (([100], [[0.1, 0.2]]), ([101], [[0.3, 0.4]])):
        asyncio.run(indexer.attach_vectors(kb_id=9, document_id=5, chunk_ids=chunk_ids, vectors=vecs))
    assert calls.count("ensure:9:2") == 1 and calls.count("upsert:9") == 2


def test_attach_vectors_failure_does_not_wipe_document(monkeypatch):
    """单批失败就地向上抛：不清整篇——别的批次是已经付过账的检查点，重放靠 upsert 幂等抹平。"""
    indexer, _, calls, _, _ = _indexer_env(
        monkeypatch, upsert_exc=vector_store.VectorStoreError("boom")
    )
    with pytest.raises(vector_store.VectorStoreError):
        asyncio.run(indexer.attach_vectors(kb_id=9, document_id=5, chunk_ids=[100], vectors=[[0.1, 0.2]]))
    assert calls == ["ensure:9:2", "upsert:9"]  # 没有第二次 delvec：不反向清整篇


def test_attach_vectors_length_mismatch_raises(monkeypatch):
    indexer, _, calls, _, _ = _indexer_env(monkeypatch)
    with pytest.raises(ValueError, match="不符"):
        asyncio.run(indexer.attach_vectors(
            kb_id=9, document_id=5, chunk_ids=[100], vectors=[[0.1, 0.2], [0.3, 0.4]],
        ))
    assert calls == []


def test_attach_vectors_empty_batch_is_noop(monkeypatch):
    indexer, _, calls, executed, _ = _indexer_env(monkeypatch)
    asyncio.run(indexer.attach_vectors(kb_id=9, document_id=5, chunk_ids=[], vectors=[]))
    assert calls == [] and executed == []
