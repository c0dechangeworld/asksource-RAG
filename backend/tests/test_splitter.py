"""HeadingAwareSplitter 单元测试：标题分段 / 表格整块 / 定长回退 / 索引连续 / 工厂契约。

用合成 ParsedDocument（直接造 blocks）驱动，无需真实文件——切分器只认 blocks。

运行（在 backend 目录）：
    python -m pytest tests/test_splitter.py -v
"""
from __future__ import annotations

from app.core.splitters import HeadingAwareSplitter, get_splitter, supported_strategies
from app.services.document_processor import (
    BlockKind,
    ChunkDraft,
    ParsedBlock,
    ParsedDocument,
    get_splitter as svc_get_splitter,
)


def _doc(*blocks: ParsedBlock) -> ParsedDocument:
    return ParsedDocument(blocks=list(blocks))


def _text(text: str, path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.TEXT, text=text, section_path=path)


def _heading(text: str, level: int = 1, path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.HEADING, text=text, level=level, section_path=path)


def _table(md: str, rows: list[list[str]], path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.TABLE, text=md, rows=rows, section_path=path)


def _split(doc: ParsedDocument, *, size: int = 100, overlap: int = 0) -> list[ChunkDraft]:
    return HeadingAwareSplitter().split(doc, chunk_size=size, chunk_overlap=overlap)


# ==================== 标题分段 ====================
def test_section_change_forces_new_chunk():
    """两个不同 section_path 的段落即便预算充足也应分属不同 chunk。"""
    doc = _doc(
        _heading("第一章", 1, "第一章"),
        _text("章一内容。", "第一章"),
        _heading("第二章", 1, "第二章"),
        _text("章二内容。", "第二章"),
    )
    chunks = _split(doc, size=1000)  # 预算极大，仍应按标题切开
    assert [c.section_path for c in chunks] == ["第一章", "第二章"]
    assert "章一内容" in chunks[0].content
    assert "章二内容" in chunks[1].content


def test_heading_is_not_a_standalone_chunk():
    """HEADING 块不单独成块，其文本通过 section_path 前置进入内容。"""
    doc = _doc(_heading("概述", 1, "概述"), _text("正文", "概述"))
    chunks = _split(doc)
    assert len(chunks) == 1
    assert chunks[0].content.startswith("概述\n")  # 路径前置为上下文


def test_same_section_paragraphs_merge():
    """同一路径下的多个短段落应合并进一个 chunk。"""
    doc = _doc(_text("段落一", "A"), _text("段落二", "A"), _text("段落三", "A"))
    chunks = _split(doc, size=1000)
    assert len(chunks) == 1
    assert "段落一" in chunks[0].content and "段落三" in chunks[0].content


# ==================== 表格整块不拆 ====================
def test_table_never_split_even_if_oversized():
    """超大表格宁超不拆：整体独占一个 chunk。"""
    big_md = "| " + " | ".join(f"c{i}" for i in range(50)) + " |\n| --- |\n| x |"
    doc = _doc(_heading("参数", 1, "参数"), _table(big_md, [["c0"], ["x"]], "参数"))
    chunks = _split(doc, size=20)  # 预算远小于表宽
    tables = [c for c in chunks if big_md in c.content]
    assert len(tables) == 1, "整张表应完整落在同一个 chunk 内"
    assert tables[0].section_path == "参数"


def test_table_flushes_prior_buffer_and_owns_chunk():
    """表格塞不进剩余预算时：先结旧块，表格另起。"""
    doc = _doc(
        _text("前置内容" * 10, "A"),  # 约 40 字
        _table("| h |\n| --- |\n| v |", [["h"], ["v"]], "A"),
    )
    chunks = _split(doc, size=50)
    # 表 markdown 应出现在某个 chunk，且该 chunk 不以旧文本开头（已结块）
    table_chunk = next(c for c in chunks if "| h |" in c.content)
    assert "前置内容" not in table_chunk.content


