"""PPTX 解析器：用 python-pptx 按幻灯片顺序读取，归一成 ParsedBlock 序列。

与 docx 解析器共享"归一成 Markdown 块 + 溯源"的路线，但有格式特有的取舍：
- 分页：每页幻灯片是一个天然的展示单元，page_start=page_end=slide 序号(1-based)。
  与 docx 的"无可靠页"不同，这是**有意义的真实分页**（演示文稿的页就是 slide）；
  PaginationKind.SLIDE 标注此语义，引用侧据此渲染"第 N 页幻灯片"。
- 标题：slide.shapes.title 占位符 → HEADING(level=1)，并作为该 slide 所有块的 section_path。
  slide 之间彼此独立，不跨页维持标题栈（与 docx 的连续文档结构不同）。
- 正文：文本框逐段产出 TEXT；带项目符号(a:buChar/a:buAutoNum)的段落产出 LIST。
- 表格：GraphicFrame 表格 → 结构化 rows + Markdown 序列化（与 docx 表格同构）。
- 组合形状：GroupShape 递归展开到叶子形状（真实 PPT 常把文本/表格打包成组，不递归会静默漏内容）。
- 备注：speaker notes 非空时追加一个 TEXT 块，section_path 落在 "标题 > 备注"。

阻塞性：python-pptx 解析为同步；当前在作业协程内直接调用，重文件后续再迁 run_in_threadpool。
"""
from __future__ import annotations

from pptx import Presentation
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.oxml.ns import qn

from chunk_service.parsers._util import as_library_arg
from chunk_service.parsers._util import to_markdown_table as _to_markdown_table
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    PaginationKind,
    ParsedBlock,
    ParsedDocument,
)


class PptxParser(DocumentParser):
    """pptx → ParsedDocument。依赖 python-pptx；损坏文件抛异常交编排层置 failed。"""

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        # 递路径而非字节：python-pptx 自己开 zip、按需解 slide XML，整份文件字节不常驻
        prs = Presentation(as_library_arg(await source.resolve()))

        blocks: list[ParsedBlock] = []
        for slide_index, slide in enumerate(prs.slides, start=1):
            page = slide_index  # slide 即真实分页
            title_shape = slide.shapes.title  # 标题占位符（无则为 None）
            title_text = (title_shape.text or "").strip() if title_shape is not None else ""

            # 标题占位符 → HEADING，并作为本页 section_path
            if title_text:
                blocks.append(
                    ParsedBlock(
                        kind=BlockKind.HEADING,
                        text=title_text,
                        level=1,
                        section_path=title_text,
                        page_start=page,
                        page_end=page,
                    )
                )

            # 其余形状：递归展开组合形状后按版面顺序遍历
            for shape in _iter_leaf_shapes(slide.shapes):
                # 跳过标题占位符：slide.shapes 每次返回新包装对象，比 shape_id 才稳
                if title_shape is not None and shape.shape_id == title_shape.shape_id:
                    continue
                if shape.has_table:
                    rows = _table_rows(shape.table)
                    if rows:
                        blocks.append(
                            ParsedBlock(
                                kind=BlockKind.TABLE,
                                text=_to_markdown_table(rows),
                                rows=rows,
                                section_path=title_text or None,
                                page_start=page,
                                page_end=page,
                            )
                        )
                elif shape.has_text_frame:
                    for para in shape.text_frame.paragraphs:
                        text = (para.text or "").strip()
                        if not text:
                            continue
                        kind = BlockKind.LIST if _is_bulleted(para) else BlockKind.TEXT
                        blocks.append(
                            ParsedBlock(
                                kind=kind,
                                text=text,
                                section_path=title_text or None,
                                page_start=page,
                                page_end=page,
                            )
                        )

            # 演讲备注：作为额外上下文块（很多关键信息只在备注里）
            notes_text = _notes_text(slide)
            if notes_text:
                notes_path = f"{title_text} > 备注" if title_text else "备注"
                blocks.append(
                    ParsedBlock(
                        kind=BlockKind.TEXT,
                        text=notes_text,
                        section_path=notes_path,
                        page_start=page,
                        page_end=page,
                    )
                )

        metadata = {
            "source": "pptx",
            "block_count": len(blocks),
            "slide_count": len(prs.slides),
        }
        title = (prs.core_properties.title or "").strip()
        if title:
            metadata["title"] = title
        return ParsedDocument(blocks=blocks, pagination=PaginationKind.SLIDE, metadata=metadata)


# ==================== 内部工具 ====================
def _iter_leaf_shapes(shapes):
    """深度优先展开形状树：GroupShape 递归其子形状，其余（含表格/文本框）原样产出。

    跳过空组；不区分组内/组外，产出顺序近似版面/创建顺序。
    """
    for shape in shapes:
        if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
            yield from _iter_leaf_shapes(shape.shapes)
        else:
            yield shape


def _table_rows(table) -> list[list[str]]:
    """python-pptx 表格 → 字符串网格；逐单元格 strip。"""
    rows: list[list[str]] = []
    for row in table.rows:
        rows.append([(cell.text or "").strip() for cell in row.cells])
    return rows


def _is_bulleted(para) -> bool:
    """段落是否为项目符号列表：读 a:pPr 下的 buChar/buAutoNum，buNone 视为非列表。"""
    pPr = para._p.pPr  # noqa: SLF001 - 需下钻 XML 判类型，python-pptx 无高层 API
    if pPr is None:
        return False
    if pPr.find(qn("a:buNone")) is not None:
        return False
    return (
        pPr.find(qn("a:buChar")) is not None or pPr.find(qn("a:buAutoNum")) is not None
    )


def _notes_text(slide) -> str:
    """演讲者备注正文；无备注页返回空串。"""
    if not slide.has_notes_slide:
        return ""
    tf = slide.notes_slide.notes_text_frame
    return (tf.text or "").strip() if tf is not None else ""
