"""Markdown 解析器：行级扫描归一成 blocks（不引入外部 md 库）。

覆盖 RAG 关心的结构，其余（引用块、脚注、行内强调）按段落纯文本吸收即可：
- ATX 标题 #..###### → HEADING(level=1..6)，并驱动标题栈拼出 section_path（与 docx 一致）。
- 围栏代码 ```lang ... ``` → CODE（保留内部换行）。
- GFM 管道表（含 |---| 分隔行）→ TABLE：结构化 rows + Markdown 序列化，分隔行丢弃。
- 无序/有序列表项 - * + / 1. → 每项一个 LIST 块。
- 其余连续非空行 → 段落 TEXT（软换行折成空格）。

行解析核心抽为模块级 md_lines_to_blocks(lines, stack)：标题栈由调用方持有，
PdfParser 逐页调用并跨页延续同一 stack，从而在"每页独立 Markdown 片段"上还原全文标题层级。

page_* 恒 None（PaginationKind.NONE）：md 是流式文本，无分页概念（PDF 侧调用后回填页码）。
"""
from __future__ import annotations

import re

from chunk_service.parsers._util import (
    clean_heading_text,
    join_path,
    push_heading,
    read_text,
    to_markdown_table,
)
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)

_ATX = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_ORDERED = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_SEP_ROW = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$")


def md_lines_to_blocks(lines: list[str], stack: list[tuple[int, str]]) -> list[ParsedBlock]:
    """Markdown 行 → ParsedBlock 序列：行级状态机，全项目唯一的 md 归一出口。

    调用方不止 MarkdownParser 一家，三处复用同一契约：
    - md/markdown 文件解析（整篇一次）；
    - PdfParser 文字页：版面分析逐页 md，且按 ⑧ 位置还原的标记行**分段**调用——
      分段之间共享同一 stack，标题层级与 IMAGE 插入位才能同时成立；
    - PdfParser 扫描页：VisionExtractor 整页转写出的 markdown 走同一条路（共享栈），
      视觉产物与原生文本页在块流里不可区分；候选图转写则传一次性局部空栈——
      图内标题只描述图内部，不进文档标题树（见 pdf.py ⑦）。

    Args:
        lines: 已 splitlines 的 md 行（含空行，空行是段落/结构的分隔信号）。
        stack: 可变标题栈 [(level, text), ...]，由**调用方**持有并在多次调用间
            复用——这是跨页/跨片段延续标题层级的唯一机制；每块 emit 时取
            join_path(stack) 快照作 section_path，HEADING 块先压栈再 emit（其
            section_path 含自身，如 "第一章 > 1.1"）。

    Returns:
        新列表；规则：ATX → HEADING（同步压栈）；围栏 → CODE（保留内部换行，
        未闭合则吞到行尾不报错）；GFM 管道表 → TABLE（rows 与 markdown 文本双
        通道，分隔行丢弃）；列表项每项一块 LIST；其余连续非空行合并为段落 TEXT
        （软换行折空格）。正文里的行内强调/链接/<u> 等标记**原样保留**——归一是块级
        的事，不在这层做；例外是 HEADING：它驱动标题栈并拼成 section_path（元数据，
        还会上 chunk 正文首行与面包屑），故经 clean_heading_text 剥掉成对 ** 加粗。
        page_start/page_end 恒 None，由调用方回填（PDF 侧戳物理页码）。

    纯函数无 IO、同步 CPU；正则匹配顺序即优先级：围栏 > 标题 > 表 > 列表 > 段落。
    """
    blocks: list[ParsedBlock] = []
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
            # 标题是元数据不是散文：剥成对 ** 加粗标记后再入栈/入块，
            # 使 HEADING.text 与拼出的 section_path 一致（不带 `**2.2** 编号列表` 这类噪声）。
            text = clean_heading_text(m.group(2))
            if text:
                push_heading(stack, level, text)
                emit(BlockKind.HEADING, text, level=level)
            i += 1
            continue

        # 表格：当前行含 | 且下一行是分隔行
        if "|" in line and i + 1 < n and _SEP_ROW.match(lines[i + 1]):
            rows, i = _read_table(lines, i)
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

    return blocks


class MarkdownParser(DocumentParser):
    """md/markdown → ParsedDocument。"""

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        blocks = md_lines_to_blocks((await read_text(source)).splitlines(), stack=[])
        metadata = {"source": "md", "block_count": len(blocks)}
        return ParsedDocument(blocks=blocks, metadata=metadata)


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
