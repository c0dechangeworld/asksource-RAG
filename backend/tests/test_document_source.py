"""解析输入源（DocumentSource）与大文档闸门测试：路径优先、文本直读、进程内并发限流。

覆盖三块，都是"摄取不再把整份文件读进内存"这条契约的两端：
- DocumentSource / _util 读取件：key→本地路径优先、字节兜底；read_text 编码嗅探；as_library_arg。
- LocalStorage.local_path：真实本地后端直给路径（本文件是唯一直接测存储实现处）。
- _memory_gate：大文档进程内串行、小文档不受闸、阈 0 关闭；以及 _run_with_session 真的围了闸门。

约定同既有测试：不用 pytest-asyncio，asyncio.run 驱动。
运行（在 backend 目录）：
    python -m pytest tests/test_document_source.py -v
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from vector_service import vector_store
from common.core.config import settings
from common.core.file_store import FileStoreError, LocalStorage
from chunk_service.parsers._util import as_library_arg, read_text
from chunk_service import processor as chunk_pipeline
from common.core.ingest_contract import BlockKind, DocumentSource


class FakeStorage:
    """够用的存储替身：本地路径可配（None=无本地形态），并记录是否被读过字节。"""

    def __init__(self, path: str | None = None, payload: bytes = b"") -> None:
        self._path = path
        self.payload = payload
        self.stream_calls = 0

    async def local_path(self, key: str) -> str | None:
        return self._path

    async def read_stream(self, key: str, chunk_size: int = 0):
        self.stream_calls += 1
        yield self.payload


def patch_storage(monkeypatch, storage: FakeStorage) -> FakeStorage:
    monkeypatch.setattr("common.core.file_store.get_storage", lambda: storage)
    return storage


# ==================== DocumentSource：取用形态 ====================
def test_source_requires_exactly_one_of_key_and_raw():
    with pytest.raises(ValueError, match="只需要"):
        DocumentSource(file_type="txt")
    with pytest.raises(ValueError, match="只需要"):
        DocumentSource(file_type="txt", key="a", raw=b"a")


def test_resolve_prefers_local_path_and_never_reads_bytes(monkeypatch):
    """有本地形态时一个字节都不该读：这是本段改造的全部收益，用 stream_calls 钉住。"""
    st = patch_storage(monkeypatch, FakeStorage(path="/data/kb/1/a.docx"))
    src = DocumentSource(file_type="docx", key="kb/1/a.docx")

    target = asyncio.run(src.resolve())

    assert target == "/data/kb/1/a.docx"
    assert st.stream_calls == 0


def test_resolve_falls_back_to_bytes_without_local_form(monkeypatch):
    """远端后端（local_path 给 None）才退回整份字节——行为与改造前一致。"""
    st = patch_storage(monkeypatch, FakeStorage(path=None, payload=b"zip-bytes"))
    src = DocumentSource(file_type="docx", key="kb/1/a.docx")

    assert asyncio.run(src.resolve()) == b"zip-bytes"
    assert st.stream_calls == 1


def test_raw_source_has_no_local_path():
    src = DocumentSource(file_type="pdf", raw=b"%PDF-1.7")

    assert asyncio.run(src.local_path()) is None
    assert asyncio.run(src.resolve()) == b"%PDF-1.7"
    assert asyncio.run(src.read_bytes()) == b"%PDF-1.7"


def test_as_library_arg_passes_path_wraps_bytes():
    target = as_library_arg("/tmp/a.docx")
    assert target == "/tmp/a.docx"
    buf = as_library_arg(b"abc")
    assert hasattr(buf, "read") and buf.read() == b"abc"


# ==================== _util.read_text：编码嗅探直读 ====================
def test_read_text_uses_path_and_picks_gb18030(tmp_path, monkeypatch):
    p = tmp_path / "gbk.txt"
    p.write_bytes("第一段中文。\n第二段中文。\n".encode("gb18030"))
    st = patch_storage(monkeypatch, FakeStorage(path=str(p)))

    got = asyncio.run(read_text(DocumentSource(file_type="txt", key="kb/1/gbk.txt")))

    assert got == "第一段中文。\n第二段中文。\n"
    assert st.stream_calls == 0  # 没走"整份字节再解码"的老路


def test_read_text_survives_multibyte_cut_at_sniff_boundary(tmp_path, monkeypatch):
    """UTF-8 中文每字 3 字节，64KB 窗口必切在半个字上：回删末尾重试后仍认 utf-8。

    少了这一步，大 UTF-8 中文文件会被误判到 latin-1，整篇乱码且不报错——
    这是本改造最容易埋进去的坑，所以写成回归测试而不是注释。
    """
    text = "汉字" * 40000  # 240KB，远超嗅探窗口
    p = tmp_path / "big.txt"
    p.write_bytes(text.encode("utf-8"))
    patch_storage(monkeypatch, FakeStorage(path=str(p), payload=b"never"))

    assert asyncio.run(read_text(DocumentSource(file_type="txt", key="k"))) == text


def test_read_text_falls_back_to_byte_chain_when_unsniffable(tmp_path, monkeypatch):
    """嗅不出编码（坏字节）→ 退回 decode_text 兜底链：宁乱码不抛，语义与旧版一致。"""
    p = tmp_path / "weird.txt"
    p.write_bytes(b"a\xffb")
    st = patch_storage(monkeypatch, FakeStorage(path=str(p), payload=b"a\xffb"))

    got = asyncio.run(read_text(DocumentSource(file_type="txt", key="k")))

    assert got == "aÿb"  # latin-1 兜底
    assert st.stream_calls == 1


def test_read_text_returns_to_byte_chain_when_tail_is_broken(tmp_path, monkeypatch):
    """前 64KB 干净、后段藏坏字节：嗅探会定到 utf-8，整读时报错 → 退回字节兜底链。

    这条分支存在的理由就是不改旧语义：旧版 decode_text 对坏文件也不抛，
    路径分支不能因为“嗅探过了”就新增一种解析失败。
    """
    p = tmp_path / "tail.txt"
    p.write_bytes("正文".encode("utf-8") * 20000 + b"\xff")
    st = patch_storage(monkeypatch, FakeStorage(path=str(p), payload=p.read_bytes()))

    got = asyncio.run(read_text(DocumentSource(file_type="txt", key="k")))

    assert got.endswith("ÿ") and st.stream_calls == 1


def test_read_text_with_raw_source_skips_file_branch(monkeypatch):
    patch_storage(monkeypatch, FakeStorage(path="/should/not/be/used"))
    src = DocumentSource(file_type="md", raw="# 标题\n\n正文\n".encode("utf-8"))

    assert asyncio.run(read_text(src)) == "# 标题\n\n正文\n"


# ==================== LocalStorage.local_path ====================
def _chunks(*items: bytes):
    async def gen():
        for it in items:
            yield it

    return gen()


def test_local_storage_returns_path_for_existing_and_none_for_missing(tmp_path):
    store = LocalStorage(str(tmp_path))
    key = "kb/9/x/a.txt"
    asyncio.run(store.save(key, _chunks(b"hello")))

    got = asyncio.run(store.local_path(key))

    assert got is not None and Path(got).read_bytes() == b"hello"
    assert asyncio.run(store.local_path("kb/9/x/missing.txt")) is None
    assert asyncio.run(store.local_path("kb/9/x")) is None  # 目录不是文件


def test_local_storage_rejects_escaping_key(tmp_path):
    store = LocalStorage(str(tmp_path))
    with pytest.raises(FileStoreError):
        asyncio.run(store.local_path("../outside.txt"))


# ==================== 真存储端到端：解析器真的能只拿路径跑起来 ====================
def test_docx_parser_reads_through_real_local_storage(tmp_path, monkeypatch):
    """用真 LocalStorage 跑 key→路径→python-docx：钉住“路径入参真能喂活库”的假设。

    单元替身只能证明传了路径，证明不了 python-docx 收不收这个 str——这一条跨过了那条缝。
    """
    import io

    from docx import Document

    from chunk_service.parsers.docx import DocxParser

    store = LocalStorage(str(tmp_path))
    monkeypatch.setattr("common.core.file_store.get_storage", lambda: store)
    d = Document()
    d.add_heading("章标题", level=1)
    d.add_paragraph("正文一段。")
    buf = io.BytesIO()
    d.save(buf)
    key = "kb/1/uuid/a.docx"
    asyncio.run(store.save(key, _chunks(buf.getvalue())))

    parsed = asyncio.run(DocxParser().parse(source=DocumentSource(file_type="docx", key=key)))

    assert [b.text for b in parsed.blocks] == ["章标题", "正文一段。"]
    assert parsed.blocks[1].section_path == "章标题"


def test_pdf_parser_reads_through_real_local_storage(tmp_path, monkeypatch):
    """pymupdf 由 stream 改为路径入参：这里钉住 open(str) 确实能解同一份文档。"""
    import pymupdf

    from chunk_service.parsers.pdf import PdfParser

    store = LocalStorage(str(tmp_path))
    monkeypatch.setattr("common.core.file_store.get_storage", lambda: store)
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Chapter One", fontsize=20)
    page.insert_text((72, 140), "Body of chapter one.", fontsize=11)
    raw = doc.tobytes()
    doc.close()
    key = "kb/1/uuid/a.pdf"
    asyncio.run(store.save(key, _chunks(raw)))

    parsed = asyncio.run(PdfParser().parse(source=DocumentSource(file_type="pdf", key=key)))

    assert parsed.metadata["page_count"] == 1
    assert "Chapter One" in [b.text for b in parsed.blocks if b.kind is BlockKind.HEADING]


# ==================== 大文档闸门 ====================
def _peak_concurrency(n: int, size: int, *, gate) -> int:
    """并排放 n 个任务穿过 gate(size)，返回同时在闸内的峰值。"""
    live = peak = 0

    async def one() -> None:
        nonlocal live, peak
        async with gate(size):
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.02)
            live -= 1

    async def main() -> None:
        await asyncio.gather(*(one() for _ in range(n)))

    asyncio.run(main())
    return peak


@pytest.fixture()
def gate_settings(monkeypatch):
    """阈 100B、并发 1：把"大文档"降到测试尺寸，闸门语义才可观测。"""
    monkeypatch.setattr(settings, "ingest_large_file_bytes", 100)
    monkeypatch.setattr(settings, "ingest_large_concurrency", 1)
    return chunk_pipeline._memory_gate


def test_large_docs_are_serialized(gate_settings):
    assert _peak_concurrency(4, 5000, gate=gate_settings) == 1


def test_small_docs_do_not_queue_behind_large(gate_settings):
    """小文档完全不进闸：并发数不受大文档闸门拖累。"""
    assert _peak_concurrency(3, 50, gate=gate_settings) == 3


def test_threshold_zero_disables_the_gate(monkeypatch):
    monkeypatch.setattr(settings, "ingest_large_file_bytes", 0)
    monkeypatch.setattr(settings, "ingest_large_concurrency", 1)
    assert _peak_concurrency(3, 10_000, gate=chunk_pipeline._memory_gate) == 3


def test_concurrency_limit_is_respected(monkeypatch):
    monkeypatch.setattr(settings, "ingest_large_file_bytes", 100)
    monkeypatch.setattr(settings, "ingest_large_concurrency", 2)
    assert _peak_concurrency(5, 10_000, gate=chunk_pipeline._memory_gate) == 2


# ==================== 装配接线：切分入口真的围了闸门 ====================
def _assembly_doc(file_size: int) -> SimpleNamespace:
    return SimpleNamespace(
        id=1, kb_id=9, file_type="txt", file_path="kb/9/x/a.txt", file_size=file_size,
        status=chunk_pipeline.DocStatus.PENDING, chunk_count=0, error_message=None,
    )


def test_run_with_session_wraps_ingest_in_memory_gate(monkeypatch):
    """闸门尺寸取自 doc.file_size：接线错位（拿错字段/忘围）就该在这里炸。

    闸门现在只围 chunk 服务那一段（解析才是内存大户），故驱动的是 _run_chunk_with_session。
    """
    doc = _assembly_doc(file_size=4321)
    docs, kbs = AsyncMock(), AsyncMock()
    docs.get_by_id = AsyncMock(return_value=doc)
    kbs.get_by_id = AsyncMock(return_value=SimpleNamespace(embedding_model="m", embedding_dim=4))
    import common.repositories.kb_repo as kb_repo

    monkeypatch.setattr(kb_repo, "KbDocumentRepository", Mock(return_value=docs))
    monkeypatch.setattr(kb_repo, "KnowledgeBaseRepository", Mock(return_value=kbs))
    monkeypatch.setattr(vector_store, "is_enabled", lambda: False)

    seen: list[int] = []

    @asynccontextmanager
    async def spy_gate(size: int):
        seen.append(size)
        yield

    monkeypatch.setattr(chunk_pipeline, "_memory_gate", spy_gate)
    ran = []

    class SpyProcessor:
        def __init__(self, *args, **kwargs) -> None:
            pass

        async def run(self, *, document_id: int) -> None:
            ran.append(document_id)

    monkeypatch.setattr(chunk_pipeline, "ChunkProcessor", SpyProcessor)

    asyncio.run(chunk_pipeline._run_chunk_with_session(AsyncMock(), 1))

    assert seen == [4321] and ran == [1]
