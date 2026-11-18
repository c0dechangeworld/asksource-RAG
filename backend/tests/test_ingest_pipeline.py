"""摄取流水线测试：编排状态机、Embedder、vector_store 原语、MilvusChunkIndexer。

覆盖点：
- DocumentProcessor：pending→parsing→chunking→embedding→ready 的逐步提交；
  embedder=None（向量层未启用）跳过嵌入态；异常→failed+error_message；
  在途/已删文档幂等跳过；空切片也走 index 清旧。
- DashScopeEmbedder：分批、按 index 恢复顺序、条数/维度校验、HTTP 错误透出。
- get_embedder：模型注册表拦截 + 缺 DASHSCOPE_API_KEY 显式报错。
- vector_store.insert_vectors/delete_by_doc：payload 形状、flush、过滤串、未启用 no-op。
- MilvusChunkIndexer：先清后写、vector_id 回填=chunk_id、写失败自愈清理、降级只落行。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_ingest_pipeline.py -v
"""
from __future__ import annotations

import asyncio
import itertools
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.core import vector_store
from app.core.embedding import DashScopeEmbedder, EmbeddingError, get_embedder
from app.core.config import settings
from app.core.vector_indexer import MilvusChunkIndexer
from app.models.kb_document import DocStatus, KbDocument
from app.services.document_processor import (
    BlockKind,
    ChunkDraft,
    DocumentParser,
    DocumentProcessor,
    DocumentSource,
    Embedder,
    ParsedBlock,
    ParsedDocument,
    VectorIndexer,
    _run_with_session,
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
    def __init__(self, dim: int = 4, exc: Exception | None = None) -> None:
        self._dim = dim
        self._exc = exc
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


class RecordingIndexer(VectorIndexer):
    def __init__(self, exc: Exception | None = None) -> None:
        self._exc = exc
        self.calls: list[tuple] = []

    async def index(self, *, kb_id, document_id, drafts, vectors) -> list[int]:
        self.calls.append((kb_id, document_id, len(drafts), len(vectors)))
        if self._exc:
            raise self._exc
        return list(range(1, len(drafts) + 1))

    async def delete_document(self, *, kb_id, document_id) -> None:  # pragma: no cover - 未被编排直调
        pass


def make_doc(status: str = DocStatus.PENDING) -> KbDocument:
    return KbDocument(
        id=1, kb_id=9, name="a.txt", file_type="txt", file_path="kb/9/x/a.txt",
        file_hash="h", file_size=10, status=status, chunk_count=0,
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


def build_processor(doc, monkeypatch, *, raw=b"body", parser=None, embedder=None, indexer=None):
    """编排测试的公共装配：真切分器 + 注入替身，记录每次 commit 时的 status。"""
    make_storage(monkeypatch, raw)
    session = AsyncMock()
    seen: list[str] = []
    session.commit.side_effect = lambda: seen.append(doc.status)
    p = DocumentProcessor(
        session,
        parser=parser or FakeParser(),
        splitter=get_splitter("heading_aware"),
        embedder=embedder,
        indexer=indexer or RecordingIndexer(),
    )
    p.docs = SimpleNamespace(get_by_id=AsyncMock(return_value=doc))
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

    assert seen == ["parsing", "chunking", "embedding", "ready"]
    assert doc.status == DocStatus.READY and doc.chunk_count == 1
    assert emb.texts == [["hello world"]]           # 嵌入收到的正是切片正文
    assert idx.calls == [(9, 1, 1, 1)]  # kb_id, doc_id, drafts, vectors


def test_no_embedder_skips_embedding_stage(monkeypatch):
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    idx = RecordingIndexer()
    p, seen = build_processor(doc, monkeypatch, parser=parser, embedder=None, indexer=idx)

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "ready"]  # 向量层未启用：不进 embedding 态
    assert idx.calls == [(9, 1, 1, 0)]               # vectors 空 → indexer 只落行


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
    assert idx.calls == []


def test_embedder_error_marks_failed(monkeypatch):
    doc = make_doc()
    parser = FakeParser(ParsedDocument(blocks=[ParsedBlock(kind=BlockKind.TEXT, text="x")]))
    p, seen = build_processor(
        doc, monkeypatch, parser=parser,
        embedder=FakeEmbedder(exc=EmbeddingError("嵌入调用失败: 429")), indexer=RecordingIndexer(),
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "embedding", "failed"]
    assert doc.status == DocStatus.FAILED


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
    doc = make_doc(status=DocStatus.READY)  # 重做场景：上次遗留的行要被 index 先清后写兜住
    idx = RecordingIndexer()
    p, seen = build_processor(
        doc, monkeypatch, parser=FakeParser(ParsedDocument(blocks=[])),
        embedder=FakeEmbedder(), indexer=idx,
    )

    asyncio.run(p.ingest_document(document_id=1))

    assert seen == ["parsing", "chunking", "ready"]
    assert doc.chunk_count == 0
    assert idx.calls == [(9, 1, 0, 0)]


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
        self.inserted: list[tuple[str, list[dict]]] = []
        self.flushed: list[str] = []
        self.deleted: list[tuple[str, str]] = []
        self.has = has

    def has_collection(self, name): return self.has
    def insert(self, name, rows): self.inserted.append((name, rows))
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


def test_insert_vectors_payload_and_flush(milvus_env):
    rows = [{"chunk_id": 1, "doc_id": 2, "vector": [0.1, 0.2]}]
    vector_store.insert_vectors(9, rows)
    assert milvus_env.inserted == [("kb_9", rows)]
    assert milvus_env.flushed == ["kb_9"]


def test_insert_vectors_empty_and_disabled_noop(monkeypatch, milvus_env):
    vector_store.insert_vectors(9, [])
    assert milvus_env.inserted == []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)
    monkeypatch.setattr(vector_store, "_client", None)
    vector_store.insert_vectors(9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1]}])  # 不抛即通过


