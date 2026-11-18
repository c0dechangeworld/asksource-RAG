"""解析器共用工具：文本解码、表格网格渲染与分窗、标题规范化、标题栈拼路径。

多种格式在这些原语上是一致的（Markdown 表渲染、大表分窗、由标题层级拼 section_path），
集中在此避免各解析器重复实现。ParsedBlock/BlockKind 从 services 的 DTO 引入。
"""
from __future__ import annotations

import re

from app.services.document_processor import BlockKind, ParsedBlock

# 依次尝试的编码；latin-1 永不失败，作最终兜底（虽可能乱码但不抛）。
_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1")

# section_path 层级分隔符：解析层用 join_path 把标题栈拼成路径，切分层按首段判章级边界——
# 两侧共用的格式约定，单一事实源（见 core/splitters/heading_aware._chapter_of）。
PATH_SEP = " > "


def decode_text(raw: bytes) -> str:
    """尽力解码文本字节：BOM/UTF-8/中文编码链，最后 latin-1 兜底不抛。"""
    for enc in _ENCODINGS:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", errors="replace")  # pragma: no cover - latin-1 不失败


def to_markdown_table(rows: list[list[str]]) -> str:
    """网格 → GitHub Markdown 表；单元格内 | 转义、换行折为空格。空表返回空串。

    入参约定为字符串网格（各解析器在调用前把原生单元格值转成 str）。
    """
    if not rows:
        return ""
    ncol = max(len(r) for r in rows)

    def render(row: list[str]) -> str:
        cells = list(row) + [""] * (ncol - len(row))
        return "| " + " | ".join(c.replace("|", "\\|").replace("\n", " ") for c in cells) + " |"

    lines = [render(rows[0]), "| " + " | ".join("---" for _ in range(ncol)) + " |"]
    lines.extend(render(r) for r in rows[1:])
    return "\n".join(lines)


def table_blocks_from_grid(
    grid: list[list[str]],
    *,
    max_rows: int,
    section_path: str | None = None,
) -> list[ParsedBlock]:
    """把字符串网格切成一组 TABLE 块：首行为表头，数据行按 max_rows 分窗、表头随行重复。

    这样每张 Markdown 表自足（含表头），避免"整表当单个原子块 → 切分器宁超不拆 → 巨型 chunk"。
    空网格返回 []；仅有表头时产出一张退化表（不丢内容）。csv/tsv/xlsx/json(记录数组) 共用。
    """
    if not grid:
        return []
    header = grid[0]
    data_rows = grid[1:]
    blocks: list[ParsedBlock] = []
    windows = [data_rows[i : i + max(1, max_rows)] for i in range(0, len(data_rows), max(1, max_rows))]
    if not windows:  # 只有表头
        windows = [[]]
    for window in windows:
        block_rows = [header, *window]
        blocks.append(
            ParsedBlock(
                kind=BlockKind.TABLE,
                text=to_markdown_table(block_rows),
                rows=block_rows,
                section_path=section_path,
            )
        )
    return blocks


def push_heading(stack: list[tuple[int, str]], level: int, text: str) -> None:
    """维护标题栈：弹出 >=level 的旧节点再压入当前，保证路径反映层级（md/html 复用）。"""
    while stack and stack[-1][0] >= level:
        stack.pop()
    stack.append((level, text))


def join_path(stack: list[tuple[int, str]]) -> str | None:
    return PATH_SEP.join(text for _, text in stack) or None


# 成对加粗标记：源文档常把标题写成 `#### **2.2** 编号列表`，星号会原样进标题栈并
# 被 join_path 拼进 section_path——而 section_path 还会上 chunk 正文首行（prepend）与
# 面包屑行，等于把排版噪声写进嵌入文本。故在入栈前剥成对 **。
_BOLD_PAIR = re.compile(r"\*\*(.+?)\*\*")


def clean_heading_text(text: str) -> str:
    """标题文本规范化：剥成对 `**` 加粗标记 + 折叠多余空格（md 行解析单一出口）。

    只碰成对 `**`：单个 `*`（斜体、乘号 a*b）与 `__`（可能是 `__init__` 标识符）
    一律不动——宁留噪声也不吃掉真字符。`***x***` 这类嵌套情形剥外层后剩 `*x*`，
    归入“单星不动”一类。正文（段落/列表/表单元格）不走本函数，行内标记照旧原样保留。
    """
    stripped = _BOLD_PAIR.sub(r"\1", text)
    return re.sub(r" {2,}", " ", stripped).strip()


__all__ = [
    "PATH_SEP",
    "decode_text",
    "to_markdown_table",
    "table_blocks_from_grid",
    "push_heading",
    "join_path",
    "clean_heading_text",
]
