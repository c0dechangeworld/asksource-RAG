"""XlsxParser 单元测试：分窗/表头重复/值格式化/空表/分页语义 + _fmt_cell 直测。

即时用 openpyxl 在内存造工作簿，无需外部夹具。

运行（在 backend 目录）：
    python -m pytest tests/test_xlsx_parser.py -v
"""
from __future__ import annotations

import asyncio
import io
from datetime import date, datetime

from openpyxl import Workbook

from chunk_service.parsers import get_parser
from chunk_service.parsers.xlsx import XlsxParser, _fmt_cell
from common.core.ingest_contract import (
    BlockKind,
    DocumentSource,
    PaginationKind,
    ParsedDocument,
)


def _save(wb: Workbook) -> bytes:
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _parse(wb: Workbook, *, max_rows: int = 100) -> ParsedDocument:
    parser = XlsxParser(max_table_rows=max_rows)
    source = DocumentSource(file_type="xlsx", raw=_save(wb))
    return asyncio.run(parser.parse(source=source))


# ==================== 结构：表名标题 + 表格 ====================
def test_sheet_becomes_heading_and_table():
    wb = Workbook()
    ws = wb.active
    ws.title = "员工"
    ws.append(["姓名", "部门"])
    ws.append(["张三", "研发"])
    doc = _parse(wb)

    headings = [b for b in doc.blocks if b.kind is BlockKind.HEADING]
    assert [h.text for h in headings] == ["员工"]
    tables = [b for b in doc.blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 1
    assert tables[0].rows == [["姓名", "部门"], ["张三", "研发"]]
    assert tables[0].section_path == "员工"


def test_multiple_sheets_each_anchored():
    wb = Workbook()
    wb.active.title = "A"
    wb.active.append(["x"])
    wb.active.append(["1"])
    b = wb.create_sheet("B")
    b.append(["y"])
    b.append(["2"])
    doc = _parse(wb)

    paths = [blk.section_path for blk in doc.blocks if blk.kind is BlockKind.HEADING]
    assert paths == ["A", "B"]
    assert doc.metadata["sheet_count"] == 2


# ==================== 分窗：表头随行重复 ====================
def test_row_windowing_repeats_header():
    wb = Workbook()
    ws = wb.active
    ws.title = "S"
    ws.append(["h1", "h2"])  # 表头
    for i in range(5):
        ws.append([f"r{i}", str(i)])
    doc = _parse(wb, max_rows=2)  # 每窗 2 行数据

    tables = [blk for blk in doc.blocks if blk.kind is BlockKind.TABLE]
    assert len(tables) == 3  # ceil(5/2)
    for t in tables:
        assert t.rows[0] == ["h1", "h2"]  # 每窗都带表头，自足成图
    # 数据无损：拼回所有窗的数据行等于原始 5 行
    flat = [r for t in tables for r in t.rows[1:]]
    assert flat == [[f"r{i}", str(i)] for i in range(5)]


def test_single_row_sheet_degenerate_table():
    """只有表头一行：仍产出一张退化表，不丢内容。"""
    wb = Workbook()
    wb.active.title = "S"
    wb.active.append(["仅", "表头"])
    tables = [b for b in _parse(wb).blocks if b.kind is BlockKind.TABLE]
    assert len(tables) == 1
    assert tables[0].rows == [["仅", "表头"]]


# ==================== 空行/空表处理 ====================
def test_blank_rows_dropped():
    wb = Workbook()
    ws = wb.active
    ws.title = "S"
    ws.append(["a", "b"])
    ws.append([None, None])  # 全空行应被丢弃
    ws.append(["c", "d"])
    tables = [b for b in _parse(wb).blocks if b.kind is BlockKind.TABLE]
    assert tables[0].rows == [["a", "b"], ["c", "d"]]


def test_empty_sheet_skipped():
    wb = Workbook()
    wb.active.title = "EMPTY"  # 不写任何行
    doc = _parse(wb)
    assert doc.blocks == []
    assert doc.metadata["block_count"] == 0


# ==================== 分页语义 ====================
def test_pagination_none_and_no_page_numbers():
    wb = Workbook()
    ws = wb.active
    ws.title = "S"
    ws.append(["h"])
    ws.append(["v"])
    doc = _parse(wb)
    assert doc.pagination is PaginationKind.NONE
    assert doc.metadata["source"] == "xlsx"
    for blk in doc.blocks:
        assert blk.page_start is None and blk.page_end is None


# ==================== _fmt_cell 直测 ====================
def test_fmt_cell_scalar_types():
    assert _fmt_cell(None) == ""
    assert _fmt_cell(True) == "TRUE"
    assert _fmt_cell(False) == "FALSE"
    assert _fmt_cell(15000.0) == "15000"  # 整数型 float 去掉 .0
    assert _fmt_cell(18500.5) == "18500.5"
    assert _fmt_cell("  去空白  ") == "去空白"


def test_fmt_cell_dates():
    assert _fmt_cell(date(2020, 1, 1)) == "2020-01-01"
    # 若已含时间（openpyxl 常把 date 读成 midnight datetime），保留 ISO
    assert _fmt_cell(datetime(2020, 1, 1, 0, 0)) == "2020-01-01T00:00:00"


# ==================== 工厂分发 ====================
def test_get_parser_dispatch_xlsx():
    assert isinstance(get_parser("xlsx"), XlsxParser)
