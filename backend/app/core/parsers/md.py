"""Markdown 解析器：行级扫描归一成 blocks（不引入外部 md 库）。

覆盖 RAG 关心的结构，其余（引用块、脚注、行内强调）按段落纯文本吸收即可：
- ATX 标题 #..###### → HEADING(level=1..6)，并驱动标题栈拼出 section_path（与 docx 一致）。
- 围栏代码 ```lang ... ``` → CODE（保留内部换行）。
- GFM 管道表（含 |---| 分隔行）→ TABLE：结构化 rows + Markdown 序列化，分隔行丢弃。
- 无序/有序列表项 - * + / 1. → 每项一个 LIST 块。
- 其余连续非空行 → 段落 TEXT（软换行折成空格）。

page_* 恒 None（PaginationKind.NONE）：md 是流式文本，无分页概念。
"""
from __future__ import annotations

import re

from app.core.parsers._util import (
    decode_text,
    join_path,
    push_heading,
    to_markdown_table,
)
from app.services.document_processor import (
    BlockKind,
    DocumentParser,
    ParsedBlock,
    ParsedDocument,
)

_ATX = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SEP_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


class MarkdownParser(DocumentParser):
    """md/markdown → ParsedDocument。"""

    async def parse(self, *, file_type: str, raw: bytes) -> ParsedDocument:
        lines = decode_text(raw).splitlines()
        blocks: list[ParsedBlock] = []
        stack: list[tuple[int, str]] = []
        i, n = 0, len(lines)

        def emit(kind: BlockKind, text: str, *, rows: list[list[str]] | None = None, level: int | None = None) -> None:
            blocks.append(
                ParsedBlock(
                    kind=kind,
                    text=text,
                    section_path=join_path(stack),
                    page_start=None,
                    page_end=None,
                    level=level,
                    rows=rows,
                )
            )

        while i < n:
            line = lines[i]
            stripped = line.strip()

            if not stripped:
                i += 1
                continue

            # 围栏代码
            if _FENCE.match(stripped):
                fence = stripped[0:3]
                i += 1
                body: list[str] = []
                while i < n and not lines[i].strip().startswith(fence):
                    body.append(lines[i])
                    i += 1
                i += 1  # 跳过闭合围栏
                code = "\n".join(body).strip("\n")
                if code:
                    emit(BlockKind.CODE, code)
                continue

            # ATX 标题
            m = _ATX.match(line)
            if m:
                level = len(m.group(1))
                text = m.group(2).strip()
                if text:
                    push_heading(stack, level, text)
                    emit(BlockKind.HEADING, text, level=level)
                i += 1
                continue

            # 表格：当前行含 | 且下一行是分隔行
            if "|" in line and i + 1 < n and _SEP_ROW.match(lines[i + 1]):
                rows, i = self._read_table(lines, i)
                if rows:
                    emit(BlockKind.TABLE, to_markdown_table(rows), rows=rows)
                continue

            # 列表项
            mb = _BULLET.match(line)
            mo = _ORDERED.match(line) if mb is None else None
            if mb or mo:
                item = (mb or mo).group(1).strip()  # type: ignore[union-attr]
                if item:
                    emit(BlockKind.LIST, item)
                i += 1
                continue

            # 普通段落：吃到下一个空行/结构行为止
            para: list[str] = []
            while i < n:
                cur = lines[i]
                if not cur.strip():
                    break
                if _ATX.match(cur) or _FENCE.match(cur.strip()) or _BULLET.match(cur) or _ORDERED.match(cur):
                    break
                if "|" in cur and i + 1 < n and _SEP_ROW.match(lines[i + 1]):
                    break
                para.append(cur.strip())
                i += 1
            text = " ".join(p for p in para if p).strip()
            if text:
                emit(BlockKind.TEXT, text)

        metadata = {"source": "md", "block_count": len(blocks)}
        return ParsedDocument(blocks=blocks, metadata=metadata)

    @staticmethod
    def _read_table(lines: list[str], start: int) -> tuple[list[list[str]], int]:
        """从 start 读连续含 | 的行；第二行(分隔行)丢弃。返回 (rows, 下一行下标)。"""
        rows: list[list[str]] = []
        i = start
        while i < len(lines) and "|" in lines[i]:
            if _SEP_ROW.match(lines[i]):
                i += 1
                continue
            rows.append(_split_row(lines[i]))
            i += 1
        return rows, i


def _split_row(line: str) -> list[str]:
    """管道行 → 单元格列表：去首尾竖线、逐格 strip。"""
    parts = line.strip().strip("|").split("|")
    return [p.strip() for p in parts]