def test_delete_by_doc_filter_and_missing_collection(milvus_env):
    vector_store.delete_by_doc(9, 7)
    assert milvus_env.deleted == [("kb_9", "doc_id == 7")]
    milvus_env.has = False
    vector_store.delete_by_doc(9, 8)
    assert len(milvus_env.deleted) == 1  # collection 不存在 → 静默


def test_insert_vectors_wraps_error(milvus_env):
    def boom(name, rows): raise RuntimeError("segfault")
    milvus_env.insert = boom
    with pytest.raises(vector_store.VectorStoreError):
        vector_store.insert_vectors(9, [{"chunk_id": 1, "doc_id": 2, "vector": [0.1]}])


# ==================== MilvusChunkIndexer ====================
def _indexer_env(monkeypatch, *, enabled=True, insert_exc=None):
    calls: list[str] = []
    monkeypatch.setattr(vector_store, "is_enabled", lambda: enabled)
    monkeypatch.setattr(vector_store, "ensure_collection", lambda kb, dim: calls.append(f"ensure:{kb}:{dim}"))

    def _insert(kb, rows):
        calls.append(f"insert:{kb}")
        if insert_exc:
            raise insert_exc
    monkeypatch.setattr(vector_store, "insert_vectors", _insert)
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

    indexer = MilvusChunkIndexer(session, dim=2)
    drafts = [ChunkDraft(chunk_index=0, content="a", char_count=1, token_count=1)]
    return indexer, session, rows_added, calls


def test_index_rebuilds_and_backfills_vector_id(monkeypatch):
    indexer, session, rows_added, calls = _indexer_env(monkeypatch)
    out = asyncio.run(indexer.index(
        kb_id=9, document_id=5,
        drafts=[ChunkDraft(chunk_index=0, content="a"), ChunkDraft(chunk_index=1, content="b")],
        vectors=[[0.1, 0.2], [0.3, 0.4]],
    ))
    # 先清（向量+行）后写；vector_id 回填=自增 id（主键复用契约）
    assert calls == ["delvec:9:5", "ensure:9:2", "insert:9"]
    assert out == [100, 101]
    assert [r.vector_id for r in rows_added] == [100, 101]
    session.execute.assert_awaited()  # 旧行硬删走 delete 语句


def test_index_self_heals_on_insert_failure(monkeypatch):
    indexer, _, _, calls = _indexer_env(monkeypatch, insert_exc=vector_store.VectorStoreError("boom"))
    with pytest.raises(vector_store.VectorStoreError):
        asyncio.run(indexer.index(
            kb_id=9, document_id=5, drafts=[ChunkDraft(chunk_index=0, content="a")],
            vectors=[[0.1, 0.2]],
        ))
    assert calls.count("delvec:9:5") == 2  # 前置清理 + 失败自愈清理


def test_index_disabled_vector_layer_rows_only(monkeypatch):
    indexer, session, rows_added, calls = _indexer_env(monkeypatch, enabled=False)
    out = asyncio.run(indexer.index(kb_id=9, document_id=5, drafts=[ChunkDraft(chunk_index=0, content="a")], vectors=[]))
    assert calls == [] and out == [100]
    assert rows_added[0].vector_id is None  # 降级：只落行，向量缺席
    session.execute.assert_awaited()        # 但旧行清理照跑


def test_index_length_mismatch_raises(monkeypatch):
    indexer, _, _, _ = _indexer_env(monkeypatch)
    with pytest.raises(ValueError, match="不符"):
        asyncio.run(indexer.index(
            kb_id=9, document_id=5, drafts=[ChunkDraft(chunk_index=0, content="a")],
            vectors=[[0.1, 0.2], [0.3, 0.4]],
        ))