# ==================== 定长回退 ====================
def test_oversized_text_is_windowed():
    """单个超长段落按 chunk_size 切成多片。"""
    long = "字" * 250
    doc = _doc(_text(long, "A"))
    chunks = _split(doc, size=100, overlap=0)
    assert len(chunks) == 3  # ceil(250/100)
    assert all("字" in c.content for c in chunks)


def test_overlap_creates_shared_region():
    """重叠窗口：相邻片存在公共子串。"""
    long = "".join(str(i % 10) for i in range(200))  # 数字循环，便于观察重叠
    chunks = _split(_doc(_text(long, None)), size=100, overlap=20)
    # step=80 → 片1=[0:100] 片2=[80:180]：[80:100] 为公共区
    assert chunks[0].content[-20:] == chunks[1].content[:20]


def test_no_overlap_chunks_are_disjoint():
    long = "abcdefghij" * 20  # 200 字
    chunks = _split(_doc(_text(long, None)), size=100, overlap=0)
    assert "".join(c.content for c in chunks) == long  # 无重叠时无损拼接


# ==================== 索引与计量 ====================
def test_chunk_index_is_contiguous():
    doc = _doc(
        _text("一", "A"),
        _table("| t |\n| --- |\n| v |", [["t"], ["v"]], "B"),
        _text("字" * 250, "C"),
    )
    chunks = _split(doc, size=100, overlap=10)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert all(c.char_count == len(c.content) for c in chunks)
    assert all(c.token_count >= 0 for c in chunks)


def test_empty_blocks_skipped():
    doc = _doc(_text("", "A"), _heading("H", 1, "A"), _text("有内容", "A"))
    chunks = _split(doc)
    assert len(chunks) == 1


def test_page_range_aggregated():
    """pdf 场景：块带页码时 chunk 应聚合 min(page_start)/max(page_end)。"""
    doc = _doc(
        ParsedBlock(kind=BlockKind.TEXT, text="p3", section_path="A", page_start=3, page_end=3),
        ParsedBlock(kind=BlockKind.TEXT, text="p5", section_path="A", page_start=5, page_end=6),
    )
    chunks = _split(doc, size=1000)
    assert len(chunks) == 1
    assert chunks[0].page_start == 3 and chunks[0].page_end == 6


def test_docx_blocks_have_no_page_range():
    """docx 归一后 page_* 为 None，chunk 不应凭空造页码。"""
    chunks = _split(_doc(_text("内容", "A")))
    assert chunks[0].page_start is None and chunks[0].page_end is None


# ==================== 预算与参数校验 ====================
def test_invalid_chunk_size_raises():
    import pytest

    with pytest.raises(ValueError):
        HeadingAwareSplitter().split(_doc(_text("x")), chunk_size=0, chunk_overlap=0)


def test_overlap_clamped_below_size():
    """overlap >= chunk_size 应收敛到 size-1，避免窗口无法推进导致死循环。"""
    chunks = _split(_doc(_text("字" * 150, None)), size=50, overlap=999)
    assert len(chunks) >= 3  # step=1 时切片很多，至少不少于按 step=49 的数量


def test_prepend_disabled():
    splitter = HeadingAwareSplitter(prepend_section_path=False)
    chunks = splitter.split(
        _doc(_heading("章", 1, "章"), _text("内容", "章")),
        chunk_size=100,
        chunk_overlap=0,
    )
    assert chunks[0].content == "内容"
    assert chunks[0].section_path == "章"  # 路径仍在独立字段


# ==================== 工厂契约 ====================
def test_get_splitter_factory_dispatch():
    assert isinstance(get_splitter("heading_aware"), HeadingAwareSplitter)
    assert isinstance(svc_get_splitter("heading_aware"), HeadingAwareSplitter)  # services 侧委托
    assert "heading_aware" in supported_strategies()
    import pytest

    with pytest.raises(ValueError):
        get_splitter("semantic")  # 未登记策略显式报错
