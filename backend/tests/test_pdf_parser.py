"""PDF 解析器单元测试：合成 PDF 覆盖文本页、扫描页、加密与损坏路径；真实上传范例做混合体检。

路线验证点：
- pymupdf4llm 版面推断 → HEADING 层级 + 跨页标题栈拼 section_path；
- 每块戳真实物理页码（page_start=page_end），pagination=PHYSICAL；
- 扫描页（无文字层含图片）→ VisionExtractor 注入则同路归一，未注入显式抛 ScannedPageError；
- 准扫描页（文字层薄+大居中图）→ 注入提取器后整页路由，未注入退回候选占位不炸止血路径；
- 混合页内容图分级漏斗：图注锚定 → OCR 文本进块 → 字数超阈才升级 VLM（行为表四行逐验）；
  未注入提取器落占位 IMAGE 块（小图过滤/重复 xref 装饰图跳过），注入后走裁剪 PNG 真提取；
- 中间产物生命周期：无提取器时扫描页只记页号不渲染整页 PNG；整页/裁剪图消费即删，
  驻留不随页数·候选数累积；
- 加密/损坏显式 ValueError（编排层兜 failed）。

运行（在 backend 目录）：
    python -m pytest tests/test_pdf_parser.py -v
    python -m pytest tests/test_pdf_parser.py -v -m "not slow"   # 跳过真实大文件范例
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pymupdf
import pytest

from chunk_service.parsers.pdf import PdfParser, is_scanned_pdf
from common.core.ingest_contract import (
    BlockKind,
    DocumentSource,
    OcrEngine,
    PaginationKind,
    ParsedDocument,
    ScannedPageError,
    VisionExtractor,
)


def _parse(parser: PdfParser, raw: bytes) -> ParsedDocument:
    return asyncio.run(parser.parse(source=DocumentSource(file_type="pdf", raw=raw)))


def _text_pdf() -> bytes:
    """两页文本 PDF：大字号标题 + 正文（pymupdf4llm 按字号推断标题层级）。"""
    doc = pymupdf.open()
    p1 = doc.new_page()
    p1.insert_text((72, 100), "Chapter One", fontsize=20)
    p1.insert_text((72, 140), "Body of chapter one.", fontsize=11)
    p2 = doc.new_page()
    p2.insert_text((72, 100), "1.1 Section", fontsize=15)
    p2.insert_text((72, 140), "Section body text.", fontsize=11)
    raw = doc.tobytes()
    doc.close()
    return raw


def _image_page(doc: "pymupdf.Document") -> None:
    """追加一页"扫描件"：无文字层、整页挂一张图片。"""
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(255)
    page.insert_image(pymupdf.Rect(20, 20, 500, 700), pixmap=pix)


def _scan_pdf(with_text_page: bool = False) -> bytes:
    doc = pymupdf.open()
    if with_text_page:
        p = doc.new_page()
        p.insert_text((72, 100), "Chapter One", fontsize=20)
        p.insert_text((72, 140), "Body of chapter one.", fontsize=11)
    _image_page(doc)
    raw = doc.tobytes()
    doc.close()
    return raw


def _full_image_page(doc: "pymupdf.Document", *, text: str = "") -> None:
    """整页被一张图铺满（覆盖率≈100%）；text 可选叠加少量文字（如页码）。"""
    page = doc.new_page()
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(255)
    # keep_proportion=False：否则横图入竖页会等比缩小，实际 bbox 达不到满幅
    page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
    if text:
        page.insert_text((72, 100), text, fontsize=11)


def _rich_text_page(doc: "pymupdf.Document", tag: str, *, image: bool = False) -> None:
    """真实文字层页（>50 字）；image=True 时额外叠一张整页图（模拟“整页图表+正文”）。"""
    page = doc.new_page()
    if image:
        pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
        pix.clear_with(255)
        page.insert_image(page.rect, pixmap=pix, keep_proportion=False)
    page.insert_text(
        (72, 100),
        f"{tag}: this page carries a real text layer with plenty of body content.",
        fontsize=11,
    )


class _StubExtractor(VisionExtractor):
    """记录调用的假视觉提取器：固定返回一段带标题的 Markdown。"""

    def __init__(self, md: str = "# Scanned Chapter\n\nScanned body text.") -> None:
        self._md = md
        self.calls: list[tuple[int, int]] = []  # (page_no, png 字节数)

    async def extract_markdown(self, *, png: bytes, page_no: int) -> str:
        self.calls.append((page_no, len(png)))
        return self._md


# ==================== 文本页 ====================
def test_text_pdf_headings_pages_and_pagination():
    doc = _parse(PdfParser(), _text_pdf())
    assert doc.pagination is PaginationKind.PHYSICAL

    headings = [b for b in doc.blocks if b.kind is BlockKind.HEADING]
    by_text = {b.text: b for b in headings}
    assert "Chapter One" in by_text and "1.1 Section" in by_text
    assert by_text["Chapter One"].level == 1  # fontsize 20 → h1
    assert by_text["1.1 Section"].level == 2  # fontsize 15 → h2
    assert by_text["Chapter One"].page_start == 1
    assert by_text["1.1 Section"].page_start == 2

    texts = {b.text: b for b in doc.blocks if b.kind is BlockKind.TEXT}
    ch1 = texts["Body of chapter one."]
    assert ch1.section_path == "Chapter One"
    assert (ch1.page_start, ch1.page_end) == (1, 1)
    sec = texts["Section body text."]
    # 跨页延续的标题栈：第 2 页的小节挂在第 1 页的章之下
    assert sec.section_path == "Chapter One > 1.1 Section"
    assert (sec.page_start, sec.page_end) == (2, 2)

    assert doc.metadata["page_count"] == 2
    assert doc.metadata["scanned_pages"] == 0


# ==================== 扫描页 ====================
def test_scan_page_without_extractor_raises():
    with pytest.raises(ScannedPageError, match="扫描件"):
        _parse(PdfParser(), _scan_pdf())


def test_scan_page_with_extractor_flows_through_md_path():
    stub = _StubExtractor()
    doc = _parse(PdfParser(scan_extractor=stub), _scan_pdf(with_text_page=True))

    assert stub.calls and stub.calls[0][0] == 2  # 第 2 页触发提取
    assert stub.calls[0][1] > 0  # 确实渲染了 PNG

    texts = {b.text: b for b in doc.blocks if b.kind is BlockKind.TEXT}
    scanned = texts["Scanned body text."]
    assert scanned.section_path == "Scanned Chapter"  # 提取出的标题进了共享栈
    assert (scanned.page_start, scanned.page_end) == (2, 2)
    assert doc.metadata["scanned_pages"] == 1


def test_blank_page_without_image_is_skipped_not_error():
    doc_obj = pymupdf.open()
    p = doc_obj.new_page()
    p.insert_text((72, 100), "Only page", fontsize=20)
    doc_obj.new_page()  # 纯空白：无文字无图片 → 跳过不报错
    raw = doc_obj.tobytes()
    doc_obj.close()

    doc = _parse(PdfParser(), raw)
    assert doc.metadata["page_count"] == 2
    assert [b.page_start for b in doc.blocks] == [1]


# ==================== 中间产物生命周期（无人消费不渲染、消费即删） ====================
def test_scanned_pages_are_not_rendered_without_extractor():
    """止血装配（不注提取器）下扫描页只记页号：整页 PNG 一字节都不该驻留。

    旧行为是先烧渲染再在 parse 里抛错——那笔字节没有任何消费者（生产不注提取器）。
    本条钉住新契约；抛错本身由 test_scan_page_without_extractor_raises 守住。
    """
    from chunk_service.parsers.pdf import _extract

    res = _extract(_scan_pdf(with_text_page=True), scan_dpi=200, with_extractor=False)

    assert res["routed"] == {2}  # 判据仍在（parse 靠它抛 ScannedPageError）
    assert not res["pngs"]  # 但字节没渲染


def test_scanned_pages_are_rendered_when_extractor_present():
    """有消费者时才渲染：注入提取器后整页 PNG 照旧产出（行为不变）。"""
    from chunk_service.parsers.pdf import _extract

    res = _extract(_scan_pdf(with_text_page=True), scan_dpi=200, with_extractor=True)

    assert set(res["pngs"]) == {2}
    assert res["pngs"][2][:4] == b"\x89PNG"


def _spy_extract(monkeypatch, captured: dict):
    """包一层真 _extract：记下返回时的 res 对象与其当时的字节量。"""
    from chunk_service.parsers import pdf as pdf_mod

    real = pdf_mod._extract

    def spy(target, **kwargs):
        res = real(target, **kwargs)
        captured["res"] = res
        captured["pngs_at_return"] = {k: len(v) for k, v in res["pngs"].items()}
        captured["clips_at_return"] = {k: len(v) for k, v in res["clips"].items()}
        return res

    monkeypatch.setattr(pdf_mod, "_extract", spy)


def test_parse_frees_full_page_pngs_as_consumed(monkeypatch):
    """整页路由图逐页交出去就删：parse 结束后 res["pngs"] 应为空。"""
    seen: dict = {}
    _spy_extract(monkeypatch, seen)
    stub = _StubExtractor()

    _parse(PdfParser(scan_extractor=stub), _scan_pdf(with_text_page=True))

    assert set(seen["pngs_at_return"]) == {2} and seen["pngs_at_return"][2] > 0  # 先真渲染过
    assert stub.calls and stub.calls[0][1] > 0
    assert not seen["res"]["pngs"]  # 消费完不留


def test_parse_pops_clip_after_each_candidate(monkeypatch):
    """裁剪图按 cid 取出即弃：候选全过完 OCR 后 res["clips"] 应为空。

    这是本项改造的主收益：旧链把整篇候选的 PNG 全部关在 dict 里跟到全书结束，
    而每 cid 在 pairs/tail 里恰好消费一次，完全不必那样驻留。
    """
    seen: dict = {}
    _spy_extract(monkeypatch, seen)
    ocr = _StubOcr("two words")

    _parse(PdfParser(ocr_engine=ocr), _one_image_pdf())

    assert ocr.calls == 1
    # 先真渲染过才有“之后被释放”可证（不注 OCR 的止血路径本就不渲染裁剪图）
    assert seen["clips_at_return"] and all(v > 0 for v in seen["clips_at_return"].values())
    assert not seen["res"]["clips"]


# ==================== 混合页内容图（占位止血 + OCR/VLM 分级漏斗） ====================
def _big_image_on_text_page(
    doc: "pymupdf.Document", *, xref: int | None = None, text: str | None = None
) -> int:
    """文字层页叠一张达阈大图（≈42% 页面积、水平居中），返回图片 xref。

    text 可控制文字层厚度：默认长句（≥50 字，走候选路由）；传短串则成准扫描页候选。
    """
    page = doc.new_page()
    page.insert_text(
        (72, 90),
        text or "Mixed page: this page has both a real text layer and an inline figure.",
        fontsize=11,
    )
    if xref is None:
        pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
        pix.clear_with(200)
        # keep_proportion=False：否则横 pixmap 入竖 rect 等比缩小，实际 bbox 只有 24% 不达整页路由阈
        return page.insert_image(
            pymupdf.Rect(72, 150, 523, 620), pixmap=pix, keep_proportion=False
        )
    page.insert_image(pymupdf.Rect(72, 150, 523, 620), xref=xref)
    return xref


def test_mixed_page_image_placeholder_without_extractor():
    doc_obj = pymupdf.open()
    _big_image_on_text_page(doc_obj)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    imgs = [b for b in parsed.blocks if b.kind is BlockKind.IMAGE]
    assert len(imgs) == 1
    assert imgs[0].text.startswith("【图示】") and "待视觉提取" in imgs[0].text
    assert (imgs[0].page_start, imgs[0].page_end) == (1, 1)
    m = parsed.metadata
    assert m["inline_images"] == m["inline_image_placeholders"] == 1
    assert m["inline_images_extracted"] == 0


def test_mixed_page_small_image_dropped_without_placeholder():
    """50x50pt 小图（面积比与最短边双不达阈）→ 不占位，免污染 chunk。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text(
        (72, 90),
        "Text page with a tiny decorative mark.",
        fontsize=11,
    )
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 20, 20))
    pix.clear_with(255)
    page.insert_image(pymupdf.Rect(72, 150, 122, 200), pixmap=pix)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    assert parsed.metadata["inline_images"] == 0
    assert not [b for b in parsed.blocks if b.kind is BlockKind.IMAGE]


