"""摄取链路测试：两个服务各自的编排状态机与检查点、Embedder、vector_store 原语、向量索引器。

覆盖点：
- ChunkProcessor（chunk 服务）：parsing→chunking→chunked 的逐步提交；检查点一的落库顺序
  （行+行数+指纹+停点同一事务）后才触发对端；触发时的 purge 语义（重切=True、复用=False）；
  没配下游时就地 ready；触发失败 → failed 但 ② 的成果不回收；在途/已删幂等跳过；审计继承。
- VectorProcessor（vector 服务）：逐批 attach→commit 的检查点二；purge_vectors 先清孤儿向量；
  指纹不符 → 报错不白嵌；embedder=None 与待嵌为空都不进 embedding 态；EMBEDDING 在途跳过；
  开嵌前先探一次向量层（连不上就停在付钱之前，且不重复花 RPC）。
- 两者的共同铁律：阶段异常把会话打断（pending-rollback）时也必须先回滚再把 failed 写下去；
  靠后批次失败时之前批次的提交不回退。
- reset_interrupted_ingests：启动期只复位**本服务自己那段**的在途态（不让 prepare_ingest 恒 409）。
- 作业入口装配：两个服务各自装配自己那一半，装配失败也得落在文档上让用户看见；
  chunk 侧的切片预算（chunk_size/overlap）真值在 Settings，装配点递下去、splitter 实际收到才算生效。
- DashScopeEmbedder：分批、按 index 恢复顺序、条数/维度校验、HTTP 错误透出；
  并发窗口（默认串行=现行为；K>1 时并行发、按批次顺序交付）与进程级在飞闸门。
  （provider 注册表与 get_embedder 已退役：端点驱动的构造与装配测试见 test_system_settings）
- vector_store.upsert_vectors/delete_by_doc/hybrid_search：payload 形状与正文截断、flush、
  过滤串、未启用 no-op；collection schema（BM25 Function 绑定）与旧 schema 检出。
- MilvusVectorIndexer：vector_id 回填=chunk_id、upsert 失败不反向清整篇、只清向量不动行、
  每个库只 ensure 一次（探针问过之后 attach 直接复用）、正文与向量同批同序。

跨服务的触发与内部鉴权不在本文件：见 tests/test_ingest_services.py。
约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_ingest_pipeline.py -v
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy.exc import IntegrityError, PendingRollbackError

from vector_service import vector_store
from vector_service.embedding import DashScopeEmbedder, EmbeddingError
from vector_service.indexer import MilvusVectorIndexer
from common.models.kb_document import DocStatus, KbDocument
from common.repositories.kb_repo import KbChunkRepository
from chunk_service import processor as chunk_pipeline
from vector_service import processor as vector_pipeline
from common.core.ingest_contract import (
    BlockKind,
    CHUNK_INTERRUPTED_MSG,
    CHUNK_IN_FLIGHT,
    ChunkDraft,
    DocumentParser,
    DocumentSource,
    Embedder,
    INGEST_PIPELINE_VERSION,
    IN_FLIGHT_STATUSES,
    ParsedBlock,
    ParsedDocument,
    TextSplitter,
    VECTOR_INTERRUPTED_MSG,
    VECTOR_IN_FLIGHT,
    VectorIndexer,
    chunks_fingerprint,
    reset_interrupted_ingests,
)
from chunk_service.processor import ChunkProcessor, _run_chunk_with_session
from vector_service.processor import VectorProcessor, _run_vector_with_session
from chunk_service.splitters import get_splitter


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
    """直接交出处方：需要精确控制切片条数/正文的用例不必去推真切分器的装箱行为。

    budgets 记下编排层实际递进来的预算——Settings 驱动的粒度要端到端生效，断言得到这一层为止。
    """

    def __init__(self, drafts: list[ChunkDraft]) -> None:
        self._drafts = drafts
        self.calls = 0
        self.budgets: list[tuple[int, int]] = []

    def split(self, doc: ParsedDocument, *, chunk_size: int, chunk_overlap: int) -> list[ChunkDraft]:
        self.calls += 1
        self.budgets.append((chunk_size, chunk_overlap))
        return self._drafts


class RecordingIndexer(VectorIndexer):
    """向量层替身：只记逐批回填与 purge 清理（切片行的写入已归 chunk 服务的仓储）。"""

    def __init__(self, exc: Exception | None = None, *, events: list[str] | None = None) -> None:
        self._exc = exc  # attach_vectors 抛：③ 写向量现场
        self.events: list[str] = events if events is not None else []
        self.attach_calls: list[tuple] = []
        self.attach_contents: list[list[str]] = []
        self.delete_calls: list[tuple] = []

    async def attach_vectors(self, *, kb_id, document_id, chunk_ids, vectors, contents) -> None:
        self.attach_calls.append((kb_id, document_id, list(chunk_ids), len(vectors)))
        # 正文单独记一笔：attach_calls 的元组形状被一堆既有用例按字面比着，不为它改一遍
        self.attach_contents.append(list(contents))
        self.events.append("attach")
        if self._exc:
            raise self._exc

    async def delete_vectors(self, *, kb_id, document_id) -> None:
        # 契约：只有真的重切过的旧向量才该清，续跑绝不能清（那会销毁已付账批次）
        self.delete_calls.append((kb_id, document_id))
        self.events.append("delvec")


def make_doc(status: str = DocStatus.PENDING) -> KbDocument:
    return KbDocument(
        id=1, kb_id=9, name="a.txt", file_type="txt", file_path="kb/9/x/a.txt",
        file_hash="h", file_size=10, status=status, chunk_count=0,
        # 审计列非空且无默认：已提交的行必有值，替身也得带上（否则测不出切片继承归属）
        create_user_id=5, create_by="admin",
    )


class FakeChunkRepo:
    """kb_chunks 仓储替身：记 ② 落行的入参与审计归属，续跑判定读的两条查询用 AsyncMock 给返回值。

    chunk_id 由本替身按 start_id 递增给出：编排层拿它去配向量，断言 attach 的 id 序列就靠它。
    """

    def __init__(
        self,
        *,
        count: int = 0,
        todo: list[tuple[int, str]] | None = None,
        exc: Exception | None = None,
        on_call: Callable[[], None] | None = None,
        events: list[str] | None = None,
        start_id: int = 100,
    ) -> None:
        self._exc = exc  # 落行现场：模拟 1048 一类 SQL 异常
        self._on_call = on_call  # 报错前先改会话状态（模拟 flush 现场把会话打断）
        self._start_id = start_id
        self.events: list[str] = events if events is not None else []
        self.calls: list[tuple] = []
        self.audits: list[tuple] = []
        self.count_by_document = AsyncMock(return_value=count)
        self.unvectorized = AsyncMock(return_value=todo if todo is not None else [])

    async def replace_from_drafts(
        self, *, kb_id, document_id, drafts, create_user_id, create_by
    ) -> list[int]:
        self.calls.append((kb_id, document_id, len(drafts)))
        self.audits.append((create_user_id, create_by))
        self.events.append("rows")
        if self._on_call:
            self._on_call()
        if self._exc:
            raise self._exc
        return [self._start_id + i for i in range(len(drafts))]


class FakeHandoff:
    """ChunkProcessor 的下游触发替身：记 (document_id, purge_vectors)，可注入失败。"""

    def __init__(self, *, exc: Exception | None = None, events: list[str] | None = None) -> None:
        self._exc = exc
        self.events: list[str] = events if events is not None else []
        self.calls: list[tuple] = []

    async def __call__(self, document_id: int, purge_vectors: bool) -> None:
        self.calls.append((document_id, purge_vectors))
        self.events.append("handoff")
        if self._exc:
            raise self._exc


def _session_with_seen(doc, events: list[str] | None = None):
    """公共会话替身：记录每次 commit 当时的 status（检查点是否真落库的唯一裁判）。

    events 传入时同时记录 commit/rows/attach/delvec/handoff 的发生顺序：跨调用点的
    “谁先提交”光靠 seen 看不出，必须有一个共享的时间线。
    """
    session = AsyncMock()
    seen: list[str] = []

    def _on_commit() -> None:
        seen.append(doc.status)
        if events is not None:
            events.append(f"commit:{doc.status}")

    session.commit.side_effect = _on_commit
    return session, seen


def build_chunk_processor(doc, *, parser=None, splitter=None, chunks=None, handoff=None, events=None):
    """chunk 服务的编排装配：真切分器 + 注入替身。

    返回 (processor, seen, handoff)：handoff 是下游触发替身，它的 calls 就是“有没有唤醒 vector”。
    需要验证“没配下游”的降级用例把返回的 processor.on_chunks_ready 置 None 即可。
    """
    session, seen = _session_with_seen(doc, events)
    if handoff is None:
        handoff = FakeHandoff(events=events)
    p = ChunkProcessor(
        session,
        parser=parser or FakeParser(),
        splitter=splitter or get_splitter("heading_aware"),
        on_chunks_ready=handoff,
    )
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
    p.chunks = chunks if chunks is not None else FakeChunkRepo(events=events)
    return p, seen, handoff


def build_vector_processor(doc, *, embedder=None, indexer=None, chunks=None, events=None):
    """vector 服务的编排装配：不解析不切分，只给 embedder 与向量层替身。"""
    session, seen = _session_with_seen(doc, events)
    p = VectorProcessor(
        session, embedder=embedder, indexer=indexer or RecordingIndexer(events=events)
    )
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
    p.chunks = chunks if chunks is not None else FakeChunkRepo()
    return p, seen


# ==================== chunk 服务：状态机与交接 ====================
def test_happy_path_lands_chunked_and_triggers():
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="hello world")]))
    chunks = FakeChunkRepo()
    p, seen, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    # 编排层递的是“文件在哪”（key）而不是整份字节：内存取法由解析器自己选
    assert parser.sources[0].key == doc.file_path
    assert parser.sources[0].raw is None
    assert parser.sources[0].file_type == doc.file_type

    # 本子服务的职责止于 chunked：既不进 embedding 态，也不碰向量层
    assert seen == ["parsing", "chunking", "chunked"]
    assert doc.status == DocStatus.CHUNKED and doc.chunk_count == 1
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)  # 与行同批提交
    assert chunks.calls == [(9, 1, 1)]
    # 真的重切过 → 旧 chunk_id 的向量已成孤儿，必须告知对端 purge
    assert handoff.calls == [(1, True)]


def test_chunk_budget_reaches_splitter_from_settings(monkeypatch):
    """切片预算的真值在 Settings：不显式递时也必须取到 Settings 的值，而不是构造默认值。

    断言落在 splitter 实际收到的入参上而不是 ChunkProcessor 的 kwargs：“构造默认值盖住
    Settings”、“kwargs 收了但没往下递”这两类错只看 kwargs 都发现不了。
    """
    from common.core.config import settings

    doc = make_doc()
    splitter = FakeSplitter([ChunkDraft(chunk_index=0, content="a")])
    monkeypatch.setattr(settings, "chunk_size", 1234)
    monkeypatch.setattr(settings, "chunk_overlap", 300)
    p, _, _ = build_chunk_processor(doc, parser=FakeParser(), splitter=splitter)

    asyncio.run(p.run(document_id=1))

    assert splitter.budgets == [(1234, 300)]


def test_checkpoint_one_commits_rows_before_handoff():
    """检查点的定义就是顺序：行+行数+指纹+停点先提交，之后才唤醒对端。

    倒过来（先触发后落行）vector 服务读到的就是上一轮切片（甚至空集），白跑一轮。
    """
    doc = make_doc()
    events: list[str] = []
    chunks = FakeChunkRepo(events=events, start_id=100)
    handoff = FakeHandoff(events=events)
    p, _, _ = build_chunk_processor(
        doc,
        parser=FakeParser(),
        splitter=FakeSplitter(
            [ChunkDraft(chunk_index=0, content="a"), ChunkDraft(chunk_index=1, content="b")]
        ),
        chunks=chunks,
        handoff=handoff,
        events=events,
    )

    asyncio.run(p.run(document_id=1))

    assert events == [
        "commit:parsing", "commit:chunking",  # 状态先行：崩溃现场看得到跑到哪
        "rows",                                # ② 落行（只 flush，提交权在编排层）
        "commit:chunked",                      # 检查点一：四样同一事务
        "handoff",                             # 成果已落库，现在才允许对端动手
    ]


def test_no_downstream_finishes_ready_instead_of_stuck():
    """没配 vector 服务（单服务开发链路）：就地收尾，绝不能把文档留在 chunked 没人推。"""
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = FakeChunkRepo()
    p, seen, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)
    p.on_chunks_ready = None

    asyncio.run(p.run(document_id=1))

    assert seen == ["parsing", "chunking", "chunked", "ready"]  # 降级只降级向量，链路要能走完
    assert chunks.calls == [(9, 1, 1)]  # ② 照常落行（vector_id 留 NULL，日后重摄只补向量）
    assert handoff.calls == []


def test_parser_error_marks_failed():
    doc = make_doc()
    chunks = FakeChunkRepo()
    p, seen, handoff = build_chunk_processor(
        doc, parser=FakeParser(exc=ValueError("PDF 已加密（需要密码），暂不支持解析")), chunks=chunks,
    )

    asyncio.run(p.run(document_id=1))

    assert seen == ["parsing", "failed"]
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.PARSING.value  # 阶段从在途 status 推出，不给前端留猜的余地
    assert "加密" in (doc.error_message or "")
    assert chunks.calls == [] and handoff.calls == []  # 无成果可交接，也不去唤醒对端


def test_handoff_failure_marks_failed_without_losing_work():
    """切片已成、对端没醒：失败要给用户看得见的原因，但 ② 的成果不回收。

    这一跳是“至多重发、不保证送达”：留在 chunked 靠扫尾循环推需要队列/心跳，
    当前量级不值；停在 failed 让用户点一次重摄，指纹一致时只补向量。关关键：
    failed 必须是稳定态而不是在途态，否则 prepare_ingest 恒 409，重摄的路被焊死。
    """
    doc = make_doc()
    chunks = FakeChunkRepo()
    p, seen, _ = build_chunk_processor(
        doc,
        parser=FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")])),
        chunks=chunks,
        handoff=FakeHandoff(exc=RuntimeError("对端服务地址未配置")),
    )

    asyncio.run(p.run(document_id=1))

    assert seen == ["parsing", "chunking", "chunked", "failed"]
    assert doc.status == DocStatus.FAILED
    # 交接失败时 status 已停在 chunked，阶段只能靠调用点显式声明：不声明就退化成“阶段未知”
    assert doc.failed_step == DocStatus.EMBEDDING.value
    assert "向量化未能启动" in (doc.error_message or "")
    assert "只会补向量" in (doc.error_message or "")  # 得告诉用户重摄不会重付解析切分的钱
    assert chunks.calls == [(9, 1, 1)]
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)


def test_in_flight_doc_skipped():
    doc = make_doc(status=DocStatus.PARSING)
    parser = FakeParser()
    p, seen, handoff = build_chunk_processor(doc, parser=parser)

    asyncio.run(p.run(document_id=1))

    assert seen == [] and parser.calls == 0 and handoff.calls == []
    assert doc.status == DocStatus.PARSING  # 原样不动，另一作业在跑


def test_chunked_is_not_in_flight():
    """chunked 不在任一组在途集：它是跨服务交接的稳定停点。

    停在 chunked 而唤醒丢了（没写 failed）的文档，必须能走复用分支重摄；若把
    chunked 归到 CHUNK_IN_FLIGHT，上面的 skip 就会把用户重摄的路焊死（永返 409）。
    """
    assert DocStatus.CHUNKED not in IN_FLIGHT_STATUSES
    assert DocStatus.CHUNKED not in CHUNK_IN_FLIGHT

    doc = make_doc(status=DocStatus.CHUNKED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser()
    chunks = FakeChunkRepo(count=2)
    p, _, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert parser.calls == 0                       # 已切好的不重做
    assert handoff.calls == [(1, False)]           # 没重切 → 绝不能让对端清旧向量


def test_missing_doc_noop():
    p, seen, handoff = build_chunk_processor(make_doc())
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=None))

    asyncio.run(p.run(document_id=404))

    assert seen == [] and handoff.calls == []


def test_empty_document_still_clears_old_rows():
    doc = make_doc(status=DocStatus.READY)  # 重做场景：上次遗留的行要靠“先清后写”兜住
    chunks = FakeChunkRepo()
    p, seen, _ = build_chunk_processor(
        doc, parser=FakeParser(ParsedDocument(blocks=[])), chunks=chunks,
    )

    asyncio.run(p.run(document_id=1))

    assert seen == ["parsing", "chunking", "chunked"]
    assert doc.chunk_count == 0
    assert chunks.calls == [(9, 1, 0)]  # 空切片也要走：清旧就在它里面


def test_chunk_audit_inherited_from_document():
    """切片的创建人继承文档上传者，不另起上下文（编排层手上有 doc，不必去猜“当前用户”）。

    不只是“审计好看”：kb_chunks 这两列 NOT NULL 且无默认，漏传是整批 INSERT 撞 1048。
    """
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = FakeChunkRepo()
    p, _, _ = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert chunks.audits == [(doc.create_user_id, doc.create_by)]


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
        self._step = doc.failed_step

    async def rollback(self) -> None:
        self.ops.append("rollback")
        self.poisoned = False
        # 三个失败字段一起丢：真 ORM 过期的是整个对象，不会只清 status 不清 failed_step
        self.doc.status, self.doc.error_message = self._status, self._error
        self.doc.failed_step = self._step

    async def commit(self) -> None:
        if self.poisoned:
            self.ops.append("commit-raise")
            raise PendingRollbackError("This Session's transaction has been rolled back")
        self.ops.append("commit")
        self._status, self._error = self.doc.status, self.doc.error_message
        self._step = self.doc.failed_step


def test_ingest_db_failure_still_lands_failed():
    """线上事故复现：② 落行撞 1048 打断会话后，failed 与原因仍要写下去。

    旧写法（先 commit 失败再 rollback）在此处会双双丢失：文档停在在途态，
    而 prepare_ingest 拒绝在途文档（恒 409），等于这篇再也不能重摄。
    真正锁住的是顺序：回滚会丢弃未提交的赋值，所以 status 必须在 rollback **之后**重新赋一次。
    """
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    session = PoisonedSession(doc)
    chunks = FakeChunkRepo(
        exc=IntegrityError(
            "INSERT INTO kb_chunks ...", None,
            Exception("(1048, \"Column 'create_user_id' cannot be null\")"),
        ),
        on_call=lambda: setattr(session, "poisoned", True),
    )
    p, _, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)
    p._session = session

    asyncio.run(p.run(document_id=1))

    # parsing/chunking 两次已成 → ② 抛错时会话已坏 → 先回滚清坏态 → 再把 failed 提交成功
    assert session.ops == ["commit", "commit", "rollback", "commit"]
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.CHUNKING.value  # 阶段在 rollback 之前取，回滚丢不掉它
    assert "1048" in (doc.error_message or "")
    assert handoff.calls == []  # 行没落库就不许唤醒对端


def test_checkpoint_commit_on_poisoned_session_still_lands_failed():
    """检查点一自己撞上已坏会话（如连接中途断）：commit 必抛，同样得落在 failed 上。

    多一个带写库的 commit 就多一个报错口；这里验证它不会把异常漏到流水线外。
    """
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    session = PoisonedSession(doc)
    # 落行本身不抛，只把会话打成 pending-rollback（真 ORM 里 flush 后的 commit 正是这么炸）
    chunks = FakeChunkRepo(on_call=lambda: setattr(session, "poisoned", True))
    p, _, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)
    p._session = session

    asyncio.run(p.run(document_id=1))

    assert session.ops == ["commit", "commit", "commit-raise", "rollback", "commit"]
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.CHUNKING.value
    assert "rolled back" in (doc.error_message or "")  # 原因透出的是真正报错，不是默默卡在 chunking
    assert handoff.calls == []  # 指纹没落库就唤醒对端 = 让它去嵌上一轮的旧行


# ==================== chunk 服务：切片复用与指纹 ====================
def test_fingerprint_format():
    assert chunks_fingerprint("abc") == f"v{INGEST_PIPELINE_VERSION}:abc"


def test_reuse_skips_parse_and_split():
    """指纹一致 → 本轮不解析不切分，只把“补向量”的活交给对端（purge=False）。"""
    doc = make_doc(status=DocStatus.FAILED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser()
    chunks = FakeChunkRepo(count=5)
    p, seen, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert parser.calls == 0 and chunks.calls == []
    assert handoff.calls == [(1, False)]  # 没重切 → 旧向量仍有效，绝不能让对端清
    assert seen == []                      # 复用分支在本服务一次提交都不做
    assert doc.chunk_count == 5            # 从现存行数取回（prepare_ingest 把它复位过）
    assert doc.status == DocStatus.FAILED  # 推到 ready 是 vector 服务的事


def test_reuse_abandoned_when_rows_vanished():
    """僵尸指纹（行被外力清光而指纹还在）不得 ready 成 0 行：转全量重建。

    只拦得住"整批全无"，部分行被清仍需对账脚本——指纹不带行数是刻意取舍。
    """
    doc = make_doc(status=DocStatus.FAILED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = FakeChunkRepo(count=0)
    p, _, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert parser.calls == 1 and chunks.calls == [(9, 1, 1)]
    assert chunks.unvectorized.await_count == 0  # 待向量化清单归 vector 服务查，本服务不该碰
    assert handoff.calls == [(1, True)]          # 真的重切过


def test_reuse_keeps_empty_document_as_is():
    """空文件本来就该 0 行：不触发上面的护栏，否则每轮都要重解一遍空文件。"""
    doc = make_doc(status=DocStatus.FAILED)
    doc.file_size = 0
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    parser = FakeParser()
    chunks = FakeChunkRepo(count=0)
    p, seen, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert parser.calls == 0 and chunks.calls == [] and seen == []
    assert handoff.calls == [(1, False)]


@pytest.mark.parametrize(
    "stale",
    [f"v{INGEST_PIPELINE_VERSION - 1}:h", f"v{INGEST_PIPELINE_VERSION}:other-hash"],
)
def test_stale_fingerprint_forces_full_rebuild(stale):
    """版本 bump 或换了文件：旧行不可信，整篇重做（连现存行数都不必去查）。"""
    doc = make_doc()
    doc.chunks_fingerprint = stale
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    chunks = FakeChunkRepo(count=9)
    p, _, handoff = build_chunk_processor(doc, parser=parser, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert parser.calls == 1 and chunks.calls == [(9, 1, 1)]
    assert chunks.count_by_document.await_count == 0
    assert doc.chunks_fingerprint == chunks_fingerprint(doc.file_hash)  # 新指纹覆盖旧账
    assert handoff.calls == [(1, True)]  # 重切后 chunk_id 全变，旧向量成孤儿


# ==================== vector 服务：逐批嵌入与检查点 ====================
def _ready_doc(status: str = DocStatus.CHUNKED) -> KbDocument:
    """切片已就绪（指纹对得上）的文档：vector 侧用例的统一起点。"""
    doc = make_doc(status=status)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    doc.chunk_count = 2
    return doc


def test_vector_happy_path_only_missing_rows():
    doc = _ready_doc()
    emb = FakeEmbedder(batch_size=1)
    idx = RecordingIndexer()
    chunks = FakeChunkRepo(todo=[(11, "a"), (13, "c")])
    p, seen = build_vector_processor(doc, embedder=emb, indexer=idx, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert emb.texts == [["a"], ["c"]]                # 只嵌缺向量的那两片
    assert idx.attach_calls == [(9, 1, [11], 1), (9, 1, [13], 1)]
    assert idx.attach_contents == [["a"], ["c"]]      # 正文跟着自己那片走
    assert idx.delete_calls == []                     # 续跑绝不能清旧向量
    assert seen == ["embedding", "embedding", "embedding", "ready"]
    assert doc.status == DocStatus.READY
    # 行数不是本服务的判据（指纹才是），也不碰解析切分的任何适配器
    assert chunks.count_by_document.await_count == 0


def test_vector_checkpoints_commit_per_batch():
    """检查点二是批级的：每批 attach 之后立即提交，崩溃只丢在飞的那一批。"""
    doc = _ready_doc()
    events: list[str] = []
    idx = RecordingIndexer(events=events)
    p, _ = build_vector_processor(
        doc, embedder=FakeEmbedder(batch_size=1), indexer=idx,
        chunks=FakeChunkRepo(todo=[(11, "a"), (13, "c")]), events=events,
    )

    asyncio.run(p.run(document_id=1))

    assert events == [
        "commit:embedding",                          # 状态先行：崩溃现场看得到卡在嵌
        "attach", "commit:embedding",                # 第一批：向量与 vector_id 同时成立
        "attach", "commit:embedding",                # 第二批同样一个检查点
        "commit:ready",
    ]


def test_each_batch_ships_its_own_contents():
    """正文与向量同批同序：错位不报错，只会让 BM25 与向量答两个不同的问题。

    拿 batch_size=2 × 四片来钉：cursor 反推窗口时若只取 id 不取正文（或两者错位），
    单批用例看不出来；只有跨两批才能暴露“第二批拿了第一批的正文”这类 off-by-one。
    """
    doc = _ready_doc()
    idx = RecordingIndexer()
    p, _ = build_vector_processor(
        doc,
        embedder=FakeEmbedder(batch_size=2),
        indexer=idx,
        chunks=FakeChunkRepo(todo=[(11, "c0"), (12, "c1"), (13, "c2"), (14, "c3")]),
    )

    asyncio.run(p.run(document_id=1))

    assert idx.attach_calls == [(9, 1, [11, 12], 2), (9, 1, [13, 14], 2)]
    assert idx.attach_contents == [["c0", "c1"], ["c2", "c3"]]


def test_vector_purge_deletes_orphans_first():
    """上游真的重切过 → 先把旧 chunk_id 的孤儿向量清掉，再逐批嵌新的。"""
    doc = _ready_doc(status=DocStatus.FAILED)
    events: list[str] = []
    idx = RecordingIndexer(events=events)
    p, _ = build_vector_processor(
        doc, embedder=FakeEmbedder(), indexer=idx,
        chunks=FakeChunkRepo(todo=[(11, "a")]), events=events,
    )

    asyncio.run(p.run(document_id=1, purge_vectors=True))

    assert events[:2] == ["delvec", "commit:embedding"]
    assert idx.delete_calls == [(9, 1)]


def test_vector_refuses_when_chunks_not_ready():
    """指纹对不上就来嵌：切片根本不属于当前这版流水线，报错而不是白烧 embedding 配额。"""
    doc = make_doc()
    doc.chunks_fingerprint = f"v{INGEST_PIPELINE_VERSION - 1}:h"
    emb, idx = FakeEmbedder(), RecordingIndexer()
    p, seen = build_vector_processor(doc, embedder=emb, indexer=idx)

    asyncio.run(p.run(document_id=1))

    assert seen == ["failed"] and doc.status == DocStatus.FAILED
    # 指纹拦截发生在进 embedding 之前，阶段照旧报得出：向量服务只可能败在这一段
    assert doc.failed_step == DocStatus.EMBEDDING.value
    assert "没有可复用的切片" in (doc.error_message or "")
    assert emb.texts == [] and idx.attach_calls == [] and idx.delete_calls == []


def test_vector_in_flight_skipped():
    """跨服务没有锁，靠状态准入防双跑：已有作业在嵌就静默让路。"""
    doc = _ready_doc(status=DocStatus.EMBEDDING)
    emb = FakeEmbedder()
    chunks = FakeChunkRepo(todo=[(11, "a")])
    p, seen = build_vector_processor(doc, embedder=emb, chunks=chunks)

    asyncio.run(p.run(document_id=1))

    assert seen == [] and emb.texts == [] and chunks.unvectorized.await_count == 0
    assert doc.status == DocStatus.EMBEDDING  # 原样交给在跑的那个作业


def test_vector_no_embedder_finishes_ready():
    """向量层未启用（MILVUS_URI 空）：不嵌不写，直接收尾 ready，行留 vector_id NULL。"""
    doc = _ready_doc()
    idx = RecordingIndexer()
    p, seen = build_vector_processor(
        doc, embedder=None, indexer=idx, chunks=FakeChunkRepo(todo=[(11, "a")]),
    )

    asyncio.run(p.run(document_id=1))

    assert seen == ["ready"] and idx.attach_calls == []
    assert doc.status == DocStatus.READY  # 日后配上 Milvus 重摄，走复用分支只补向量


def test_vector_nothing_left_to_embed():
    """全部行都已有 vector_id：不嵌不写直接 ready（白跑一次 embedding 计费是最大的浪费）。"""
    doc = _ready_doc()
    emb, idx = FakeEmbedder(), RecordingIndexer()
    p, seen = build_vector_processor(
        doc, embedder=emb, indexer=idx, chunks=FakeChunkRepo(todo=[]),
    )

    asyncio.run(p.run(document_id=1))

    assert seen == ["ready"] and emb.texts == [] and idx.attach_calls == []


def test_later_batch_failure_keeps_earlier_checkpoint():
    """第 2 批炸：第 1 批的向量与 vector_id 已经提交，不跟着陪葬（旧行为是整篇清掉）。"""
    doc = _ready_doc()
    idx = RecordingIndexer()
    p, seen = build_vector_processor(
        doc,
        embedder=FakeEmbedder(batch_size=1, exc=EmbeddingError("嵌入调用失败: 500"), fail_at=1),
        indexer=idx,
        chunks=FakeChunkRepo(todo=[(11, "a"), (13, "c")]),
    )

    asyncio.run(p.run(document_id=1))

    assert idx.attach_calls == [(9, 1, [11], 1)]
    assert idx.delete_calls == []  # 失败不反向清整篇：那一批之外的是已付账的成果
    assert seen == ["embedding", "embedding", "failed"]
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.EMBEDDING.value


def test_vector_missing_doc_noop():
    p, seen = build_vector_processor(make_doc())
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=None))

    asyncio.run(p.run(document_id=404))

    assert seen == []


# ==================== 开嵌前的向量层探针 ====================
class ProbingIndexer(RecordingIndexer):
    """在 RecordingIndexer 上多记一笔探针：向量层是在花钱之前问的，问了几次要看得到。"""

    def __init__(self, *, exc: Exception | None = None, events: list[str] | None = None) -> None:
        super().__init__(events=events)
        self._ensure_exc = exc
        self.ensure_calls: list[int] = []

    async def ensure_ready(self, *, kb_id: int) -> None:
        self.ensure_calls.append(kb_id)
        self.events.append("ensure")
        if self._ensure_exc:
            raise self._ensure_exc


def test_probe_stops_before_paying_for_embeddings():
    """Milvus 整个连不上：开嵌前就停，一轮 embedding 都不该付。

    attach 排在 embed 之后，等它报错这一批的钱已经花掉了；而“向量层不可用”又是最常见的
    一种失败（挂了 / URI 配错 / 建库失败）。不探针的代价是每篇白嵌一批、用户每点一次重摄
    再白付一批，探一下就归零——所以“没付钱”本身就是本用例的主断言。
    """
    doc = _ready_doc()
    emb = FakeEmbedder(batch_size=1)
    idx = ProbingIndexer(exc=RuntimeError("connection refused"))
    p, seen = build_vector_processor(
        doc, embedder=emb, indexer=idx, chunks=FakeChunkRepo(todo=[(11, "a"), (13, "c")]),
    )

    asyncio.run(p.run(document_id=1))

    assert emb.texts == [] and idx.attach_calls == []  # 没付钱，也没写向量
    assert seen == ["failed"]                          # 连 embedding 态都没进
    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.EMBEDDING.value  # 探不出来也得报向量段：败的是向量层
    assert "向量层不可用" in (doc.error_message or "")
    assert "本轮未付任何 embedding" in (doc.error_message or "")
    assert "connection refused" in (doc.error_message or "")  # 原始原因不能被文案吃掉


def test_probe_runs_once_per_job_and_first_attach_reuses_it(monkeypatch):
    """探针只是把首批 attach 里那次确认提前，不是多加一次 RPC：2 批作业只 ensure 一次。"""
    doc = _ready_doc()
    calls: list[str] = []
    monkeypatch.setattr(
        vector_store, "ensure_collection", lambda kb, dim: calls.append(f"ensure:{kb}:{dim}")
    )
    monkeypatch.setattr(
        vector_store, "upsert_vectors", lambda kb, rows: calls.append(f"upsert:{kb}")
    )
    session = AsyncMock()
    p = VectorProcessor(
        session,
        embedder=FakeEmbedder(batch_size=1),
        indexer=MilvusVectorIndexer(session, dim=4),
    )
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
    p.chunks = FakeChunkRepo(todo=[(11, "a"), (13, "c")])

    asyncio.run(p.run(document_id=1))

    assert calls == ["ensure:9:4", "upsert:9", "upsert:9"]


def test_no_probe_when_nothing_left_to_embed():
    """没有欠账、也没要清孤儿就不该被向量层拦住：Milvus 挂着时“什么都不用做”的作业照样能收尾 ready。

    探针插在 `if not todo` 之后（而不是 try 开头）就是为了这条；换到前面去，纯续跑收尾
    也会被误杀成 failed。
    """
    doc = _ready_doc()
    idx = ProbingIndexer(exc=RuntimeError("connection refused"))
    p, seen = build_vector_processor(
        doc, embedder=FakeEmbedder(), indexer=idx, chunks=FakeChunkRepo(todo=[]),
    )

    asyncio.run(p.run(document_id=1))

    assert idx.ensure_calls == [] and seen == ["ready"]
    assert doc.status == DocStatus.READY


def test_no_probe_when_vector_layer_disabled():
    """embedder=None（MILVUS_URI 空）走降级分支，压根不碰向量层，探针也就该跟着跳过。"""
    doc = _ready_doc()
    idx = ProbingIndexer(exc=RuntimeError("connection refused"))
    p, seen = build_vector_processor(
        doc, embedder=None, indexer=idx, chunks=FakeChunkRepo(todo=[(11, "a")]),
    )

    asyncio.run(p.run(document_id=1))

    assert idx.ensure_calls == [] and idx.attach_calls == []
    assert seen == ["ready"] and doc.status == DocStatus.READY


def test_probe_also_guards_the_purge_delete():
    """重摄（purge）时探针也得挡在清孤儿之前：否则抛的是 delete_by_doc 里的原始 grpc 错。

    这条钉的是顺序而不是“有没有报错”：`delete_by_doc` 的 has_collection 也写在 try 外，
    Milvus 整个不可用时它同样炸得出来，只是落在 error_message 里是一串没有主语的技术噪声。
    """
    doc = _ready_doc(status=DocStatus.FAILED)
    events: list[str] = []
    idx = ProbingIndexer(exc=RuntimeError("connection refused"), events=events)
    p, seen = build_vector_processor(
        doc, embedder=FakeEmbedder(batch_size=1), indexer=idx,
        chunks=FakeChunkRepo(todo=[(11, "a")]), events=events,
    )

    asyncio.run(p.run(document_id=1, purge_vectors=True))

    assert events == ["ensure", "commit:failed"]  # 探一下就停：没删旧向量、没嵌、也没进 embedding 态
    assert idx.delete_calls == [] and idx.attach_calls == []
    assert seen == ["failed"]
    assert "向量层不可用" in (doc.error_message or "")


def test_probe_runs_for_purge_even_with_nothing_left_to_embed():
    """欠账为空但这一轮要清孤儿：照样碰了 Milvus，探针不能因为“不用嵌”就跳过。

    探针的触发条件是 `todo or purge_vectors`；收窄回只看 todo 就把这条路漏回去了。
    """
    doc = _ready_doc()
    events: list[str] = []
    idx = ProbingIndexer(events=events)
    p, seen = build_vector_processor(
        doc, embedder=FakeEmbedder(), indexer=idx,
        chunks=FakeChunkRepo(todo=[]), events=events,
    )

    asyncio.run(p.run(document_id=1, purge_vectors=True))

    assert idx.ensure_calls == [9] and idx.delete_calls == [(9, 1)]
    assert events == ["ensure", "delvec", "commit:ready"]  # 先探再删，最后收尾
    assert seen == ["ready"] and doc.status == DocStatus.READY


# ==================== 启动期复位：只扫自己那段的尸体 ====================
def test_startup_reset_chunk_group_only():
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=1)

    out = asyncio.run(
        reset_interrupted_ingests(session, CHUNK_IN_FLIGHT, reason=CHUNK_INTERRUPTED_MSG)
    )

    stmts = [c.args[0] for c in session.execute.await_args_list]
    params = [s.compile().params for s in stmts]
    # 逐状态各一条：断在解析和断在切分是两件事，合成一条 in_() 就把阶段抹平成了一个 NULL
    assert out == len(CHUNK_IN_FLIGHT) and len(stmts) == len(CHUNK_IN_FLIGHT)
    assert all("UPDATE kb_documents" in str(s) and "del_flag" in str(s) for s in stmts)
    assert all(p["status"] == DocStatus.FAILED for p in params)
    # 只含 parsing/chunking：拿全集去复位就是把 vector 服务正在嵌的文档打成 failed
    assert {p["status_1"] for p in params} == set(CHUNK_IN_FLIGHT)
    assert {p["failed_step"] for p in params} == {DocStatus.PARSING.value, DocStatus.CHUNKING.value}
    assert all(p["error_message"] == CHUNK_INTERRUPTED_MSG for p in params)
    session.commit.assert_awaited()  # 复位得真落库，否则下个进程看到的还是同一堆僵尸


def test_startup_reset_vector_group_only():
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=1)

    out = asyncio.run(
        reset_interrupted_ingests(session, VECTOR_IN_FLIGHT, reason=VECTOR_INTERRUPTED_MSG)
    )

    assert out == 1
    params = session.execute.await_args.args[0].compile().params
    # 只有一个状态，WHERE 退化成 = 而不是 in_()：绑参因此从列表变成标量，这里跟着收
    assert params["status_1"] == DocStatus.EMBEDDING
    assert params["failed_step"] == DocStatus.EMBEDDING.value
    # 原因按归属分开写：断在向量 = 切片已在库，重摄只补向量（不会重付解析切分）
    assert "只补向量" in params["error_message"]


def test_startup_reset_tolerates_missing_rowcount():
    """驱动不给 rowcount（None）也不能在启动路径上抛 TypeError。"""
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(rowcount=None)
    out = asyncio.run(reset_interrupted_ingests(session, IN_FLIGHT_STATUSES, reason="x"))
    assert out == 0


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


# ==================== 作业入口装配：两个服务各装自己那一半 ====================
def _patch_repos(monkeypatch, doc, kb, *, chunks=None):
    """装配测试的仓储替身：_PipelineBase 是在构造时才 import 这些类，故 patch 模块属性有效。"""
    docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
    kbs = SimpleNamespace(get_by_id=AsyncMock(return_value=kb))
    import common.repositories.kb_repo as kb_repo

    monkeypatch.setattr(kb_repo, "KbDocumentRepository", Mock(return_value=docs))
    monkeypatch.setattr(kb_repo, "KnowledgeBaseRepository", Mock(return_value=kbs))
    monkeypatch.setattr(kb_repo, "KbChunkRepository", Mock(return_value=chunks or FakeChunkRepo()))
    return docs, kbs


def test_chunk_assembly_failure_lands_on_doc(monkeypatch):
    """旧格式（.ppt）在装配期就被挡下：不跑流水线，直接 failed + 转换指引透出。"""
    doc = make_doc()
    doc.file_type = "ppt"
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=4))

    asyncio.run(_run_chunk_with_session(session, 1))

    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.PARSING.value  # 适配器都没装起来，败的必然是解析段
    assert "另存为 .pptx" in (doc.error_message or "")
    session.commit.assert_awaited()


def test_chunk_missing_doc_skipped(monkeypatch):
    session = AsyncMock()
    _patch_repos(monkeypatch, None, None)
    asyncio.run(_run_chunk_with_session(session, 404))
    session.commit.assert_not_awaited()


def test_chunk_assembly_wires_adapters_without_vector_layer(monkeypatch):
    """装配真把解析/切分适配器与下游触发接上了，而且**没有**向量层参数。

    这条盯的是依赖边界：chunk 侧一旦递进 embedder/indexer，镜像就瘦不下去（拆分的一半收益没了）。
    """
    doc = make_doc()
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, None)
    handoff = FakeHandoff()
    monkeypatch.setattr("common.core.ingest_client.vector_trigger", lambda: handoff)
    proc = SimpleNamespace(run=AsyncMock())
    cls = Mock(return_value=proc)
    monkeypatch.setattr(chunk_pipeline, "ChunkProcessor", cls)

    asyncio.run(_run_chunk_with_session(session, 1))

    kwargs = cls.call_args.kwargs
    assert isinstance(kwargs["parser"], DocumentParser)
    assert isinstance(kwargs["splitter"], TextSplitter)
    assert kwargs["on_chunks_ready"] is handoff  # 没接上下文的装配等于默默只落行
    assert "embedder" not in kwargs and "indexer" not in kwargs
    proc.run.assert_awaited_once_with(document_id=1)


def test_chunk_assembly_passes_budget_from_settings(monkeypatch):
    """装配点把 Settings 里的预算显式递下去：“改了环境变量却停在构造默认值上”靠这条挡。

    构造侧的 None=读 Settings 已能兜住最终数值，但光看结果分不出是装配点递的还是
    构造内建的；这条钉的是装配链路本身。与上面那条各守一端：那条验 splitter 收到什么，
    这条验 _run_chunk_with_session 读 Settings。
    """
    from common.core.config import settings

    doc = make_doc()
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, None)
    monkeypatch.setattr(settings, "chunk_size", 1234)
    monkeypatch.setattr(settings, "chunk_overlap", 300)
    monkeypatch.setattr("common.core.ingest_client.vector_trigger", lambda: FakeHandoff())
    cls = Mock(return_value=SimpleNamespace(run=AsyncMock()))
    monkeypatch.setattr(chunk_pipeline, "ChunkProcessor", cls)

    asyncio.run(_run_chunk_with_session(session, 1))

    assert cls.call_args.kwargs["chunk_size"] == 1234
    assert cls.call_args.kwargs["chunk_overlap"] == 300


def _patch_vector_env(monkeypatch, *, enabled=True, endpoint=None):
    """向量装配的两个外部依赖：MILVUS 开关 + 嵌入口（端点整包从 DB 密文解出）。"""
    import common.services.embedding_config_service as ecs

    monkeypatch.setattr(vector_store, "is_enabled", lambda: enabled)
    svc = Mock(
        return_value=SimpleNamespace(get_active_endpoint=AsyncMock(return_value=endpoint))
    )
    monkeypatch.setattr(ecs, "EmbeddingConfigService", svc)


def test_vector_assembly_requires_active_endpoint(monkeypatch):
    """向量层启用但没有可用嵌入端点：装配失败得落在文档上，而不是只留一行日志。"""
    doc = make_doc(status=DocStatus.CHUNKED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=4))
    _patch_vector_env(monkeypatch, enabled=True, endpoint=None)

    asyncio.run(_run_vector_with_session(session, 1, False))

    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.EMBEDDING.value
    assert "未配置嵌入端点" in (doc.error_message or "")


def test_vector_assembly_blocks_dim_mismatch(monkeypatch):
    """建库后换错端点（维度不同）在装配期就拦下，而不是首批向量校验才炸。"""
    doc = make_doc(status=DocStatus.CHUNKED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    session = AsyncMock()
    _patch_repos(monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=4))
    _patch_vector_env(
        monkeypatch, enabled=True,
        endpoint={"model": "m", "base_url": "https://x/v1", "api_key": "k", "dim": 8},
    )
    emb = Mock()
    monkeypatch.setattr(vector_pipeline, "build_embedder", Mock(return_value=emb))

    asyncio.run(_run_vector_with_session(session, 1, False))

    assert doc.status == DocStatus.FAILED
    assert doc.failed_step == DocStatus.EMBEDDING.value
    assert "维度" in (doc.error_message or "")
    vector_pipeline.build_embedder.assert_not_called()  # 拦在构造之前，不能先建好再报错


def test_vector_assembly_uses_kb_dim_and_passes_purge(monkeypatch):
    """装配成功 paths：embedder 按端点建、indexer 维度取库上固化的 embedding_dim、purge 透传。"""
    doc = make_doc(status=DocStatus.CHUNKED)
    doc.chunks_fingerprint = chunks_fingerprint(doc.file_hash)
    session = AsyncMock()
    chunks = FakeChunkRepo(todo=[(11, "a")])
    _patch_repos(
        monkeypatch, doc, SimpleNamespace(embedding_model="m", embedding_dim=4), chunks=chunks
    )
    _patch_vector_env(
        monkeypatch, enabled=True,
        endpoint={"model": "m", "base_url": "https://x/v1", "api_key": "k", "dim": 4},
    )
    emb = FakeEmbedder(dim=4)
    monkeypatch.setattr(vector_pipeline, "build_embedder", Mock(return_value=emb))
    calls: list[str] = []
    monkeypatch.setattr(vector_store, "ensure_collection", lambda kb, dim: calls.append(f"ensure:{kb}:{dim}"))
    monkeypatch.setattr(vector_store, "upsert_vectors", lambda kb, rows: calls.append(f"upsert:{kb}"))
    monkeypatch.setattr(
        vector_store, "delete_by_doc", lambda kb, d: calls.append(f"delvec:{kb}:{d}")
    )

    asyncio.run(_run_vector_with_session(session, 1, True))

    # 维度取 kb.embedding_dim（4）而不是端点自己报的：collection 早就按建库时的维度定死了
    # ensure 排在 delvec 之前是有意的：探针就在一切向量层动作之前，连不上时轮不到 delete 去报错
    assert calls == ["ensure:9:4", "delvec:9:1", "upsert:9"]
    assert doc.status == DocStatus.READY
    vector_pipeline.build_embedder.assert_called_once()  # 端点里的 base_url/api_key 得递到构造侧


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



# ---- 并发窗口与在飞闸门 ----
def _window_probe(delay_of: Callable[[str], float], value_of: Callable[[str], float]):
    """造一个记录用的 post 替身：发出顺序、同时在飞峰值，都落进 state。

    delay_of 按批次首条文本给不同耗时（用来把"完成顺序"和"交付顺序"分开看）；
    value_of 决定该批向量的首个分量，当作批次指纹——交付序列读它就知有没有乱序。
    """
    state: dict = {"sent": [], "peak": 0, "inflight": 0}

    async def _post(url, headers=None, json=None, **_):
        batch = list(json["input"])
        state["inflight"] += 1
        state["peak"] = max(state["peak"], state["inflight"])
        state["sent"].append(batch[0])
        await asyncio.sleep(delay_of(batch[0]))
        state["inflight"] -= 1
        v = value_of(batch[0])
        return httpx.Response(
            200,
            request=httpx.Request("POST", "https://x/embeddings"),
            json={"data": [{"index": i, "embedding": [v, 0.0]} for i in range(len(batch))]},
        )

    return _post, state


def test_embed_concurrency_defaults_to_serial(monkeypatch):
    """不传 concurrency 就必须还是一问一答：这条是"默认值等于现行为"的守门用例。

    值得单独钉：并发是把双刃剑（上游按 Key 计配额），默认值一旦被谁"顺手"调大，
    上面那条 posts 顺序断言未必发现，但这里的在飞峰值会立刻 >1。
    """
    post, state = _window_probe(lambda t: 0.01, lambda t: 0.0)
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=post))
    out = asyncio.run(_make_embedder(batch_size=2).embed(list("abcdefgh")))

    assert state["sent"] == ["a", "c", "e", "g"]  # 逐批发出，没有提前抢跑
    assert state["peak"] == 1                     # 串行：任何时刻只有一个在飞
    assert len(out) == 8


def test_embed_concurrency_parallels_but_delivers_in_order(monkeypatch):
    """K=4 且第 0 批最慢：四批一起发出（峰值 4），交付仍须第 0 批最先。

    交付顺序是 processor 的 cursor 配 chunk_id 的依据，也是"逐批 commit 当检查点"的
    前提；这里用批次指纹把"完成顺序"与"交付顺序"的分离钉死，防日后有人图省事改成
    as_completed 直接 yield。
    """
    post, state = _window_probe(
        lambda t: 0.05 if t == "a" else 0.001,
        lambda t: 0.0 if t == "a" else 1.0,
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=post))
    emb = _make_embedder(batch_size=2, concurrency=4)
    out = asyncio.run(emb.embed(list("abcdefgh")))

    assert state["peak"] == 4                                  # 并行确实拉到了 K
    assert [v[0] for v in out] == [0.0] * 2 + [1.0] * 6        # 最慢那批仍排在最前
    assert state["sent"] == ["a", "c", "e", "g"]


def test_embed_window_cancels_undelivered_batches(monkeypatch):
    """中途有批失败：窗口里还没交付的必须取消，窗口外的根本不该发出。

    不取消的代价是双份的——配额照扣（钱）、且解释器退出时刷"Task was destroyed but
    it is pending"；这条同时兜住两个。
    """
    post, state = _window_probe(lambda t: 0.01, lambda t: 0.0)
    boom = httpx.Response(500, request=httpx.Request("POST", "https://x/embeddings"), text="e")

    async def _post(url, headers=None, json=None, **_):
        if list(json["input"])[0] == "c":
            return boom
        return await post(url, headers=headers, json=json)

    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=_post))
    emb = _make_embedder(
        batch_size=1, concurrency=3, retry_max_attempts=1, max_inflight=0
    )

    async def drive() -> tuple[list[list[list[float]]], str, int]:
        got: list[list[list[float]]] = []
        err = ""
        try:
            async for vectors in emb.embed_batches(list("abcdefgh")):
                got.append(vectors)
        except EmbeddingError as exc:
            err = str(exc)
        await asyncio.sleep(0.05)  # 给取消一点落地时间
        pending = [
            t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()
        ]
        return got, err, len(pending)

    got, err, pending = asyncio.run(drive())

    assert "HTTP 500" in err
    assert len(got) == 2            # a、b 已交付（编排层已 commit），c 起作废
    assert pending == 0             # 没留后台任务继续打上游
    assert "f" not in state["sent"]  # 窗口之外的批次压根没发


def test_max_inflight_caps_requests_across_documents(monkeypatch):
    """闸门是 loop 级的：两个 embedder（模拟两个文档并发摄取）合计在飞不超容量。

    单文档 K 只管自己占多少槽，配额按 API Key 计——这条钉的是"文档数 × K"不会失控。
    每个用例各起一个 asyncio.run：闸门按 loop 存，容量必须互不串味。
    """
    post, state = _window_probe(lambda t: 0.01, lambda t: 0.0)
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=post))
    a = _make_embedder(batch_size=1, concurrency=4, max_inflight=2)
    b = _make_embedder(batch_size=1, concurrency=4, max_inflight=2)

    async def drive():
        return await asyncio.gather(a.embed(list("abcd")), b.embed(list("efgh")))

    asyncio.run(drive())

    assert state["peak"] == 2   # 两边各想开 4，闸门把总量压到 2
    assert len(state["sent"]) == 8


def test_max_inflight_zero_disables_gate(monkeypatch):
    """max_inflight=0（含非法负数）= 明确关掉闸门，退回 K × 文档数自由竞争。

    关闸必须是显式表达出来的，所以用 0 而不是"设一个很大很大的数"。
    """
    post, state = _window_probe(lambda t: 0.01, lambda t: 0.0)
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=post))
    a = _make_embedder(batch_size=1, concurrency=4, max_inflight=0)
    b = _make_embedder(batch_size=1, concurrency=4, max_inflight=-1)

    async def drive():
        return await asyncio.gather(a.embed(list("abcd")), b.embed(list("efgh")))

    asyncio.run(drive())

    assert state["peak"] == 8


def test_gate_limit_is_whatever_this_loop_saw_first(monkeypatch, caplog):
    """同 loop 内出现第二个容量：沿用首次的并告警一次，不静默换信号量。

    换信号量会让已在飞的请求从总账里消失（闸门瞬间失效），所以宁可沿用旧值也要说清楚。
    生产上一进程一 loop、只配一个值，走不到这条；走到的是"测试想换容量"，
    正确解法是每条用例各起一个 loop（见上一条用例的注释）。
    """
    post, state = _window_probe(lambda t: 0.01, lambda t: 0.0)
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(side_effect=post))
    small = _make_embedder(batch_size=1, concurrency=4, max_inflight=3)
    large = _make_embedder(batch_size=1, concurrency=4, max_inflight=99)

    async def drive():
        await small.embed(["a"])            # 先占下本 loop 的首次建闸
        await asyncio.gather(
            small.embed(list("bcde")), large.embed(list("fgh"))
        )

    with caplog.at_level("WARNING", logger="vector_service.embedding"):
        asyncio.run(drive())

    assert state["peak"] == 3
    assert caplog.text.count("EMBEDDING_MAX_INFLIGHT") == 1   # 告警一次，不逐请求刷

# ==================== vector_store 原语 ====================
class _FakeSchema:
    """收集 add_field / add_function 的调用形状：schema 定义是这里唯一要验的产物。"""

    def __init__(self, trace: list) -> None:
        self.trace = trace

    def add_field(self, name, dtype, **params):
        self.trace.append(("field", name, dtype, params))

    def add_function(self, function):
        self.trace.append(("function", function))


class _FakeIndexParams:
    def __init__(self, trace: list) -> None:
        self.trace = trace

    def add_index(self, field, **params):
        self.trace.append(("index", field, params))


def _describe(*, sparse: bool = True, text: bool = True, dim: int = 4) -> dict:
    """拼一份 describe_collection 的返回体，可按需拆掉某一列（模拟旧 schema）。"""
    fields = [
        {"name": "chunk_id", "type": 5},
        {"name": vector_store.DENSE_FIELD, "type": 101, "params": {"dim": dim}},
        {"name": vector_store.DOC_FIELD, "type": 5},
    ]
    if text:
        fields.append({"name": vector_store.TEXT_FIELD, "type": 21})
    if sparse:
        fields.append({"name": vector_store.SPARSE_FIELD, "type": 104})
    return {"fields": fields}


class FakeMilvusClient:
    def __init__(self, has: bool = True) -> None:
        self.upserted: list[tuple[str, list[dict]]] = []
        self.flushed: list[str] = []
        self.deleted: list[tuple[str, str]] = []
        self.has = has
        self.trace: list = []             # schema / 索引的构造轨迹
        self.created: list[str] = []
        self.described: dict[str, dict] = {}
        self.searched: list[dict] = []
        self.search_hits: list = []       # hybrid_search 的返回（每个查询一组命中）
        self.search_exc: Exception | None = None

    def has_collection(self, name): return self.has
    def upsert(self, name, rows): self.upserted.append((name, rows))
    def flush(self, name): self.flushed.append(name)
    def delete(self, name, filter=None): self.deleted.append((name, filter))
    def create_schema(self, **kwargs): return _FakeSchema(self.trace)
    def prepare_index_params(self): return _FakeIndexParams(self.trace)
    def create_collection(self, name, schema=None, index_params=None): self.created.append(name)

    def describe_collection(self, name):
        # 故意不做默认值：没摆 schema 就 KeyError，让“忘了给”响在明处而不是静默通过
        return self.described[name]

    def hybrid_search(self, name, reqs, ranker=None, limit=None, output_fields=None):
        if self.search_exc:
            raise self.search_exc
        self.searched.append(
            {
                "name": name,
                "anns": [(r.anns_field, r.data, r.param, r.limit) for r in reqs],
                "ranker": ranker.dict() if ranker else None,
                "limit": limit,
                "output_fields": list(output_fields or []),
            }
        )
        return self.search_hits


@pytest.fixture()
def milvus_env(monkeypatch):
    client = FakeMilvusClient()
    monkeypatch.setattr(vector_store, "is_enabled", lambda: True)
    monkeypatch.setattr(vector_store, "_client", client)
    # collection 前缀写断言依赖默认值，钉住免受宿主 .env 覆盖
    monkeypatch.setattr(vector_store.settings, "milvus_collection_prefix", "kb_")
    return client


def test_ensure_collection_creates_bm25_hybrid_schema(milvus_env):
    """新建的 collection 必须自带 BM25 那一套：Function 绑定只能建表时定义，事后补不上。"""
    from pymilvus import DataType  # 延迟导：不为本文件唯一一处 dtype 比对拉整个 pymilvus 进模块层

    milvus_env.has = False  # 本用例验的是新建路径（已存在则走校验分支）
    vector_store.ensure_collection(9, 4)

    assert milvus_env.created == ["kb_9"]
    fields = {t[1]: t for t in milvus_env.trace if t[0] == "field"}
    assert set(fields) == {
        "chunk_id", "vector", "doc_id", vector_store.TEXT_FIELD, vector_store.SPARSE_FIELD,
    }
    # 正文列：开分析器且分词器是 chinese（standard 对中文等于不切，BM25 会退化到近乎无效）
    text_params = fields[vector_store.TEXT_FIELD][3]
    assert text_params["enable_analyzer"] is True
    assert text_params["analyzer_params"] == {"type": "chinese"}
    assert text_params["max_length"] == vector_store.TEXT_MAX_BYTES
    assert fields[vector_store.SPARSE_FIELD][2] == DataType.SPARSE_FLOAT_VECTOR
    # Function 绑定的两端：输入只有正文列，输出只有稀疏列
    (fn,) = [t[1] for t in milvus_env.trace if t[0] == "function"]
    assert fn.input_field_names == [vector_store.TEXT_FIELD]
    assert fn.output_field_names == [vector_store.SPARSE_FIELD]
    # 两条索引：稠密走 FLAT/COSINE（量级小，不上 ANN），稀疏走倒排/BM25
    indexes = {t[1]: t[2] for t in milvus_env.trace if t[0] == "index"}
    assert indexes["vector"]["metric_type"] == "COSINE"
    assert indexes[vector_store.SPARSE_FIELD] == {
        "index_type": "SPARSE_INVERTED_INDEX", "metric_type": "BM25",
    }


def test_ensure_collection_existing_skips_create_but_checks_schema(milvus_env):
    milvus_env.described["kb_9"] = _describe(dim=4)
    vector_store.ensure_collection(9, 4)
    assert milvus_env.created == []  # 已存在就不再建（幂等）


@pytest.mark.parametrize(
    "info,expect",
    [
        (_describe(sparse=False, text=False), "sparse_vector"),
        (_describe(text=False), "content"),
        (_describe(dim=8), "维度"),
    ],
)
def test_ensure_collection_rejects_stale_schema(milvus_env, info, expect):
    """老库缺列/维度不符必须报错：静默写进去就是一批检不出来的实体。"""
    milvus_env.described["kb_9"] = info

    with pytest.raises(vector_store.VectorStoreError) as got:
        vector_store.ensure_collection(9, 4)

    msg = str(got.value)
    assert expect in msg
    # 修复三步必须写进文案（尤其那句 UPDATE）：只说“不匹配”等于把坑留给下一个翻代码的人
    assert "drop" in msg and "UPDATE kb_chunks SET vector_id = NULL" in msg and "kb_id = 9" in msg


def test_upsert_vectors_payload_and_flush(milvus_env):
    rows = [{"chunk_id": 1, "doc_id": 2, "vector": [0.1, 0.2], "content": "正文"}]
    vector_store.upsert_vectors(9, rows)
    assert milvus_env.upserted == [("kb_9", rows)]
    assert milvus_env.flushed == ["kb_9"]  # 写后显式 flush，新向量立刻可检


def test_upsert_vectors_clips_text_at_byte_limit(milvus_env):
    """截断住在上游边界之前：Milvus 的 max_length 按字节算，超限是整批拒写。"""
    long_text = "漢" * (vector_store.TEXT_MAX_BYTES + 10)  # 一字 3 字节
    vector_store.upsert_vectors(
        9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1], "content": long_text}]
    )

    got = milvus_env.upserted[0][1][0]["content"]
    assert len(got.encode()) <= vector_store.TEXT_MAX_BYTES
    # 按字节切不能留下半个码点：errors="ignore" 丢弃残缺尾部，回读不应出替换符
    assert "\ufffd" not in got
    assert got == "漢" * (vector_store.TEXT_MAX_BYTES // 3)


def test_upsert_vectors_empty_and_disabled_noop(monkeypatch, milvus_env):
    vector_store.upsert_vectors(9, [])
    assert milvus_env.upserted == []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)
    monkeypatch.setattr(vector_store, "_client", None)
    vector_store.upsert_vectors(
        9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1], "content": "x"}]
    )  # 不抛即通过


def test_delete_by_doc_filter_and_missing_collection(milvus_env):
    vector_store.delete_by_doc(9, 7)
    assert milvus_env.deleted == [("kb_9", "doc_id == 7")]
    milvus_env.has = False
    vector_store.delete_by_doc(9, 8)
    assert len(milvus_env.deleted) == 1  # collection 不存在 → 静默


def test_upsert_vectors_replay_hits_same_primary_key(milvus_env):
    """续跑幂等的根：同 chunk_id 重放上走的是 upsert 语义（一次 RPC，不产生重复实体）。"""
    rows = [{"chunk_id": 1, "doc_id": 2, "vector": [0.1, 0.2], "content": "正文"}]
    vector_store.upsert_vectors(9, rows)
    vector_store.upsert_vectors(9, rows)
    assert milvus_env.upserted == [("kb_9", rows), ("kb_9", rows)]  # 交给 server 按主键覆盖


def test_upsert_vectors_wraps_error(milvus_env):
    def boom(name, rows): raise RuntimeError("segfault")
    milvus_env.upsert = boom
    with pytest.raises(vector_store.VectorStoreError):
        vector_store.upsert_vectors(
            9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1], "content": "x"}]
        )


def test_hybrid_search_sends_text_to_bm25_route(milvus_env):
    """两路的形状：稠密递向量、稀疏递**原始查询文本**，各自 candidate 条后 RRF 融合。"""
    milvus_env.search_hits = [[
        {"chunk_id": 7, "distance": 0.032, "entity": {"doc_id": 3}},
        {"chunk_id": 9, "distance": 0.016, "entity": {"doc_id": 3}},
    ]]

    out = vector_store.hybrid_search(
        9, dense=[0.1, 0.2], query_text="混合召回", k=2, candidate=30, rrf_k=60,
    )

    (call,) = milvus_env.searched
    assert call["name"] == "kb_9"
    dense_req, sparse_req = call["anns"]
    assert dense_req[0] == vector_store.DENSE_FIELD and dense_req[1] == [[0.1, 0.2]]
    assert dense_req[2] == {"metric_type": "COSINE"}
    assert sparse_req[0] == vector_store.SPARSE_FIELD and sparse_req[1] == ["混合召回"]
    assert sparse_req[2] == {"metric_type": "BM25"}
    assert dense_req[3] == sparse_req[3] == 30          # 两路各取 candidate 条
    assert call["ranker"] == {"strategy": "rrf", "params": {"k": 60}}  # strategy 是 pymilvus 的小写常量
    assert call["limit"] == 2
    # 不回正文：那份只是索引副本，展示归 MySQL；也不许把 content 拖过网络
    assert call["output_fields"] == ["doc_id"]
    assert out == [(7, 3, 0.032), (9, 3, 0.016)]


@pytest.mark.parametrize("has", [True, False])
def test_hybrid_search_empty_when_layer_off_or_collection_missing(monkeypatch, milvus_env, has):
    """没配向量层、或这库压根没建过 collection：检索就该是空结果而不是报错。"""
    milvus_env.has = has

    out = vector_store.hybrid_search(
        9, dense=[0.1], query_text="q", k=5, candidate=30, rrf_k=60,
    )

    assert out == []
    if not has:
        assert milvus_env.searched == []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)
    monkeypatch.setattr(vector_store, "_client", None)
    assert vector_store.hybrid_search(
        9, dense=[0.1], query_text="q", k=5, candidate=30, rrf_k=60,
    ) == []


def test_hybrid_search_wraps_search_failure(milvus_env):
    """检索现场报错必须包成 VectorStoreError：原始 pymilvus 异常不该透到调用方文案里。"""
    milvus_env.search_exc = RuntimeError("connection refused")

    with pytest.raises(vector_store.VectorStoreError):
        vector_store.hybrid_search(
            9, dense=[0.1], query_text="q", k=5, candidate=30, rrf_k=60,
        )


def test_hybrid_search_unreachable_layer_is_error_not_empty_result(milvus_env):
    """问不到存在性 = 连不上，不能当成“没建过”静默回空结果（那是把故障伪装成没数据）。"""

    def boom(name): raise RuntimeError("grpc off")
    milvus_env.has_collection = boom

    with pytest.raises(vector_store.VectorStoreError):
        vector_store.hybrid_search(
            9, dense=[0.1], query_text="q", k=5, candidate=30, rrf_k=60,
        )


# ==================== MilvusVectorIndexer（纯向量层）====================
def _indexer_env(monkeypatch, *, upsert_exc=None):
    """替身环境：calls 记向量层调用，executed 记 SQL 语句（按形状断言，不模拟行数据）。

    切片行的写入/清理不在此列——那是 chunk 服务 KbChunkRepository 的活，本类只管向量一半。
    """
    calls: list[str] = []
    upserted: list[list[dict]] = []
    executed: list = []
    monkeypatch.setattr(vector_store, "ensure_collection", lambda kb, dim: calls.append(f"ensure:{kb}:{dim}"))

    def _upsert(kb, rows):
        calls.append(f"upsert:{kb}")
        upserted.append(rows)
        if upsert_exc:
            raise upsert_exc
    monkeypatch.setattr(vector_store, "upsert_vectors", _upsert)
    monkeypatch.setattr(vector_store, "delete_by_doc", lambda kb, doc: calls.append(f"delvec:{kb}:{doc}"))

    session = AsyncMock()

    async def _execute(stmt):
        executed.append(stmt)
        return SimpleNamespace(rowcount=0)
    session.execute.side_effect = _execute

    indexer = MilvusVectorIndexer(session, dim=2)
    return indexer, calls, executed, upserted


def test_attach_vectors_upserts_and_backfills(monkeypatch):
    indexer, calls, executed, upserted = _indexer_env(monkeypatch)
    asyncio.run(indexer.attach_vectors(
        kb_id=9, document_id=5, chunk_ids=[100, 101], vectors=[[0.1, 0.2], [0.3, 0.4]],
        contents=["甲正文", "乙正文"],
    ))
    assert calls == ["ensure:9:2", "upsert:9"]
    assert upserted == [[
        {"chunk_id": 100, "doc_id": 5, "vector": [0.1, 0.2], "content": "甲正文"},
        {"chunk_id": 101, "doc_id": 5, "vector": [0.3, 0.4], "content": "乙正文"},
    ]]
    # 主键复用契约（vector_id == chunk_id）：回填退化成一条 SET，不必逐行 CASE
    assert "UPDATE kb_chunks SET vector_id=kb_chunks.id" in str(executed[-1])


def test_attach_vectors_ensures_collection_once(monkeypatch):
    """逐批写向量不该每批多一次 has_collection 往返。"""
    indexer, calls, _, _ = _indexer_env(monkeypatch)
    for chunk_ids, vecs, bodies in (([100], [[0.1, 0.2]], ["甲"]), ([101], [[0.3, 0.4]], ["乙"])):
        asyncio.run(indexer.attach_vectors(
            kb_id=9, document_id=5, chunk_ids=chunk_ids, vectors=vecs, contents=bodies,
        ))
    assert calls.count("ensure:9:2") == 1 and calls.count("upsert:9") == 2


def test_attach_vectors_failure_does_not_wipe_document(monkeypatch):
    """单批失败就地向上抛：不清整篇——别的批次是已经付过账的检查点，重放靠 upsert 幂等抹平。"""
    indexer, calls, _, _ = _indexer_env(
        monkeypatch, upsert_exc=vector_store.VectorStoreError("boom")
    )
    with pytest.raises(vector_store.VectorStoreError):
        asyncio.run(indexer.attach_vectors(
            kb_id=9, document_id=5, chunk_ids=[100], vectors=[[0.1, 0.2]], contents=["甲"],
        ))
    assert calls == ["ensure:9:2", "upsert:9"]  # 没有 delvec：不反向清整篇


def test_attach_vectors_length_mismatch_raises(monkeypatch):
    indexer, calls, _, _ = _indexer_env(monkeypatch)
    with pytest.raises(ValueError, match="不符"):
        asyncio.run(indexer.attach_vectors(
            kb_id=9, document_id=5, chunk_ids=[100], vectors=[[0.1, 0.2], [0.3, 0.4]],
            contents=["甲"],
        ))
    assert calls == []


def test_attach_vectors_content_count_mismatch_raises(monkeypatch):
    """正文条数也得卡在同一道门上：错位不报错、只静默脏掉 BM25 召回，必须停在碰向量层之前。"""
    indexer, calls, executed, upserted = _indexer_env(monkeypatch)
    with pytest.raises(ValueError, match="正文条数"):
        asyncio.run(indexer.attach_vectors(
            kb_id=9, document_id=5, chunk_ids=[100, 101], vectors=[[0.1, 0.2], [0.3, 0.4]],
            contents=["只有一片"],
        ))
    assert calls == [] and upserted == [] and executed == []


def test_attach_vectors_empty_batch_is_noop(monkeypatch):
    indexer, calls, executed, _ = _indexer_env(monkeypatch)
    asyncio.run(indexer.attach_vectors(
        kb_id=9, document_id=5, chunk_ids=[], vectors=[], contents=[],
    ))
    assert calls == [] and executed == []


def test_delete_vectors_touches_only_the_vector_layer(monkeypatch):
    """重切后的孤儿向量清理：只发 Milvus 删除，不动 MySQL 行，也不自己提交。"""
    indexer, calls, executed, _ = _indexer_env(monkeypatch)
    asyncio.run(indexer.delete_vectors(kb_id=9, document_id=5))
    assert calls == ["delvec:9:5"]
    assert executed == []
    indexer._session.commit.assert_not_awaited()  # 提交权始终在编排层
