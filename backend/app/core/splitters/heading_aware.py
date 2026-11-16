"""标题感知切分器：消费 ParsedDocument.blocks，产出 ChunkDraft 序列。

策略（标题分段 + 表格整块不拆 + 定长回退）：
1. 标题分段：解析阶段已把标题栈拼成每块的 section_path，这里以“块路径变化即结块”实现分段，
   无需重新解析 Markdown 标题层级；chunk 正文前置该路径作为上下文，使标题文本进入嵌入。
2. 表格整块不拆：TABLE 是不可分割原子——预算塞不下就先结块，再让表格独占一个 chunk
   （哪怕单表超预算也整体成块，宁超不拆，避免裂开表头/数据行）。
3. 定长回退：单个 TEXT/LIST/CODE 超 chunk_size 时按字符切片，相邻片重叠 chunk_overlap。

约定：纯函数、无 IO、无格式分支（只认 BlockKind 与 section_path）；chunk_index 全文档连续；
页码对每块 page_start/page_end 做 min/max 聚合透传（docx 恒 None，pdf 等固定版式才有值）。
token_count 为粗略估算（CJK 逐字 + 其余按长度折半），编排层拿到 Embedding API 的真实 usage 后可覆盖。
"""
from __future__ import annotations

from dataclasses import dataclass

from app.services.document_processor import (
    BlockKind,
    ChunkDraft,
    ParsedDocument,
    TextSplitter,
)


@dataclass(slots=True)
class _Piece:
    """chunk 累加器里的一个文本片段，携带其页号范围以便聚合透传。"""

    text: str
    page_start: int | None = None
    page_end: int | None = None


class HeadingAwareSplitter(TextSplitter):
    """按标题分段、表格不拆、超长定回退的切分器。"""

    def __init__(self, *, prepend_section_path: bool = True) -> None:
        # 是否把 section_path 前置进 content（给嵌入补上下文）；路径本身也单独存列，二者不冲突。
        self._prepend = prepend_section_path

    def split(
        self,
        doc: ParsedDocument,
        *,
        chunk_size: int,
        chunk_overlap: int,
    ) -> list[ChunkDraft]:
        if chunk_size <= 0:
            raise ValueError(f"chunk_size 必须为正整数，收到 {chunk_size}")
        # 重叠必须小于一个 chunk 的预算，否则窗口无法推进；越界即收敛到 size-1
        chunk_overlap = max(0, min(chunk_overlap, chunk_size - 1))

        # 先把 blocks 归约成 (section_path, 片段列表) 的原始 chunk；正文/长度/页码在成稿时统一算
        raw: list[tuple[str | None, list[_Piece]]] = []
        buf: list[_Piece] = []
        buf_len = 0
        cur_path: str | None = None

        def flush() -> None:
            nonlocal buf, buf_len
            if buf:
                raw.append((cur_path, buf))
                buf, buf_len = [], 0

        def add(piece: _Piece) -> None:
            nonlocal buf_len
            buf_len += len(piece.text) + (2 if buf else 0)  # 2="\n\n" 连接开销
            buf.append(piece)

        for block in doc.blocks:
            # HEADING 只作分段上下文（已落在各块 section_path），不单独成块；空文本跳过
            if block.kind is BlockKind.HEADING or not block.text:
                continue

            # 路径变化 → 上一段先结块（标题分段的核心边界）
            if buf and cur_path != block.section_path:
                flush()
            cur_path = block.section_path
            piece = _Piece(block.text, block.page_start, block.page_end)

            if block.kind is BlockKind.TABLE:
                if len(piece.text) > chunk_size:
                    # 超大表格：整体独占，不与任何内容混装
                    flush()
                    raw.append((cur_path, [piece]))
                else:
                    if buf and buf_len + 2 + len(piece.text) > chunk_size:
                        flush()
                    add(piece)
                continue

            # TEXT/LIST/CODE：单块超预算 → 定长回退切片（带重叠）
            if len(piece.text) > chunk_size:
                flush()
                for seg in _slice_with_overlap(piece.text, chunk_size, chunk_overlap):
                    raw.append((cur_path, [_Piece(seg, block.page_start, block.page_end)]))
                continue

            # 常规追加：塞不下先结块
            if buf and buf_len + 2 + len(piece.text) > chunk_size:
                flush()
            add(piece)

        flush()

        return [_to_draft(i, path, pieces, self._prepend) for i, (path, pieces) in enumerate(raw)]


# ==================== 内部工具 ====================
def _slice_with_overlap(text: str, size: int, overlap: int) -> list[str]:
    """按字符定长切片，相邻片重叠 overlap。size>0 由调用方保证。"""
    step = max(1, size - overlap)
    n = len(text)
    out: list[str] = []
    start = 0
    while start < n:
        out.append(text[start : start + size])
        start += step
    return out


def _to_draft(
    index: int, path: str | None, pieces: list[_Piece], prepend: bool
) -> ChunkDraft:
    body = "\n\n".join(p.text for p in pieces if p.text)
    content = f"{path}\n{body}" if (prepend and path) else body
    starts = [p.page_start for p in pieces if p.page_start is not None]
    ends = [p.page_end for p in pieces if p.page_end is not None]
    return ChunkDraft(
        chunk_index=index,
        content=content,
        char_count=len(content),
        token_count=_estimate_tokens(content),
        section_path=path,
        page_start=min(starts) if starts else None,
        page_end=max(ends) if ends else None,
    )


def _estimate_tokens(text: str) -> int:
    """粗略 token 估算（不引入重 tokenizer）：CJK 逐字计 1，其余按 4 字符折 1 token。

    真·token 数以 Embedding API 返回的 usage 为准，编排层可据此覆盖本估算值。
    """
    cjk = sum(1 for ch in text if _is_cjk(ch))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _is_cjk(ch: str) -> bool:
    cp = ord(ch)
    return (
        0x4E00 <= cp <= 0x9FFF  # CJK 统一表意文字
        or 0x3400 <= cp <= 0x4DBF  # 扩展 A
        or 0x3040 <= cp <= 0x30FF  # 日文平/片假名
        or 0xAC00 <= cp <= 0xD7AF  # 韩文音节
        or 0xF900 <= cp <= 0xFAFF  # CJK 兼容表意
    )