def test_repeated_xref_images_skipped_as_decorative():
    """同一 xref 跨 3 页且位置全同（>2）判为页眉/logo：整体跳过并计数，首页也不占位。"""
    doc_obj = pymupdf.open()
    xref = _big_image_on_text_page(doc_obj)  # 首页新建素材
    pix_x, pix_y = 72, 150
    for _ in range(3):  # 三页同位重复（页眉特征：位置固定）；非等比保 bbox 全同
        page = doc_obj.new_page()
        page.insert_text((72, 90), "Header page with the fixed-position logo.", fontsize=11)
        page.insert_image(
            pymupdf.Rect(pix_x, pix_y, 523, 620), xref=xref, keep_proportion=False
        )
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    m = parsed.metadata
    assert m["inline_images"] == 0
    assert m["inline_images_skipped_decorative"] == 4  # 含首页：全局判装饰后逐实例计数
    assert not [b for b in parsed.blocks if b.kind is BlockKind.IMAGE]


def test_same_xref_different_positions_are_content():
    """同一素材跨页异位复用（徽标多处投放）是内容不是页眉：每页各自成候选、不判装饰。"""
    doc_obj = pymupdf.open()
    xref = _big_image_on_text_page(doc_obj)  # 首页新建素材，后续页只换位置复用
    for k in range(1, 3):
        page = doc_obj.new_page()
        page.insert_text(
            (72, 90), f"Page {k}: text layer with the same badge reused at new spots.", fontsize=11
        )
        # 每页下移 40pt：位置非固定 → 非页眉特征；异位实例去重键不撞车，各算候选
        y0 = 150 + k * 40
        page.insert_image(pymupdf.Rect(72, y0, 523, y0 + 470), xref=xref)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    m = parsed.metadata
    assert m["inline_images"] == 3  # 跨 3 页 >2 但位置逐页漂移 → 内容复用，非装饰
    assert m["inline_images_skipped_decorative"] == 0


