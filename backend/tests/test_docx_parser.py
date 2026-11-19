"""DocxParser 单元测试。

- 真实夹具：tests/fixtures/软件激活使用教程.docx（缺则回退运行期 data/uploads 原路径，再缺则 skip）。
- 合成用例：覆盖真实文档没触及的分支——表格 Markdown 序列化/转义、标题栈嵌套与回退。

运行（在 backend 目录）：
    python -m pytest tests/test_docx_parser.py -v
"""
from __future__ import annotations

import asyncio
import io
from pathlib import Path

import pytest
from docx import Document

from chunk_service.parsers import get_parser
from chunk_service.parsers.docx import DocxParser, _to_markdown_table
from common.core.ingest_contract import BlockKind, DocumentSource, ParsedDocument

SEP = " > "

# 夹具优先，回退到运行期上传目录（该目录被 git/dockerignore，不保证存在）
_FIXTURE = Path(__file__).parent / "fixtures" / "软件激活使用教程.docx"
_RUNTIME = (
    Path(__file__).resolve().parents[1]
    / "data/uploads/kb/8/c2ca9d2502ee4fee8d18ce1610b2f589/软件激活使用教程.docx"
)


def _sample_bytes() -> bytes:
    for candidate in (_FIXTURE, _RUNTIME):
        if candidate.is_file():
            return candidate.read_bytes()
    pytest.skip("样本 docx 不存在（tests/fixtures 与 data/uploads 均未找到）")


def _parse(raw: bytes) -> ParsedDocument:
    return asyncio.run(DocxParser().parse(source=DocumentSource(file_type="docx", raw=raw)))


def _build_doc(paragraphs_and_tables) -> bytes:
    """按 (kind, payload) 指令即时构造内存 docx，供合成用例使用。"""
    d = Document()
    for kind, payload in paragraphs_and_tables:
        if kind == "heading":
            text, level = payload
            d.add_heading(text, level=level)
        elif kind == "text":
            d.add_paragraph(payload)
        elif kind == "list":
            d.add_paragraph(payload, style="List Bullet")
        elif kind == "table":
            rows = payload
            tbl = d.add_table(rows=len(rows), cols=len(rows[0]))
            for ri, r in enumerate(rows):
                for ci, val in enumerate(r):
                    tbl.rows[ri].cells[ci].text = val
        else:  # pragma: no cover - 测试自保护
            raise AssertionError(f"未知指令: {kind}")
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


# ==================== 真实文档 ====================
def test_real_document_structure():
    doc = _parse(_sample_bytes())

    assert isinstance(doc, ParsedDocument)
    assert doc.metadata["source"] == "docx"
    assert doc.metadata["block_count"] == len(doc.blocks)
    assert len(doc.blocks) > 0

    # 解析器应跳过空段落：每块文本非空、kind 合法
    for b in doc.blocks:
        assert b.text.strip(), f"不应产出空文本块: {b}"
        assert isinstance(b.kind, BlockKind)
        # docx 无可靠页码，page_* 恒为 None
        assert b.page_start is None
        assert b.page_end is None

    # 教程类文档应有标题，且标题带合法层级
    headings = [b for b in doc.blocks if b.kind is BlockKind.HEADING]
    assert headings, "教程文档应含标题"
    assert all(1 <= (h.level or 0) <= 9 for h in headings)


def test_real_document_section_path_is_heading_chain():
    """section_path 的每段都必须是文档中某个标题文本（栈正确性的全局不变式）。"""
    doc = _parse(_sample_bytes())
    heading_texts = {b.text for b in doc.blocks if b.kind is BlockKind.HEADING}
    for b in doc.blocks:
        if b.section_path:
            for seg in b.section_path.split(SEP):
                assert seg in heading_texts, f"路径片段 {seg!r} 不是任何标题"


def test_real_document_flat_text_is_block_join():
    """.text 视图等于各块非空文本按空行拼接。"""
    doc = _parse(_sample_bytes())
    expected = "\n\n".join(b.text for b in doc.blocks if b.text)
    assert doc.text == expected
    assert "软件激活使用教程" in doc.text  # 首段（普通段落）应进入扁平文本


# ==================== 合成：表格块 + Markdown 转义 ====================
def test_parser_emits_table_block():
    doc = _parse(
        _build_doc(
            [
                ("heading", ("参数表", 1)),
                ("table", [["名称", "取值"], ["a|b", "说明"]]),
            ]
        )
    )
    tables = [b for b in doc.blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 1
    t = tables[0]
    # rows 保留原始网格（不转义），并继承当前标题路径
    assert t.rows == [["名称", "取值"], ["a|b", "说明"]]
    assert t.section_path == "参数表"


def test_markdown_table_escaping():
    """直接测渲染函数：竖线转义、换行折空格、表头/分隔/数据三行结构。"""
    out = _to_markdown_table([["h1", "h2"], ["a|b", "x\ny"]])
    lines = out.split("\n")
    assert lines[0] == "| h1 | h2 |"
    assert lines[1] == "| --- | --- |"
    assert lines[2] == "| a\\|b | x y |"  # 竖线被转义、换行折成空格，且未新增物理行


# ==================== 合成：标题栈嵌套与回退 ====================
def test_heading_stack_nesting_and_reset():
    doc = _parse(
        _build_doc(
            [
                ("heading", ("第一章", 1)),
                ("text", "章内容"),
                ("heading", ("1.1 小节", 2)),
                ("text", "小节内容"),
                ("heading", ("第二章", 1)),  # 回到 1 级应弹出第一章/1.1
                ("text", "第二章内容"),
            ]
        )
    )
    path_by_text = {b.text: b.section_path for b in doc.blocks if b.kind is BlockKind.TEXT}
    assert path_by_text["章内容"] == "第一章"
    assert path_by_text["小节内容"] == "第一章 > 1.1 小节"
    assert path_by_text["第二章内容"] == "第二章"


def test_list_paragraphs_recognized():
    doc = _parse(
        _build_doc([("heading", ("依赖清单", 1)), ("list", "fastapi"), ("list", "pymilvus")])
    )
    lists = [b for b in doc.blocks if b.kind is BlockKind.LIST]
    assert [b.text for b in lists] == ["fastapi", "pymilvus"]
    assert all(b.section_path == "依赖清单" for b in lists)


# ==================== 工厂分发契约 ====================
def test_get_parser_factory_dispatch():
    assert isinstance(get_parser("docx"), DocxParser)
    with pytest.raises(ValueError):
        get_parser("epub")  # 未实现类型应显式报错，而非静默返回空（pdf 已落地，见 test_pdf_parser）


def test_legacy_formats_prompt_conversion():
    """旧版 ppt/doc/xls → 编排侧委托（processor.get_parser）报 LegacyFormatError，消息含对应新格式指引。"""
    from common.core.ingest_contract import LegacyFormatError
    from chunk_service.processor import get_parser as svc_get_parser

    for legacy, target in (("ppt", "pptx"), ("doc", "docx"), ("xls", "xlsx")):
        with pytest.raises(LegacyFormatError) as ei:
            svc_get_parser(legacy)
        assert f".{target}" in str(ei.value)

    with pytest.raises(LegacyFormatError):
        svc_get_parser("DOC")  # 大小写不敏感

    # 编排层现有的 except ValueError → status=failed 能直接兜住它
    assert issubclass(LegacyFormatError, ValueError)
