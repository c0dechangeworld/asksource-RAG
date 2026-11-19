"""JSON 解析器：结构化数据 → blocks。

JSON 没有统一的"文档"形态，按顶层类型分策略：
- 记录数组（list[dict]，最常见于导出/接口数据）：键并集为表头 → 走表格分窗（同 csv/xlsx）。
- 其它（对象/标量/混合数组）：pretty-print 成缩进 JSON，产出一个 CODE 块。
  超长 CODE 交给切分器的定长回退切片，解析器不强行拆结构。

单元格值字符串化：嵌套 dict/list 用 json.dumps，float 去 .0，null→空串。
section_path/page_* 均 None。异常（非法 JSON）交编排层置 failed。
"""
from __future__ import annotations

import json
from typing import Any

from chunk_service.parsers._util import read_text, table_blocks_from_grid
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)


class JsonParser(DocumentParser):
    """json → ParsedDocument。"""

    def __init__(self, *, max_table_rows: int = 100) -> None:
        self._max_rows = max(1, max_table_rows)

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        data = json.loads(await read_text(source))

        if _is_record_array(data):
            blocks = self._records_to_blocks(data)
            shape = "records"
        else:
            pretty = json.dumps(data, ensure_ascii=False, indent=2)
            blocks = [ParsedBlock(kind=BlockKind.CODE, text=pretty)]
            shape = "value"

        metadata = {"source": "json", "block_count": len(blocks), "shape": shape}
        return ParsedDocument(blocks=blocks, metadata=metadata)

    def _records_to_blocks(self, records: list[dict]) -> list[ParsedBlock]:
        columns: list[str] = []
        for rec in records:  # 保序收集键并集，缺列留空
            for key in rec:
                if key not in columns:
                    columns.append(key)
        grid = [columns, *[[cell(rec.get(col)) for col in columns] for rec in records]]
        return table_blocks_from_grid(grid, max_rows=self._max_rows)


def _is_record_array(data: Any) -> bool:
    return isinstance(data, list) and bool(data) and all(isinstance(x, dict) for x in data)


def cell(value: Any) -> str:
    """JSON 值 → 单元格字符串。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)