def test_wide_page_square_badge_exempt_by_side():
    """宽版面方形徽标实测：113²pt 在 A4 上占比仅 1.9%＜3%，靠短边 ≥100pt 豁免线成候选。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()  # A4 595x842
    page.insert_text(
        (72, 90),
        "Text-wrapping demo page with a square badge floating beside substantial prose.",
        fontsize=11,
    )
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 113, 113))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(240, 300, 353, 413), pixmap=pix)
    raw = doc_obj.tobytes()
    doc_obj.close()

    stub = _StubExtractor()
    parsed = _parse(PdfParser(scan_extractor=stub), raw)
    assert parsed.metadata["inline_images_extracted"] == 1
    assert parsed.metadata["scanned_pages"] == 0  # 占比未达整页线，文字路由不动
    assert len(stub.calls) == 1


def test_marker_alignment_places_image_between_paragraphs():
    """⑧ 位置还原：GNN 行内标记把 IMAGE 块插回正文之间的原图位，不再吊页尾。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "Para line A above the figure, plenty of normal body text.", fontsize=11)
    page.insert_text((72, 700), "Para line B below the figure.", fontsize=11)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, 150, 523, 620), pixmap=pix, keep_proportion=False)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    bs = parsed.blocks
    idx_a = next(i for i, b in enumerate(bs) if "line A" in b.text)
    idx_img = next(i for i, b in enumerate(bs) if b.kind is BlockKind.IMAGE)
    idx_b = next(i for i, b in enumerate(bs) if "line B" in b.text)
    assert idx_a < idx_img < idx_b  # 图文在块流中恢复相邻
    assert "![" not in parsed.text  # 标记行已剔除，不污染 chunk


def test_extractor_receives_clipped_inline_png():
    """提取器位：注入后混合页大图走裁剪 PNG 真提取，占位消失、产物同栈归一。"""
    doc_obj = pymupdf.open()
    _big_image_on_text_page(doc_obj)
    raw = doc_obj.tobytes()
    doc_obj.close()

    stub = _StubExtractor(md="# Figure Caption\n\nDiagram content here.")
    parsed = _parse(PdfParser(scan_extractor=stub), raw)

    assert len(stub.calls) == 1
    page_no, png_len = stub.calls[0]
    assert (page_no, png_len > 0) == (1, True)  # 第 1 页、确有裁剪渲染出的 PNG
    m = parsed.metadata
    assert m["inline_images_extracted"] == 1 and m["inline_image_placeholders"] == 0
    diagram = next(b for b in parsed.blocks if b.text == "Diagram content here.")
    assert diagram.section_path == "Figure Caption"  # 图内层级由一次性局部栈保留，不进文档树
    assert (diagram.page_start, diagram.page_end) == (1, 1)


