"""解析器共用工具：文本解码、表格网格渲染与分窗、标题栈拼路径。

多种格式在这些原语上是一致的（Markdown 表渲染、大表分窗、由标题层级拼 section_path），
集中在此避免各解析器重复实现。ParsedBlock/BlockKind 从 services 的 DTO 引入。
"""
from __future__ import annotations

from app.services.document_processor import BlockKind, ParsedBlock

# 依次尝试的编码；latin-1 永不失败，作最终兜底（虽可能乱码但不抛）。
_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1")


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
    return " > ".join(text for _, text in stack) or None


__all__ = [
    "decode_text",
    "to_markdown_table",
    "table_blocks_from_grid",
    "push_heading",
    "join_path",
]
