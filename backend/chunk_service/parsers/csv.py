"""CSV/TSV 解析器：用标准库 csv 读取，归一成表格块。

一个分隔符承载两种 file_type：source.file_type 进 parse()，据此选 ',' 或 '\t'
（csv 用 sniffing 兜底逗号，tsv 固定制表符）。表格是天然结构——整表按行分窗、
表头随行重复（与 xlsx/json 记录数组共用 table_blocks_from_grid），避免巨型原子 chunk。
section_path/page_* 均 None。损坏编码由 read_text 的字节兜底链兜住；解析异常交编排层置 failed。
"""
from __future__ import annotations

import csv
import io

from chunk_service.parsers._util import read_text, table_blocks_from_grid
from common.core.ingest_contract import DocumentParser, DocumentSource, ParsedDocument


class CsvParser(DocumentParser):
    """csv/tsv → ParsedDocument。"""

    def __init__(self, *, max_table_rows: int = 100) -> None:
        self._max_rows = max(1, max_table_rows)

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        text = await read_text(source)
        delimiter = "\t" if source.file_type == "tsv" else ","
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)

        grid: list[list[str]] = []
        for row in reader:
            cells = [c.strip() for c in row]
            if any(cells):  # 丢弃全空行
                grid.append(cells)

        blocks = table_blocks_from_grid(grid, max_rows=self._max_rows)
        metadata = {"source": source.file_type, "block_count": len(blocks)}
        return ParsedDocument(blocks=blocks, metadata=metadata)
