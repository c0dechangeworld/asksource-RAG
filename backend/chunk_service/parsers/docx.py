"""DOCX 解析器：用 python-docx 按文档顺序读取正文，归一成 ParsedBlock 序列。

设计取向（与"统一转 Markdown/块 + 溯源"路线一致）：
- 归一化：标题层级 / 段落 / 列表 / 表格 → 统一的有序 blocks，切分器无需认识 docx 细节。
- 溯源：由标题(H1..Hn)栈拼出 section_path；page_start/page_end 留 None——docx 无可靠页码，
  lastRenderedPageBreak 取决于 Word 渲染环境（python-docx 生成的文件不含），不可信。
  将来 pdf 等固定版式解析器才能给出真实物理页。
- 表格：保留结构化 rows，同时渲染 Markdown 表供展示/嵌入。
- 顺序：python-docx 的 doc.paragraphs 与 doc.tables 各自成列表会打乱交错顺序，故直接遍历
  body 的 XML 子元素(w:p / w:tbl)按原始顺序分派。

阻塞性：python-docx 解析为同步；当前在作业协程内直接调用。若后续 pdf/大文件解析变重，
再迁 run_in_threadpool（与 file_store、vector_store 的阻塞 IO 处理一致）。
"""
from __future__ import annotations

import re

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from chunk_service.parsers._util import PATH_SEP, as_library_arg
from chunk_service.parsers._util import to_markdown_table as _to_markdown_table
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)

# 标题样式名：兼容英文 Word("Heading 1") 与中文 Word("标题 1")；level 取阿拉伯数字。
_HEADING_RE = re.compile(r"^\s*(?:heading|标题)\s*([1-9])", re.IGNORECASE)


class DocxParser(DocumentParser):
    """docx → ParsedDocument。依赖 python-docx；损坏文件会抛异常交编排层置 failed。"""

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        # 递路径而非字节：python-docx 自己开 zip 按需解条目，整份文件不常驻内存
        doc = Document(as_library_arg(await source.resolve()))
    
        blocks: list[ParsedBlock] = []
        stack: list[tuple[int, str]] = []  # 标题栈：(level, text)，用于拼 section_path
    
        for item in _iter_body(doc):
            if isinstance(item, Paragraph):
                text = item.text.strip()
                if text:
                    style = item.style.name if item.style is not None else ""
                    level = _heading_level(style)
                    if level is not None:
                        _push_heading(stack, level, text)
                        blocks.append(
                            ParsedBlock(
                                kind=BlockKind.HEADING,
                                text=text,
                                level=level,
                                section_path=_join(stack),
                            )
                        )
                    else:
                        kind = BlockKind.LIST if _is_list(style) else BlockKind.TEXT
                        blocks.append(
                            ParsedBlock(
                                kind=kind,
                                text=text,
                                section_path=_join(stack),
                            )
                        )
            elif isinstance(item, Table):
                rows = [[cell.text.strip() for cell in row.cells] for row in item.rows]
                blocks.append(
                    ParsedBlock(
                        kind=BlockKind.TABLE,
                        text=_to_markdown_table(rows),
                        rows=rows,
                        section_path=_join(stack),
                    )
                )
    
        metadata = {"source": "docx", "block_count": len(blocks)}
        title = (doc.core_properties.title or "").strip()
        if title:
            metadata["title"] = title
        return ParsedDocument(blocks=blocks, metadata=metadata)


# ==================== 内部工具 ====================
def _iter_body(doc: Document):
    """按 body 原始顺序产出 Paragraph / Table，避免 paragraphs/tables 分列导致的乱序。"""
    body = doc.element.body
    for child in body.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, doc)
        elif child.tag == qn("w:tbl"):
            yield Table(child, doc)



def _heading_level(style_name: str) -> int | None:
    """样式名 → 标题层级；文档主标题(Title/文档标题)记作 1 级。"""
    match = _HEADING_RE.match(style_name or "")
    if match:
        return int(match.group(1))
    if (style_name or "").strip().lower() in ("title", "文档标题"):
        return 1
    return None


def _is_list(style_name: str) -> bool:
    """列表段落识别：英文 List Bullet/List Number 等。"""
    return (style_name or "").lower().startswith("list")


def _push_heading(stack: list[tuple[int, str]], level: int, text: str) -> None:
    """维护标题栈：弹出 >=level 的旧节点，压入当前，保证路径反映层级。"""
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, text))


def _join(stack: list[tuple[int, str]]) -> str | None:
    return PATH_SEP.join(text for _, text in stack) or None