def test_inline_vlm_headings_do_not_hijack_document_stack():
    """候选图转写的假 1 级标题不得污染共享栈：后续正文的 section_path 不能挂上图内章名。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "Para line A above the figure, plenty of normal body text.", fontsize=11)
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, 150, 523, 620), pixmap=pix, keep_proportion=False)
    page.insert_text((72, 700), "Para line B below the figure.", fontsize=11)
    raw = doc_obj.tobytes()
    doc_obj.close()

    stub = _StubExtractor(md="# Fake Chapter\n\nFigure inner text.")
    parsed = _parse(PdfParser(scan_extractor=stub), raw)
    by_text = {b.text: b for b in parsed.blocks}
    assert by_text["Figure inner text."].section_path == "Fake Chapter"  # 图内部自洽
    # 关键：图后的正文没被假章劫持（旧行为：共享栈里 1 级标题弹不掉，全部后续块遭污染）
    assert by_text["Para line B below the figure."].section_path is None
    # IMAGE 手工块补了插入位快照（本页无标题 → None，有标题页则携路径）
    assert next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE).section_path is None


# ==================== 版面噪声过滤（A/B/C/D/E） ====================
def test_furniture_header_footer_stripped_across_pages():
    """A：同文本页眉 + 数字归一后同模板的页码页脚跨 ≥3 页出现 → 页边置空，正文不动。"""
    doc_obj = pymupdf.open()
    for k in range(1, 4):
        page = doc_obj.new_page()
        page.insert_text((72, 40), "Uniform Header Text For Furniture Test", fontsize=9)
        page.insert_text((72, 300), f"Body paragraph number {k} with distinct prose each page.", fontsize=11)
        page.insert_text((72, 800), f"Page {k} of 99", fontsize=9)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    assert "Uniform Header Text" not in parsed.text
    assert "Page 1 of 99" not in parsed.text
    assert "Body paragraph number 1" in parsed.text
    assert parsed.metadata["page_furniture_lines"] >= 6  # 3 页眉 + 3 页脚


def test_furniture_below_page_threshold_is_kept():
    """A 保守面：只重现 2 页的短行不算模板（封面/封底偶发同句不误杀）。"""
    doc_obj = pymupdf.open()
    for k in range(1, 3):
        page = doc_obj.new_page()
        page.insert_text((72, 40), "Repeated Only Twice Line", fontsize=9)
        page.insert_text((72, 300), f"Body {k}: enough prose on this page to be a real paragraph.", fontsize=11)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    assert "Repeated Only Twice Line" in parsed.text


def test_demote_sentence_headings_rule():
    """B 规则直测：句号（。/．）结尾的 ATX 行去 # 降级；真标题与普通行原样。"""
    from chunk_service.parsers.pdf import _demote_sentence_headings

    out = _demote_sentence_headings([
        "## 5. 将命令粘贴到 PowerShell窗口中。",
        "### 7. Wait until the job is done．",
        "## 真正的章节标题",
        "正文行。",
    ])
    assert out[0] == "5. 将命令粘贴到 PowerShell窗口中。"
    assert out[1] == "7. Wait until the job is done．"
    assert out[2] == "## 真正的章节标题"
    assert out[3] == "正文行。"


def test_line_number_blocks_dropped_when_prolific():
    """C：同页成串纯数字碎块（Word 行号进文字层）删除，正文保留。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "A text page whose body is long enough to stay a text page for sure here.", fontsize=11)
    for k in range(6):  # 左侧页边号列：纵向散点、与正文隔离（模拟 Word 行号版式）
        page.insert_text((30, 200 + k * 90), str(k + 2), fontsize=8)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    import re
    survivors = [b for b in parsed.blocks if re.match(r"^\d{1,3}(?:\s+\d{1,3})*$", b.text)]
    assert not survivors
    assert parsed.metadata["line_number_blocks"] >= 3
    assert "long enough to stay a text page" in parsed.text


def test_isolated_number_block_kept():
    """C 保守面：同页仅 1~2 个孤立数字块（年份/题号）不删。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "Report cover page with a single year marker and plenty of body prose here.", fontsize=11)
    page.insert_text((72, 400), "2025", fontsize=14)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    assert "2025" in parsed.text
    assert parsed.metadata["line_number_blocks"] == 0


def test_merge_split_headings_rule():
    """D 规则直测：同级相邻+后段无编号+前长后短才合并；护栏不过的原样保留。"""
    from chunk_service.parsers.pdf import _merge_split_headings

    # 真实断行案例（p9 双栏）：前段非空 20 字≥阈、后段“栏…”短且无编号 → 并，CJK 边界直拼
    out = _merge_split_headings([
        "#### 七、横向页 **·** 页面边框 **·** 分",
        "#### 栏 **·** 行号",
    ])
    assert out == ["#### 七、横向页 **·** 页面边框 **·** 分栏 **·** 行号"]

    # 可夹空行、可链式吸收多段（三 + 第一段续 + 尾段）
    out = _merge_split_headings(["## 这是一个足够长的标题被劈成了三", "", "## 第一段续", "## 尾段"])
    assert out == ["## 这是一个足够长的标题被劈成了三第一段续尾段"]

    # 后段带编号前缀（“2.”）→ 是真同级标题，不并
    out = _merge_split_headings(["## 1. 系统概述与背景介绍说明", "## 2. 架构"])
    assert out == ["## 1. 系统概述与背景介绍说明", "## 2. 架构"]

    # 异级不并（### vs ##）；前段未达长度阈不并
    assert _merge_split_headings(["### 二级标题这里内容足够长了吧", "## 尾段"]) == [
        "### 二级标题这里内容足够长了吧", "## 尾段"]
    assert _merge_split_headings(["## About", "## Contact"]) == ["## About", "## Contact"]

    # 英文/数字边界补空格防粘连（Power|Shell 两端都是 ascii alnum）
    out = _merge_split_headings(["## Configure the Power", "## Shell"])
    assert out == ["## Configure the Power Shell"]


def test_preprocess_md_lines_b_then_d_order():
    """B→D 流水线：步骤句先降级，D 不会把带编号伪同级标题当续行吸走。"""
    from chunk_service.parsers.pdf import _preprocess_md_lines

    lines = _preprocess_md_lines(
        "### 5. 将命令粘贴到 PowerShell窗口中。\n"
        "## 这是一个足够长的标题被换行\n"
        "## 砍断的后半截"
    )
    assert lines[0] == "5. 将命令粘贴到 PowerShell窗口中。"  # B：降级出标题行
    assert lines[1:] == ["## 这是一个足够长的标题被换行砍断的后半截"]  # D：合并


def test_demote_doc_title_rule():
    """E 规则直测：与元数据 title 同文（行内标记/空白/大小写差异豁免）的标题行降级；异文与空 title 不动。"""
    from chunk_service.parsers.pdf import _demote_doc_title

    out = _demote_doc_title([
        "# **Word** 文档特性全集示例",
        "#### 目 录",
    ], "word  文档特性全集示例")  # 大小写/多重空白归一后同文 → 命中
    assert out == ["**Word** 文档特性全集示例", "#### 目 录"]

    assert _demote_doc_title(["# 别的标题"], "文档名") == ["# 别的标题"]  # 异文不动
    assert _demote_doc_title(["# 任意标题"], "") == ["# 任意标题"]      # 无元数据 title → no-op


