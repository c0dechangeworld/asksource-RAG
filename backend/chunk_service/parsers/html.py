"""HTML 解析器：用标准库 html.parser 抽结构块，不引入 bs4/markdownify。

以状态机在事件流上归一，优先关注 RAG 有用的块级结构：
- h1..h6 → HEADING(level)，并驱动标题栈拼 section_path（与 md/docx 一致）。
- p / 游离文本 → TEXT；li → LIST；pre → CODE。
- table → 结构化 rows（td/th 逐格），交 table_blocks_from_grid 分窗渲染 Markdown。
- 行内标签(b/a/span/…)不改缓冲归属，文本自然并入当前块；br 记作空格。
- script/style 整段跳过（噪声）。

编码由 read_text 兜住（路径优先、字节兜底）；page_* 恒 None（PaginationKind.NONE，HTML 无固定分页）。
"""
from __future__ import annotations

from html.parser import HTMLParser

from chunk_service.parsers._util import (
    join_path,
    push_heading,
    read_text,
    table_blocks_from_grid,
)
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    ParsedBlock,
    ParsedDocument,
)


class _BlockCollector(HTMLParser):
    _HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self, *, max_rows: int) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[ParsedBlock] = []
        self._stack: list[tuple[int, str]] = []
        self._max_rows = max(1, max_rows)
        self._skip = 0  # script/style 深度
        self._heading: int | None = None
        self._hbuf: list[str] = []
        self._in_pre = False
        self._prebuf: list[str] = []
        self._in_cell = False
        self._cellbuf: list[str] = []
        self._in_li = False
        self._libuf: list[str] = []
        self._para: list[str] = []
        self._rows: list[list[str]] | None = None
        self._row: list[str] | None = None

    # ---------- 输出辅助 ----------
    def _path(self) -> str | None:
        return join_path(self._stack)

    def _emit(self, kind: BlockKind, text: str, *, level: int | None = None) -> None:
        if text:
            self.blocks.append(
                ParsedBlock(kind=kind, text=text, section_path=self._path(), level=level)
            )

    def _flush_para(self) -> None:
        text = "".join(self._para).strip()
        self._para = []
        if text:
            self._emit(BlockKind.TEXT, text)

    def _append_active(self, s: str) -> None:
        """把文本/空白并入当前活动缓冲（优先级：pre>标题>单元格>列表>段落）。"""
        if self._in_pre:
            self._prebuf.append(s)
        elif self._heading is not None:
            self._hbuf.append(s)
        elif self._in_cell:
            self._cellbuf.append(s)
        elif self._in_li:
            self._libuf.append(s)
        else:
            self._para.append(s)

    # ---------- 事件 ----------
    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
            return
        if self._skip:
            return
        if tag in self._HEADINGS:
            self._flush_para()
            self._heading = int(tag[1])
            self._hbuf = []
        elif tag == "br":
            self._append_active(" ")
        elif tag == "pre":
            self._flush_para()
            self._in_pre = True
            self._prebuf = []
        elif tag == "li":
            self._flush_para()
            self._in_li = True
            self._libuf = []
        elif tag == "p":
            self._flush_para()
        elif tag == "table":
            self._flush_para()
            self._rows = []
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._in_cell = True
            self._cellbuf = []

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag in self._HEADINGS:
            text = "".join(self._hbuf).strip()
            self._heading = None
            if text:
                level = int(tag[1])
                push_heading(self._stack, level, text)
                self._emit(BlockKind.HEADING, text, level=level)
        elif tag == "pre":
            code = "".join(self._prebuf).strip("\n").strip()
            self._in_pre = False
            self._emit(BlockKind.CODE, code)
        elif tag == "li":
            text = "".join(self._libuf).strip()
            self._in_li = False
            self._emit(BlockKind.LIST, text)
        elif tag == "p":
            self._flush_para()
        elif tag in ("td", "th"):
            cell = "".join(self._cellbuf).strip()
            self._in_cell = False
            if self._row is not None:
                self._row.append(cell)
        elif tag == "tr":
            if self._row is not None and any(self._row) and self._rows is not None:
                self._rows.append(self._row)
            self._row = None
        elif tag == "table":
            if self._rows:
                self.blocks.extend(
                    table_blocks_from_grid(self._rows, max_rows=self._max_rows, section_path=self._path())
                )
            self._rows = None

    def handle_data(self, data):
        if self._skip or not data:
            return
        self._append_active(data)


class HtmlParser(DocumentParser):
    """html/htm → ParsedDocument。"""

    def __init__(self, *, max_table_rows: int = 100) -> None:
        self._max_rows = max(1, max_table_rows)

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        collector = _BlockCollector(max_rows=self._max_rows)
        collector.feed(await read_text(source))
        collector._flush_para()  # noqa: SLF001 - 收尾残留段落

        blocks = collector.blocks
        metadata = {"source": "html", "block_count": len(blocks)}
        return ParsedDocument(blocks=blocks, metadata=metadata)
