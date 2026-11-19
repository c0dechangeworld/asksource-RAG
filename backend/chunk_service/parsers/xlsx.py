"""XLSX 解析器：用 openpyxl 逐工作表读取，归一成 ParsedBlock 序列。

与其他解析器共享"块 + 溯源"路线，但电子表格的结构与分页语义都特殊，故有独立取舍：
- 分块：每个工作表产出一个 HEADING(表名) 作为 section_path 锚点，随后把数据行按
  max_table_rows 分窗，**每窗渲染成一张自足的 Markdown 表**（表头随行重复），
  rows 里同样存该窗网格。这样避免"整表当单个原子 TABLE → 切分器宁超不拆 → 巨型 chunk"。
- 值：data_only 取公式的缓存结果而非表达式；None→空串，整数型 float 去掉 .0，
  日期/时间 ISO 化，bool 转 TRUE/FALSE。
- 分页：xlsx 无可靠物理页（打印分页取决于页面设置），page_* 留 None；
  语义由默认 PaginationKind.NONE 表达（不再往 metadata 塞魔法字符串）。
- 内存：read_only 流式读取（2C4G 友好），遍历后 close。合并单元格按左上取值、
  其余单元格留空（read_only 下不展开合并，属可接受的简化）。

阻塞性：openpyxl 读取为同步；重文件后续再迁 run_in_threadpool。
"""
from __future__ import annotations

from datetime import date, datetime, time
from typing import Any

from openpyxl import load_workbook

from chunk_service.parsers._util import as_library_arg, table_blocks_from_grid
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)


class XlsxParser(DocumentParser):
    """xlsx → ParsedDocument。依赖 openpyxl；损坏文件抛异常交编排层置 failed。"""

    def __init__(self, *, max_table_rows: int = 100) -> None:
        # 单个工作表内，每个 TABLE 块最多承载的数据行数（不含重复表头）。
        self._max_rows = max(1, max_table_rows)

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        # read_only 本就是逐行流式；递路径再省掉“先把整工作簿字节读进内存”那一步
        wb = load_workbook(
            as_library_arg(await source.resolve()), read_only=True, data_only=True
        )
        blocks: list[ParsedBlock] = []
        try:
            for sheet in wb.worksheets:
                blocks.extend(self._parse_sheet(sheet))
            # 元数据在 close 前取：read_only 下关闭后文件句柄失效，属性/sheetnames 不可靠
            sheet_count = len(wb.sheetnames)
            props_title = (getattr(wb.properties, "title", None) or "").strip()
        finally:
            wb.close()

        metadata = {
            "source": "xlsx",
            "block_count": len(blocks),
            "sheet_count": sheet_count,
        }
        if props_title:
            metadata["title"] = props_title
        return ParsedDocument(blocks=blocks, metadata=metadata)

    def _parse_sheet(self, sheet) -> list[ParsedBlock]:
        name = (sheet.title or "").strip()
        path = name or None

        # 归约成字符串网格，丢弃全空行
        grid: list[list[str]] = []
        for row in sheet.iter_rows(values_only=True):
            cells = [_fmt_cell(v) for v in row]
            if any(c for c in cells):
                grid.append(cells)
        if not grid:
            return []

        blocks: list[ParsedBlock] = []
        if name:
            blocks.append(
                ParsedBlock(kind=BlockKind.HEADING, text=name, level=1, section_path=path)
            )

        # 数据行分窗、表头随行重复——与 csv/tsv/json 共用同一策略
        blocks.extend(
            table_blocks_from_grid(grid, max_rows=self._max_rows, section_path=path)
        )
        return blocks


# ==================== 内部工具 ====================
def _fmt_cell(value: Any) -> str:
    """单元格原始值 → 展示字符串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    return str(value).strip()