def test_cover_doc_title_not_in_heading_tree():
    """E 集成：封面大字号文档名（与 PDF 元数据 title 同文）不进标题树，后续 section_path 不再挂前缀。"""
    doc_obj = pymupdf.open()
    doc_obj.set_metadata({"title": "Cover Name Sample"})
    p1 = doc_obj.new_page()
    p1.insert_text((72, 120), "Cover Name Sample", fontsize=26)  # 封面字号 → GNN 推成 1 级
    p1.insert_text((72, 180), "Subtitle: styles, tables, figures and more.", fontsize=11)
    p2 = doc_obj.new_page()
    p2.insert_text((72, 100), "Chapter One", fontsize=17)
    p2.insert_text((72, 140), "Body text of the first real chapter in this document.", fontsize=11)
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    assert parsed.metadata["doc_title_demoted"] == 1
    # 文档名不再是标题（连 1 级栈都不进），但作为正文保留（召回不丢）
    assert not any(b.kind is BlockKind.HEADING and "Cover Name Sample" in b.text for b in parsed.blocks)
    assert any(b.kind is BlockKind.TEXT and "Cover Name Sample" in b.text for b in parsed.blocks)
    # 真实章节回归文档根：旧行为下它会被封面上的假 1 级标题劫持成 "Cover Name Sample > Chapter One"
    chapter = next(b for b in parsed.blocks if b.kind is BlockKind.HEADING and b.text == "Chapter One")
    assert chapter.section_path == "Chapter One"
    body = next(b for b in parsed.blocks if b.kind is BlockKind.TEXT and "first real chapter" in b.text)
    assert body.section_path == "Chapter One"


# ==================== 准扫描页路由（②b：文字薄 + 大居中图 → 整页） ====================
def test_quasi_scan_page_with_extractor_goes_full_page():
    """文字层 7 字 + 大居中图：图是正文载体，注入提取器后整页交 VLM，不再逐图处理。"""
    doc_obj = pymupdf.open()
    _big_image_on_text_page(doc_obj, text="See below")  # <50 字 → 准扫描
    raw = doc_obj.tobytes()
    doc_obj.close()

    stub = _StubExtractor()
    parsed = _parse(PdfParser(scan_extractor=stub), raw)

    assert len(stub.calls) == 1 and stub.calls[0][0] == 1  # 整页一次，非裁剪图
    assert parsed.metadata["scanned_pages"] == 1
    assert parsed.metadata["inline_images"] == 0  # 两路互斥：整页路由页不入候选


def test_quasi_scan_page_without_extractor_degrades_to_placeholder():
    """止血保护：准扫描页无提取器时退回候选占位，绝不抛 ScannedPageError 炸掉文本档摄取。"""
    doc_obj = pymupdf.open()
    _big_image_on_text_page(doc_obj, text="See below")
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)  # 不抛异常即含止血保护成立
    assert parsed.metadata["scanned_pages"] == 0
    assert parsed.metadata["inline_image_placeholders"] == 1


def test_rich_text_page_with_big_center_image_keeps_text_route():
    """关键保护（实测 15/341 页的误伤场景）：正文充足 + 大居中图 → 不整页转 VLM，
    文字层照走版面分析，图走候选通道（未注入 OCR 时止血契约：候选全量送 VLM）。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    for k in range(6):  # ≈400 字 ≥50 → 非准扫描
        page.insert_text(
            (72, 80 + k * 14),
            f"Body line {k}: substantial prose that must survive as exact text.",
            fontsize=10,
        )
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, 200, 523, 670), pixmap=pix, keep_proportion=False)
    raw = doc_obj.tobytes()
    doc_obj.close()

    stub = _StubExtractor()
    parsed = _parse(PdfParser(scan_extractor=stub), raw)

    assert parsed.metadata["scanned_pages"] == 0            # 未被踢出文字层路由
    assert parsed.metadata["inline_images_extracted"] == 1  # 图在候选通道被提取
    assert any("substantial prose" in b.text for b in parsed.blocks if b.kind is BlockKind.TEXT)


# ==================== 图注锚定（D2） ====================
def test_caption_anchored_into_image_block():
    """图下方紧邻的"Figure N-x"行是免费语义锚：占位块携图注即可被检索命中。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "A text layer page with enough body characters to remain a text page here.")
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, 150, 523, 620), pixmap=pix, keep_proportion=False)
    page.insert_text((72, 640), "Figure 3-2 index write path", fontsize=10)  # 图下 9pt
    raw = doc_obj.tobytes()
    doc_obj.close()

    parsed = _parse(PdfParser(), raw)
    imgs = [b for b in parsed.blocks if b.kind is BlockKind.IMAGE]
    assert len(imgs) == 1
    assert "Figure 3-2 index write path" in imgs[0].text  # 图注进块首行
    assert "待视觉提取" in imgs[0].text                     # 仍声明内容缺席，不编造


# ==================== OCR 分级漏斗（⑥⑦：行为表逐行） ====================
def _captioned_image_pdf(caption: str) -> bytes:
    """文字层页 + 达阈居中图 + 图下紧邻图注行（控制表注短路用例）。"""
    doc_obj = pymupdf.open()
    page = doc_obj.new_page()
    page.insert_text((72, 90), "A text layer page with enough body characters to remain a text page here.")
    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 200, 120))
    pix.clear_with(200)
    page.insert_image(pymupdf.Rect(72, 150, 523, 620), pixmap=pix, keep_proportion=False)
    page.insert_text((72, 640), caption, fontsize=10)
    raw = doc_obj.tobytes()
    doc_obj.close()
    return raw


class _StubOcr(OcrEngine):
    """固定输出的假 OCR：验证接线与计数分流，不跑真模型。"""

    def __init__(self, text: str = "") -> None:
        self.text = text
        self.calls = 0

    def recognize(self, png: bytes) -> str:
        self.calls += 1
        return self.text


def _one_image_pdf() -> bytes:
    doc_obj = pymupdf.open()
    _big_image_on_text_page(doc_obj)
    raw = doc_obj.tobytes()
    doc_obj.close()
    return raw


