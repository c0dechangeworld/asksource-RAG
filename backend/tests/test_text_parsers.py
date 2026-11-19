"""文本类解析器单元测试：txt/md/csv/tsv/json/html + _util 公共件。

均用内联字符串（无需外部夹具）。同时覆盖共享工具与"解析→切分"协作。

运行（在 backend 目录）：
    python -m pytest tests/test_text_parsers.py -v
"""
from __future__ import annotations

import asyncio
import json as _json

import pytest

from chunk_service.parsers._util import (
    clean_heading_text,
    decode_text,
    join_path,
    push_heading,
    read_text,
    table_blocks_from_grid,
)
from chunk_service.parsers.csv import CsvParser
from chunk_service.parsers.html import HtmlParser
from chunk_service.parsers.json import JsonParser
from chunk_service.parsers.md import MarkdownParser
from chunk_service.parsers.txt import TxtParser
from chunk_service.splitters import HeadingAwareSplitter
from common.core.ingest_contract import (
    BlockKind,
    DocumentSource,
    PaginationKind,
    ParsedDocument,
)


def _parse(cls, ft: str, text: str) -> ParsedDocument:
    return asyncio.run(cls().parse(source=DocumentSource(file_type=ft, raw=text.encode("utf-8"))))


def _kinds(doc: ParsedDocument) -> list[BlockKind]:
    return [b.kind for b in doc.blocks]


# ==================== TXT ====================
def test_txt_splits_on_blank_lines():
    doc = _parse(TxtParser, "txt", "第一段。\n续行。\n\n\n第二段。")
    assert _kinds(doc) == [BlockKind.TEXT, BlockKind.TEXT]
    assert doc.blocks[0].text == "第一段。\n续行。"  # 段内换行保留
    assert doc.blocks[1].text == "第二段。"
    assert doc.pagination is PaginationKind.NONE


def test_txt_no_empty_blocks():
    doc = _parse(TxtParser, "txt", "\n\n   \n只有这一段\n\n  ")
    assert [b.text for b in doc.blocks] == ["只有这一段"]


# ==================== MARKDOWN ====================
def test_md_heading_stack_drives_section_path():
    doc = _parse(
        MarkdownParser,
        "md",
        "# 一级\n内容A\n## 二级\n内容B\n# 回到一级\n内容C",
    )
    by_text = {b.text: b for b in doc.blocks if b.kind is BlockKind.TEXT}
    assert by_text["内容A"].section_path == "一级"
    assert by_text["内容B"].section_path == "一级 > 二级"
    assert by_text["内容C"].section_path == "回到一级"  # 回退应弹出旧栈


def test_md_heading_bold_markers_stripped():
    """标题里的成对 ** 是排版噪声：入栈前剥掉，HEADING.text 与拼出的 section_path 都不带星号。"""
    doc = _parse(MarkdownParser, "md", "## 二、大纲\n#### **2.2** 编号列表\n正文\n")
    heads = [b for b in doc.blocks if b.kind is BlockKind.HEADING]
    assert [h.text for h in heads] == ["二、大纲", "2.2 编号列表"]
    body = next(b for b in doc.blocks if b.kind is BlockKind.TEXT)
    assert body.section_path == "二、大纲 > 2.2 编号列表"


def test_md_body_inline_bold_preserved():
    """剥星号只管标题：正文是散文，行内强调原样保留（归一是块级的事）。"""
    doc = _parse(MarkdownParser, "md", "# 章\n这是 **重点** 内容\n")
    assert doc.blocks[-1].text == "这是 **重点** 内容"


def test_md_code_fence_preserves_newlines():
    doc = _parse(MarkdownParser, "md", "# T\n```python\na=1\nb=2\n```\n")
    code = next(b for b in doc.blocks if b.kind is BlockKind.CODE)
    assert code.text == "a=1\nb=2"


def test_md_table_drops_separator_row():
    doc = _parse(MarkdownParser, "md", "| A | B |\n| --- | --- |\n| 1 | 2 |\n")
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["A", "B"], ["1", "2"]]  # 分隔行不入库
    assert "| A | B |" in table.text


def test_md_lists_unordered_and_ordered():
    doc = _parse(MarkdownParser, "md", "- 无序甲\n- 无序乙\n1. 有序一\n2. 有序二\n")
    items = [b.text for b in doc.blocks if b.kind is BlockKind.LIST]
    assert items == ["无序甲", "无序乙", "有序一", "有序二"]


def test_md_softwrap_paragraph_joins():
    doc = _parse(MarkdownParser, "md", "这是第一行\n这是第二行\n")
    assert doc.blocks[0].kind is BlockKind.TEXT
    assert doc.blocks[0].text == "这是第一行 这是第二行"


# ==================== CSV / TSV ====================
def test_csv_basic_table():
    doc = _parse(CsvParser, "csv", "name,age\n张三,30\n李四,25\n")
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["name", "age"], ["张三", "30"], ["李四", "25"]]


def test_tsv_uses_tab_delimiter():
    doc = _parse(CsvParser, "tsv", "name\tage\n张三\t30\n")
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["name", "age"], ["张三", "30"]]


def test_csv_blank_rows_dropped():
    doc = _parse(CsvParser, "csv", "a,b\n,\nc,d\n")
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["a", "b"], ["c", "d"]]


