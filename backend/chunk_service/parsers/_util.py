"""解析器共用工具：文本加载（字节/文件两条路）、表网格渲染与分窗、标题规范化、标题栈拼路径。

多种格式在这些原语上是一致的（Markdown 表渲染、大表分窗、由标题层级拼 section_path），
集中在此避免各解析器重复实现。ParsedBlock/BlockKind 从 common/core/ingest_contract 的 DTO 引入。
"""
from __future__ import annotations

import io
import re
from typing import IO, TYPE_CHECKING

from starlette.concurrency import run_in_threadpool

from common.core.ingest_contract import BlockKind, ParsedBlock

if TYPE_CHECKING:
    from common.core.ingest_contract import DocumentSource

# 依次尝试的编码；latin-1 永不失败，作最终兜底（虽可能乱码但不抛）。
_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1")

# section_path 层级分隔符：解析层用 join_path 把标题栈拼成路径，切分层按首段判章级边界——
# 两侧共用的格式约定，单一事实源（见 chunk_service/splitters/heading_aware._chapter_of）。
PATH_SEP = " > "


def decode_text(raw: bytes) -> str:
    """尽力解码文本字节：BOM/UTF-8/中文编码链，最后 latin-1 兜底不抛。"""
    for enc in _ENCODINGS:
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("latin-1", errors="replace")  # pragma: no cover - latin-1 不失败


# 编码嗅探窗口：取够大一块，把“窗口末尾正好切在半个多字节字符上”的干扰压到末尾几个字节以内
_SNIFF_BYTES = 64 * 1024


def _sniff_encoding(head: bytes) -> str | None:
    """由文件开头若干字节判编码（与 decode_text 同一优先级链）；判不出返回 None。

    只在窗口被读满时（文件比窗口长，末尾可能正好切在半个多字节字符上）才允许回删末尾
    至多 4 字节重试；不做这一步，大的 UTF-8 中文文件会被一路误判到 latin-1（乱码）。
    拿到的是整个文件时**严格解码**：那时没有“截断”可怪，缺字节就是坏字节。
    latin-1 不参与嗅探：它永不失败，“能解开”不构成任何信息，留给调用方兜底链。
    """
    max_cut = 4 if len(head) >= _SNIFF_BYTES else 0
    for enc in _ENCODINGS:
        if enc == "latin-1":
            break
        for cut in range(max_cut + 1):
            if len(head) <= cut:  # 不剥空：空字节串对任何编码都“解开”，会误判
                break
            probe = head[: len(head) - cut] if cut else head
            try:
                probe.decode(enc)
                return enc
            except (UnicodeDecodeError, LookupError):
                continue
    return None


def _read_text_file(path: str) -> str | None:
    """路径分支的同步本体（在线程池里跑）：嗅一段定编码 → 按该编码整读为 str。

    省的就是中间那份字节：旧链是 read_bytes 先聚出整份 bytes、decode 再产一份 str，
    两者同时存活；这里只留 str 一份。返回 None 即“本分支读不出”，调用方退回字节链：
    嗅不出编码、或前 64KB 干净而后段有坏字节（整读撞上 UnicodeDecodeError）都走这条路，
    保持 decode_text “宁乱码不抛”的旧语义，不为省内存新增一种失败。
    """
    with open(path, "rb") as f:
        head = f.read(_SNIFF_BYTES)
    enc = _sniff_encoding(head)
    if enc is None:
        return None
    try:
        with open(path, encoding=enc) as f:
            return f.read()
    except UnicodeDecodeError:
        return None


async def read_text(source: "DocumentSource") -> str:
    """文本类加载统一出口：有本地形态就嗅编码直读 str，否则退回整份字节的 decode_text。

    与二进制类走 resolve()（拿路径喂库）是对称的两条路：文本库没有“按路径增量”可用，
    能省的是**多余副本**而非“不读入”——解码后的 str 本来就要全量住进内存。
    嗅探失败（坏文件/混编）时退回旧链，不为省内存改变行为。
    """
    path = await source.local_path()
    if path is not None:
        text = await run_in_threadpool(_read_text_file, path)
        if text is not None:
            return text
    return decode_text(await source.read_bytes())


def as_library_arg(target: str | bytes) -> str | IO[bytes]:
    """DocumentSource.resolve() 结果 → 喂库入参：路径原样交出，字节包成 BytesIO。

    python-docx / python-pptx / openpyxl 只收“路径字符串或文件对象”（不收裸 bytes），
    所以不能把 resolve() 返回值直接递过去。保留字节分支不是为了省内存，而是为了
    source 只有 raw（无本地形态）时旧行为不变；拿到路径时库自己开文件增量读
    zip 条目，整份文件字节不常驻——这正是本段改造的全部收益所在。
    """
    return io.BytesIO(target) if isinstance(target, bytes) else target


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
    "read_text",
    "as_library_arg",
    "to_markdown_table",
    "table_blocks_from_grid",
    "push_heading",
    "join_path",
    "clean_heading_text",
]