def test_ocr_sparse_text_stays_local_no_vlm_spend():
    """行为表第 4 行（未超阈）：OCR 文本直接进 IMAGE 块服务召回，VLM 一分不花。"""
    vlm = _StubExtractor()
    ocr = _StubOcr("node A node B arrow up")  # ≈18 有效字 < 阈 100
    parsed = _parse(PdfParser(scan_extractor=vlm, ocr_engine=ocr), _one_image_pdf())

    assert ocr.calls == 1 and vlm.calls == []
    m = parsed.metadata
    assert m["inline_images_ocr"] == 1 and m["inline_image_placeholders"] == 1
    assert m["inline_images_extracted"] == 0
    img = next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE)
    assert "node A node B arrow up" in img.text  # OCR 文本可被检索


def test_ocr_dense_text_upgrades_to_vlm():
    """行为表第 4 行（超阈）：文字密集=表格/截图类，才值得付费结构化。"""
    vlm = _StubExtractor(md="# T\n\n| a | b |\n|---|---|\n| 1 | 2 |")
    ocr = _StubOcr("dense " * 40)  # 有效字 ≥100
    parsed = _parse(PdfParser(scan_extractor=vlm, ocr_engine=ocr), _one_image_pdf())

    assert len(vlm.calls) == 1 and ocr.calls == 1  # 先 OCR 计数，超阈才 VLM
    assert parsed.metadata["inline_images_extracted"] == 1
    # VLM 通道也落一条 IMAGE 来源块（未锚到图注 → 占比陈述），后跟结构化内容
    img = next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE)
    assert "此处为页面图片" in img.text and "已由视觉提取器结构化" in img.text


def test_ocr_dense_without_vlm_marks_pending_structuring():
    """行为表第 2 行：无提取器时 OCR 文本照落 + "文字密集"标注（将来的重摄清单）。"""
    ocr = _StubOcr("dense " * 40)
    parsed = _parse(PdfParser(ocr_engine=ocr), _one_image_pdf())

    m = parsed.metadata
    assert m["inline_images_needs_vlm"] == 1 and m["inline_images_ocr"] == 1
    img = next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE)
    assert "文字密集" in img.text and "dense" in img.text


def test_caption_without_number_anchors():
    """无编号图注（"前缀+空白+标题"，Word SEQ 域文字层形态）也要锚定。"""
    parsed = _parse(PdfParser(), _captioned_image_pdf("Figure pipeline layout"))

    img = next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE)
    assert "Figure pipeline layout" in img.text  # 没编号也得进占位块首行


def test_table_caption_without_number_short_circuits():
    """无编号表注（"Table+空白+标题"）同样短路升级 VLM，不等字数闸。"""
    vlm = _StubExtractor(md="# T\n\n| a | b |")
    ocr = _StubOcr("two words")  # 远低于阈 100，短路全靠表注识别
    parsed = _parse(
        PdfParser(scan_extractor=vlm, ocr_engine=ocr), _captioned_image_pdf("Table results summary")
    )

    assert len(vlm.calls) == 1 and parsed.metadata["inline_images_extracted"] == 1


def test_caption_regex_guards_prose_without_space_after_prefix():
    """无编号形态的空白护栏："图中/图片/表格"等句首无空白，不得误认成图注。"""
    from chunk_service.parsers.pdf import _CAPTION_RE, _TABLE_CAPTION_RE

    for prose in ("图中展示了系统架构", "图片锚定在页面或段落上", "表格清单如下", "图表能直观反映趋势"):
        assert not _CAPTION_RE.match(prose), prose
    for cap in ("图 季度营收趋势柱状图", "Figure pipeline layout", "表 季度汇总", "Table results summary"):
        assert _CAPTION_RE.match(cap), cap
    assert _TABLE_CAPTION_RE.match("表 季度汇总") and _TABLE_CAPTION_RE.match("Table results summary")
    assert not _TABLE_CAPTION_RE.match("图中所示")


def test_vlm_channel_prepends_caption_provenance_block():
    """修复回归：候选图走 VLM 通道时，已锚定的图注不得丢——先进 IMAGE 来源块。"""
    vlm = _StubExtractor(md="# Fig\n\nFlow: A -> B -> C.")
    parsed = _parse(
        PdfParser(scan_extractor=vlm), _captioned_image_pdf("Figure 3-1 pipeline layout")
    )

    imgs = [b for b in parsed.blocks if b.kind is BlockKind.IMAGE]
    assert len(imgs) == 1
    assert "Figure 3-1 pipeline layout" in imgs[0].text  # 图注进来源块首行
    assert "已由视觉提取器结构化" in imgs[0].text
    assert vlm.calls and parsed.metadata["inline_images_extracted"] == 1


def test_table_caption_short_circuits_to_vlm_despite_sparse_ocr():
    """⑦a 表注短路："Table N"图注的表格图不等字数闸，OCR 字数不足也直接升级 VLM
    ——行列对应是 OCR 文字流唯一丢不起的结构，字数少≠结构增量小。"""
    vlm = _StubExtractor(md="# T\n\n| a | b |")
    ocr = _StubOcr("two words")  # ≈7 有效字，远低于阈 100
    parsed = _parse(
        PdfParser(scan_extractor=vlm, ocr_engine=ocr), _captioned_image_pdf("Table 4-1 benchmark summary")
    )

    assert len(vlm.calls) == 1  # 未短路的话这图会停在 OCR 文本
    assert parsed.metadata["inline_images_extracted"] == 1


def test_table_caption_marks_pending_structuring_without_vlm():
    """止血期表注图：无 OCR 无提取器，占位块也凭表注标"表内结构待结构化"（重摄清单）。"""
    parsed = _parse(PdfParser(), _captioned_image_pdf("Table 2-1 eval summary"))

    img = next(b for b in parsed.blocks if b.kind is BlockKind.IMAGE)
    assert "Table 2-1 eval summary" in img.text   # 图注锚定
    assert "表内结构" in img.text                  # 表注短路直达重摄清单（不等字数闸）
    assert parsed.metadata["inline_images_needs_vlm"] == 1
    assert parsed.metadata["inline_image_placeholders"] == 1


