"""PptxParser 单元测试：标题/正文/列表/表格/备注/分页/去重。

即时用 python-pptx 在内存造演示文稿（无外部夹具），覆盖各形状与 XML 项目符号检测。

运行（在 backend 目录）：
    python -m pytest tests/test_pptx_parser.py -v
"""
from __future__ import annotations

import asyncio
import io

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn
from pptx.util import Inches

from chunk_service.parsers import get_parser
from chunk_service.parsers.pptx import PptxParser, _iter_leaf_shapes
from common.core.ingest_contract import (
    BlockKind,
    DocumentSource,
    PaginationKind,
    ParsedDocument,
)


def _parse(raw: bytes) -> ParsedDocument:
    return asyncio.run(PptxParser().parse(source=DocumentSource(file_type="pptx", raw=raw)))


def _save(prs: Presentation) -> bytes:
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def _blank(prs: Presentation, title: str | None = None):
    """加一页 Title Only 版式，可选设置标题文本。"""
    slide = prs.slides.add_slide(prs.slide_layouts[5])
    if title is not None:
        slide.shapes.title.text = title
    return slide


def _bullets(tf, items: list[str]) -> None:
    """把若干段落标记为项目符号（注入 a:buChar），供 LIST 检测。"""
    first = True
    for text in items:
        para = tf.paragraphs[0] if first else tf.add_paragraph()
        first = False
        para.text = text
        pPr = para._p.get_or_add_pPr()
        pPr.append(pPr.makeelement(qn("a:buChar"), {"char": "•"}))


def test_title_becomes_heading_and_section():
    prs = Presentation()
    slide = _blank(prs, "季度回顾")
    tb = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(4), Inches(1))
    tb.text_frame.text = "增长 20%"
    doc = _parse(_save(prs))

    headings = [b for b in doc.blocks if b.kind is BlockKind.HEADING]
    assert [h.text for h in headings] == ["季度回顾"]
    assert headings[0].level == 1
    # 正文继承该页标题作 section_path
    body = next(b for b in doc.blocks if b.kind is BlockKind.TEXT)
    assert body.section_path == "季度回顾"


def test_title_not_duplicated_as_body():
    """标题占位符不应再作为 TEXT 块重复出现（shape_id 去重）。"""
    prs = Presentation()
    _blank(prs, "唯一标题")
    doc = _parse(_save(prs))
    texts = [b.text for b in doc.blocks if b.kind is BlockKind.TEXT]
    assert "唯一标题" not in texts  # 只应出现在 HEADING 里
    assert sum(1 for b in doc.blocks if b.text == "唯一标题") == 1


def test_bulleted_paragraphs_are_list():
    prs = Presentation()
    slide = _blank(prs, "清单")
    tb = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(4), Inches(2))
    _bullets(tb.text_frame, ["苹果", "香蕉"])
    doc = _parse(_save(prs))
    lists = [b for b in doc.blocks if b.kind is BlockKind.LIST]
    assert [b.text for b in lists] == ["苹果", "香蕉"]


def test_table_block_markdown():
    prs = Presentation()
    slide = _blank(prs, "参数")
    gt = slide.shapes.add_table(2, 2, Inches(1), Inches(3), Inches(4), Inches(1)).table
    gt.cell(0, 0).text = "名"
    gt.cell(0, 1).text = "值"
    gt.cell(1, 0).text = "a"
    gt.cell(1, 1).text = "b"
    doc = _parse(_save(prs))
    tables = [b for b in doc.blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 1
    assert tables[0].rows == [["名", "值"], ["a", "b"]]
    assert tables[0].text == "| 名 | 值 |\n| --- | --- |\n| a | b |"
    assert tables[0].section_path == "参数"


def test_notes_block_under_remark_path():
    prs = Presentation()
    slide = _blank(prs, "封面")
    slide.notes_slide.notes_text_frame.text = "口头补充内容"
    doc = _parse(_save(prs))
    notes = [b for b in doc.blocks if b.section_path == "封面 > 备注"]
    assert len(notes) == 1
    assert notes[0].text == "口头补充内容"


def test_page_equals_slide_index():
    """多页：page_* 应等于 1-based slide 序号，且 pagination=slide。"""
    prs = Presentation()
    s1 = _blank(prs, "第一页")
    s1.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "内容一"
    s2 = _blank(prs, "第二页")
    s2.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "内容二"
    doc = _parse(_save(prs))

    by_text = {b.text: b for b in doc.blocks if b.kind is BlockKind.TEXT}
    assert by_text["内容一"].page_start == 1 == by_text["内容一"].page_end
    assert by_text["内容二"].page_start == 2 == by_text["内容二"].page_end
    assert doc.pagination is PaginationKind.SLIDE
    assert doc.metadata["slide_count"] == 2


def test_metadata_shape():
    prs = Presentation()
    _blank(prs, "T")
    doc = _parse(_save(prs))
    assert doc.metadata["source"] == "pptx"
    assert doc.metadata["block_count"] == len(doc.blocks)


def test_get_parser_dispatch_pptx():
    assert isinstance(get_parser("pptx"), PptxParser)


# ==================== 组合形状递归 ====================
class _Leaf:
    """非分组叶子形状：shape_type 不等于 GROUP，会被直接产出。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.shape_type = MSO_SHAPE_TYPE.TEXT_BOX

    def __repr__(self) -> str:  # 断言失败时可读
        return f"Leaf({self.name})"


class _Group:
    """模拟 GroupShape：shape_type=GROUP，.shapes 返回子形状集合。"""

    shape_type = MSO_SHAPE_TYPE.GROUP

    def __init__(self, children: list) -> None:
        self._children = children

    @property
    def shapes(self):  # noqa: D102
        return self._children


def test_iter_leaf_shapes_flattens_nested_groups():
    """深度优先展开：组内叶子按顺序拉平，嵌套递归。"""
    a, b, c, d = _Leaf("a"), _Leaf("b"), _Leaf("c"), _Leaf("d")
    nested = _Group([c, _Group([d])])  # 组套组
    flat = [s.name for s in _iter_leaf_shapes([a, _Group([b, nested])])]
    assert flat == ["a", "b", "c", "d"]


def test_iter_leaf_shapes_drops_empty_groups():
    assert list(_iter_leaf_shapes([_Group([])])) == []


# ==================== 与切分器协作：slide 分段 ====================
def test_blocks_flow_into_heading_aware_splitter():
    """pptx 的 section_path（各页标题）应能让标题感知切分器按页/节切块。"""
    from chunk_service.splitters import HeadingAwareSplitter

    prs = Presentation()
    s1 = _blank(prs, "第一章")
    s1.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "甲内容"
    s2 = _blank(prs, "第二章")
    s2.shapes.add_textbox(Inches(1), Inches(2), Inches(3), Inches(1)).text_frame.text = "乙内容"
    doc = _parse(_save(prs))

    # 验证 section_path 分段机制本身：关碎块护栏，让十几字的小节仍逐页分开
    drafts = HeadingAwareSplitter(min_chunk_ratio=0.0).split(doc, chunk_size=1000, chunk_overlap=0)
    assert [d.section_path for d in drafts] == ["第一章", "第二章"]
