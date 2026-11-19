"""TXT 解析器：纯文本按空行切成段落块。

最轻量的归一：无结构标记可依据，只做"空行分段"。每个非空段落 → TEXT 块，
section_path/page_* 均 None（流式无层级、无分页）。若后续需要标题层级，应引导用户改用 md。
"""
from __future__ import annotations

import re

from chunk_service.parsers._util import read_text
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)

# 一个或多个空行（仅空白也算空行）作为段落分隔
_PARA_SPLIT = re.compile(r"\n[ \t]*\n+")


class TxtParser(DocumentParser):
    """txt → ParsedDocument。"""

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        text = await read_text(source)
        blocks: list[ParsedBlock] = []
        for para in _PARA_SPLIT.split(text):
            cleaned = para.strip()
            if cleaned:
                blocks.append(ParsedBlock(kind=BlockKind.TEXT, text=cleaned))

        metadata = {"source": "txt", "block_count": len(blocks)}
        return ParsedDocument(blocks=blocks, metadata=metadata)