def test_rapidocr_engine_filters_low_confidence_lines():
    """RapidOcrEngine 适配器：按置信度过滤行（假引擎验解析，不跑真模型）。"""
    from types import SimpleNamespace

    from chunk_service.ocr import RapidOcrEngine

    class _FakeRapid:
        def __call__(self, img):
            return SimpleNamespace(txts=("hello", "noise"), scores=(0.99, 0.31))

    eng = RapidOcrEngine(min_confidence=0.5)
    eng._impl = _FakeRapid()  # 跳过模型加载，只验输出解析与过滤

    pix = pymupdf.Pixmap(pymupdf.csGRAY, pymupdf.IRect(0, 0, 30, 20))
    pix.clear_with(255)
    assert eng.recognize(pix.tobytes("png")) == "hello"

    class _Empty(SimpleNamespace):
        pass

    eng._impl = lambda img: _Empty(txts=())  # 无文字图：空串不是 None/异常
    assert eng.recognize(pix.tobytes("png")) == ""


# ==================== 异常路径 ====================
def test_encrypted_pdf_raises():
    src = pymupdf.open()
    src.new_page().insert_text((72, 100), "secret", fontsize=11)
    raw = src.tobytes(
        encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u"
    )
    src.close()
    with pytest.raises(ValueError, match="加密"):
        _parse(PdfParser(), raw)


def test_corrupt_pdf_raises():
    with pytest.raises(ValueError, match="损坏"):
        _parse(PdfParser(), b"this is definitely not a pdf")


# ==================== 注册与协作 ====================
def test_pdf_registered_in_factory():
    from chunk_service.processor import get_parser

    assert isinstance(get_parser("pdf"), PdfParser)


def test_pdf_blocks_flow_into_splitter_with_pages():
    from chunk_service.splitters import HeadingAwareSplitter

    doc = _parse(PdfParser(), _text_pdf())
    # 关碎块护栏：本例验证逐节页码聚合透传，小节须各自独立成块
    drafts = HeadingAwareSplitter(min_chunk_ratio=0.0).split(doc, chunk_size=1000, chunk_overlap=0)
    pages = {(d.section_path): (d.page_start, d.page_end) for d in drafts}
    assert pages.get("Chapter One") == (1, 1)
    assert pages.get("Chapter One > 1.1 Section") == (2, 2)


# ==================== 扫描件判定（成本闸门） ====================
def _build(pages: list) -> bytes:
    """pages: ('scan'|'scan_num'|'text'|'illus'|'cover') 符号列表→ PDF 字节。"""
    doc = pymupdf.open()
    for kind in pages:
        if kind == "scan":
            _full_image_page(doc)
        elif kind == "scan_num":
            _full_image_page(doc, text="3")  # 扫描页常带页码等零星文字（<50）
        elif kind == "text":
            _rich_text_page(doc, "Para")
        elif kind == "illus":
            _rich_text_page(doc, "Figure", image=True)  # 整页图表 + 真实正文
        elif kind == "cover":
            _full_image_page(doc, text="Annual Report 2024")  # 封面：整页图 + 短标题
    raw = doc.tobytes()
    doc.close()
    return raw


def test_is_scanned_pure_scan_true():
    assert is_scanned_pdf(_build(["scan"] * 5)) is True


def test_is_scanned_with_page_numbers_still_true():
    assert is_scanned_pdf(_build(["scan_num"] * 5)) is True


def test_is_scanned_text_pdf_false():
    assert is_scanned_pdf(_build(["text"] * 6)) is False


def test_is_scanned_illustrated_text_not_misjudged():
    """关键回归：整页图表+正文的文本 PDF 不能被误判为扫描件（收紧阈值的意义）。"""
    assert is_scanned_pdf(_build(["illus"] * 6)) is False


def test_is_scanned_image_cover_does_not_trap():
    """关键回归：纯文本 PDF 带一个整页图封面，逐页投票+均匀采样不应被单页误导。"""
    assert is_scanned_pdf(_build(["cover", "text", "text", "text", "text", "text", "text"])) is False


def test_is_scanned_corrupt_raises():
    with pytest.raises(ValueError, match="损坏"):
        is_scanned_pdf(b"definitely not a pdf")


# ==================== 真实上传范例（data/ 产物，文件在则跑） ====================
# 《Word文档特性全集示例》：10 页 Word 导出件，文字层为主、混排嵌入/环绕图片示例。
# 它量出候选漏斗在真实文档上的两件事：① Word 自动编号字段（SEQ 域）不进文字层，
# "图 季度营收…"这种无编号图注靠"前缀+空白+标题"形态锚定；② VLM 通道补 IMAGE 来源块。
# data/ 不入 git，文件缺失即 skip；标 slow 可用 -m "not slow" 排除。
_SAMPLE_PDF = (
    Path(__file__).resolve().parents[1]
    / "data/uploads/kb/8/1b0f17e80da94839a10c7acd48a827a2/Word文档特性全集示例.pdf"
)

needs_sample = pytest.mark.skipif(not _SAMPLE_PDF.is_file(), reason="真实范例不存在（data/ 不入 git）")


@needs_sample
def test_real_sample_gate_judges_whole_as_text_pdf():
    """文字层为主的 Word 导出件：闸门整篇判文本档，不因个别大图页误预留视觉预算。"""
    assert is_scanned_pdf(_SAMPLE_PDF.read_bytes()) is False