def test_csv_row_windowing_repeats_header():
    parser = CsvParser(max_table_rows=2)
    text = "h1,h2\n" + "\n".join(f"r{i},{i}" for i in range(5))
    doc = asyncio.run(parser.parse(source=DocumentSource(file_type="csv", raw=text.encode("utf-8"))))
    tables = [b for b in doc.blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 3  # ceil(5/2)
    assert all(t.rows[0] == ["h1", "h2"] for t in tables)


# ==================== JSON ====================
def test_json_record_array_becomes_table():
    payload = '[{"id":1,"name":"甲","ok":true},{"id":2,"name":"乙"}]'
    doc = _parse(JsonParser, "json", payload)
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    # 键并集，第二行缺 ok → 空串
    assert table.rows == [["id", "name", "ok"], ["1", "甲", "true"], ["2", "乙", ""]]
    assert doc.metadata["shape"] == "records"


def test_json_object_becomes_code_block():
    doc = _parse(JsonParser, "json", '{"a": 1, "b": [1, 2]}')
    assert doc.blocks[0].kind is BlockKind.CODE
    assert doc.metadata["shape"] == "value"
    # pretty 可被 json.loads 回读
    assert _json.loads(doc.blocks[0].text) == {"a": 1, "b": [1, 2]}


def test_json_invalid_raises():
    with pytest.raises(_json.JSONDecodeError):
        _parse(JsonParser, "json", "{not json}")


# ==================== HTML ====================
def test_html_headings_and_paragraphs():
    doc = _parse(HtmlParser, "html", "<h1>章</h1><p>正文一</p><h2>节</h2><p>正文二</p>")
    by_text = {b.text: b for b in doc.blocks if b.kind is BlockKind.TEXT}
    assert by_text["正文一"].section_path == "章"
    assert by_text["正文二"].section_path == "章 > 节"


def test_html_inline_merged_into_block():
    doc = _parse(HtmlParser, "html", "<p>前<b>粗</b><i>斜</i>后</p>")
    assert doc.blocks[0].text == "前粗斜后"


def test_html_list_and_table_and_code():
    doc = _parse(
        HtmlParser,
        "html",
        "<ul><li>甲</li><li>乙</li></ul>"
        "<table><tr><th>X</th></tr><tr><td>1</td></tr></table>"
        "<pre>int main(){} </pre>",
    )
    assert [b.text for b in doc.blocks if b.kind is BlockKind.LIST] == ["甲", "乙"]
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["X"], ["1"]]
    assert next(b for b in doc.blocks if b.kind is BlockKind.CODE).text == "int main(){}"


def test_html_skips_script_style():
    doc = _parse(HtmlParser, "html", "<p>保留</p><script>var x=1</script><style>p{}</style>")
    texts = " ".join(b.text for b in doc.blocks)
    assert "var x=1" not in texts and "p{}" not in texts


def test_html_empty_table_row_dropped():
    doc = _parse(HtmlParser, "html", "<table><tr><td></td></tr><tr><td>v</td></tr></table>")
    table = next(b for b in doc.blocks if b.kind is BlockKind.TABLE)
    assert table.rows == [["v"]]  # 全空行被丢弃


# ==================== 共享 _util ====================
def test_decode_text_handles_bom_and_fallback():
    assert decode_text("中文".encode("utf-8-sig")) == "中文"  # BOM 去除
    assert decode_text("中文".encode("gb18030")) == "中文"  # 中文编码链
    assert decode_text(b"\xff\xfeabc")  # latin-1 兜底不抛


def test_push_and_join_path():
    stack: list[tuple[int, str]] = []
    push_heading(stack, 1, "A")
    push_heading(stack, 2, "B")
    assert join_path(stack) == "A > B"
    push_heading(stack, 1, "C")  # 回退一级
    assert join_path(stack) == "C"
    assert join_path([]) is None


def test_clean_heading_text_only_touches_bold_pairs():
    """只剥成对 **：单星（斜体/乘号）与 __（可能是标识符）一律不动，宁留噪声不吃真字符。"""
    assert clean_heading_text("**2.2** 编号列表") == "2.2 编号列表"
    assert clean_heading_text("甲 **重点** 乙") == "甲 重点 乙"      # 中段加粗也剥 + 空格折叠
    assert clean_heading_text("a*b 与 __init__") == "a*b 与 __init__"  # 单星/双下划线不动
    assert clean_heading_text("**孤星") == "**孤星"                  # 无成对则原样


def test_table_blocks_empty_and_degenerate():
    assert table_blocks_from_grid([], max_rows=100) == []
    only_header = table_blocks_from_grid([["a", "b"]], max_rows=100)
    assert len(only_header) == 1 and only_header[0].rows == [["a", "b"]]


# ==================== 解析 → 切分 协作 ====================
def test_md_blocks_flow_into_splitter():
    doc = _parse(MarkdownParser, "md", "# 一\n甲\n# 二\n乙\n")
    # 关碎块护栏：本例验证标题分段机制（甲/乙各一字的小节仍逐节分开）
    drafts = HeadingAwareSplitter(min_chunk_ratio=0.0).split(doc, chunk_size=1000, chunk_overlap=0)
    assert [d.section_path for d in drafts] == ["一", "二"]