@needs_sample
@pytest.mark.slow
def test_real_sample_mixed_pages_routed_individually():
    stub = _StubExtractor()
    doc = _parse(PdfParser(scan_extractor=stub), _SAMPLE_PDF.read_bytes())

    assert doc.pagination is PaginationKind.PHYSICAL
    assert doc.metadata["page_count"] == 10
    # 全文字层，无扫描/准扫描页 → 零整页路由，绝不静默丢页
    assert doc.metadata["scanned_pages"] == 0
    # 混合页候选：p1 徽标 4.1%、p6 柱状图 12.9%（带图注）、p7 柱状图 3.7%、
    # p7 环形徽标 1.9%（短边 113pt ≥100 豁免面积线）、p8 批注截图 5.7%（无图注，
    # 新版范例新增）；未注入 OCR → 止血期旧契约全量送 VLM
    assert doc.metadata["inline_images_extracted"] == doc.metadata["inline_images"] == 5
    assert [page for page, _ in stub.calls] == [1, 6, 7, 7, 8]
    # VLM 通道补 IMAGE 来源块；无编号图注（SEQ 域不进文字层）凭空白分隔形态锚住
    imgs = [b for b in doc.blocks if b.kind is BlockKind.IMAGE]
    assert len(imgs) == 5
    assert any("图 季度营收趋势柱状图" in b.text for b in imgs)
    # ⑧ 位置还原：p6 柱状图来源块落在正文之间（"4.1 嵌入型"后、"图片版式分为"前），
    # 不再吊页尾；标记行不残留
    bs = doc.blocks
    i_prov = next(i for i, b in enumerate(bs) if b.kind is BlockKind.IMAGE and "季度营收" in b.text)
    i_after = next(i for i, b in enumerate(bs) if "图片版式分为嵌入型" in b.text)
    assert i_prov < i_after
    assert "![" not in doc.text
    # A/B/C 噪声过滤实测：页眉页脚页码消失、行号碎块消失、步骤句不再当标题劫持路径
    assert not any("偶数页页眉" in b.text for b in doc.blocks)
    assert not any("共 10 页" in b.text for b in doc.blocks)
    assert not any(b.text == "2" or "10 11 12" in b.text for b in doc.blocks)
    assert doc.metadata["page_furniture_lines"] >= 15
    assert doc.metadata["line_number_blocks"] >= 6
    step_head = [b for b in doc.blocks if b.kind is BlockKind.HEADING and "PowerShell" in b.text]
    assert not step_head  # B："5. 将命令…。"降级出标题树
    # 源头关停（use_ocr=False）：截图里的文字不再被版面引擎 OCR 混进正文流（旧症状：
    # PowerShell 步骤句以正文/假标题形态出现，且与 ⑥⑦ 漏斗的图内容消化重复）
    assert "将命令粘贴" not in doc.text
    # D：双栏换行被劈开的同级标题合并成单块，不再产生“栏 · 行号”这种半截标题劫持路径
    assert not any(b.kind is BlockKind.HEADING and b.text.strip().startswith("栏") for b in doc.blocks)
    assert any(
        b.kind is BlockKind.HEADING and "分栏" in b.text and "行号" in b.text for b in doc.blocks
    )
    # E：封面文档名（=PDF 元数据 title）被字号推成的 1 级标题降级，全文不再挂文档名前缀
    assert doc.metadata["doc_title_demoted"] == 1
    assert not any(b.kind is BlockKind.HEADING and "文档特性全集示例" in b.text for b in doc.blocks)
    assert not any("文档特性全集示例" in (b.section_path or "") for b in doc.blocks)
    # 所有块落在物理页码区间，文本页照常产出内容
    assert doc.blocks and all(1 <= b.page_start <= 10 for b in doc.blocks)
    assert doc.text


@needs_sample
@pytest.mark.slow
def test_real_sample_production_assembly_has_no_stub_and_has_ocr():
    """生产等价口径：get_parser("pdf") 装配（注入 OCR、不注 scan_extractor）跑真实范例。

    与上一条互补——那条用桩提取器测 VLM 通道路由（罐头文本是它的装置）；
    这条验证生产链路实际可达的产物：桩文本绝无出现，图内文字由本地 OCR 带回。
    OCR 不可用（未装 rapidocr / OCR_ENABLED=false）时跳过，与 get_ocr 降级语义一致。
    """
    from chunk_service.ocr import get_ocr
    from chunk_service.parsers import get_parser

    if get_ocr() is None:
        pytest.skip("OCR 引擎不可用（未安装 rapidocr 或 OCR_ENABLED=false）")
    doc = _parse(get_parser("pdf"), _SAMPLE_PDF.read_bytes())

    # 桩罐头文本只活在单测装置里；生产不注 extractor，没有任何路径能产出它，
    # 也没有 VLM 来源块（"已由视觉提取器结构化"仅 ⑦ 升级通道产生）
    assert "Scanned" not in doc.text
    assert "以下内容已由视觉提取器结构化" not in doc.text
    assert doc.metadata["inline_images_extracted"] == 0
    # OCR 注入生效：5 张候选全过 ⑥ 漏斗，IMAGE 块为占位/OCR 文本形态（非 VLM）
    assert doc.metadata["inline_images"] == doc.metadata["inline_image_placeholders"] == 5
    assert doc.metadata["inline_images_ocr"] >= 1
    # p8 PowerShell 截图（≈30 有效字 < 阈值 100）→ 停在 OCR：截图文字进该页 IMAGE 块
    p8_imgs = [b for b in doc.blocks if b.kind is BlockKind.IMAGE and b.page_start == 8]
    assert p8_imgs and any("将命令粘贴" in b.text for b in p8_imgs)
    # 同时它不得再以版面引擎 OCR 的形态混在正文流里（use_ocr=False 源头关停仍成立）
    assert not any(
        b.kind in (BlockKind.TEXT, BlockKind.HEADING) and "将命令粘贴" in b.text
        for b in doc.blocks
    )


@needs_sample
@pytest.mark.slow
def test_real_sample_candidates_only_from_text_pages():
    """止血路径（render_inline=False）：候选与整页路由两路互斥，整书无跨页重复 xref。"""
    from chunk_service.parsers.pdf import _extract

    res = _extract(
        _SAMPLE_PDF.read_bytes(), scan_dpi=200, with_extractor=True, render_inline=False
    )
    assert not res["clips"]  # 止血路径零渲染开销
    cand_pages = {c["page"] for c in res["candidates"]}
    assert not (cand_pages & res["routed"])  # 整页路由页不入候选（两路互斥）
    assert not res["routed"]          # 全文字层：无扫描/准扫描整页路由
    assert not res["pngs"]            # 随之零整页渲染驻留
    assert len(res["candidates"]) == 5  # p1/p6/p7 三图 + p7 环形徽标（短边豁免）+ p8 批注截图
    # 徽标 xref 虽跨 3 页复用，但各页位置/尺寸不同 → 内容而非页眉，装饰计数归零
    assert res["skipped_decorative"] == 0
    # ⑧ 标记行已剔除（p3 有 50+ 高亮碎片标记，候选为 0，全部丢弃不污染 md）
    assert all("![" not in ch["text"] for ch in res["chunks"])
    # use_ocr=False 后 p8 截图恢复行内标记（旧行为：图被引擎"文字化"→无标记→候选掉页尾）
    assert len(res["markers"].get(8, [])) >= 1
