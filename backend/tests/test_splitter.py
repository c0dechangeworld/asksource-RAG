"""HeadingAwareSplitter 单元测试：标题分段 / 表格整块 / 定长回退 / 索引连续 / 工厂契约。

用合成 ParsedDocument（直接造 blocks）驱动，无需真实文件——切分器只认 blocks。

运行（在 backend 目录）：
    python -m pytest tests/test_splitter.py -v
"""
from __future__ import annotations

from chunk_service.splitters import HeadingAwareSplitter, get_splitter, supported_strategies
from common.core.ingest_contract import BlockKind, ChunkDraft, ParsedBlock, ParsedDocument
from chunk_service.processor import get_splitter as svc_get_splitter


def _doc(*blocks: ParsedBlock) -> ParsedDocument:
    return ParsedDocument(blocks=list(blocks))


def _text(text: str, path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.TEXT, text=text, section_path=path)


def _heading(text: str, level: int = 1, path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.HEADING, text=text, level=level, section_path=path)


def _table(md: str, rows: list[list[str]], path: str | None = None) -> ParsedBlock:
    return ParsedBlock(kind=BlockKind.TABLE, text=md, rows=rows, section_path=path)


def _split(doc: ParsedDocument, *, size: int = 100, overlap: int = 0) -> list[ChunkDraft]:
    return HeadingAwareSplitter().split(doc, chunk_size=size, chunk_overlap=overlap)


# ==================== 标题分段 ====================
def test_section_change_forces_new_chunk():
    """硬边界模式（护栏关）：两个不同 section_path 的段落即便预算充足也应分属不同 chunk。"""
    doc = _doc(
        _heading("第一章", 1, "第一章"),
        _text("章一内容。", "第一章"),
        _heading("第二章", 1, "第二章"),
        _text("章二内容。", "第二章"),
    )
    # 默认开了碎块护栏会将十几字小节合并；此处传 0.0 回到“路径变化即结块”验证纯标题分段
    splitter = HeadingAwareSplitter(min_chunk_ratio=0.0)
    chunks = splitter.split(doc, chunk_size=1000, chunk_overlap=0)
    assert [c.section_path for c in chunks] == ["第一章", "第二章"]
    assert "章一内容" in chunks[0].content
    assert "章二内容" in chunks[1].content


def test_heading_is_not_a_standalone_chunk():
    """HEADING 块不单独成块，其文本通过 section_path 前置进入内容。"""
    doc = _doc(_heading("概述", 1, "概述"), _text("正文", "概述"))
    chunks = _split(doc)
    assert len(chunks) == 1
    assert chunks[0].content.startswith("概述\n")  # 路径前置为上下文


def test_same_section_paragraphs_merge():
    """同一路径下的多个短段落应合并进一个 chunk。"""
    doc = _doc(_text("段落一", "A"), _text("段落二", "A"), _text("段落三", "A"))
    chunks = _split(doc, size=1000)
    assert len(chunks) == 1
    assert "段落一" in chunks[0].content and "段落三" in chunks[0].content


# ==================== 表格按行拆分（续块补表头） ====================
def test_oversized_table_splits_by_rows_with_header_pad():
    """超预算多行表：按行拆成多片，每片自带表头+分隔行，数据行无损保序。"""
    from chunk_service.parsers._util import to_markdown_table

    grid = [["col_a", "col_b"]] + [[f"r{i}", "x" * 30] for i in range(20)]
    md = to_markdown_table(grid)
    doc = _doc(_heading("参数表", 1, "参数表"), _table(md, grid, "参数表"))
    chunks = _split(doc, size=120)
    assert len(chunks) > 2
    head = to_markdown_table([grid[0]])  # 表头行 + 分隔行
    for c in chunks:
        assert head in c.content, "每个分片（含续块）都应自带表头"
        assert c.section_path == "参数表"
    # 数据行无损保序：各片里的数据行拼起来 == 原表数据行序列
    got = [
        ln
        for c in chunks
        for ln in c.content.splitlines()
        if ln.startswith("|") and "---" not in ln and not ln.startswith("| col_a")
    ]
    assert got == md.splitlines()[2:]


def test_single_oversized_row_kept_whole():
    """行是最小不可分单元：单条数据行超预算也整体保留（表内宁超不拆句切）。"""
    big_md = "| h |\n| --- |\n| " + "字" * 300 + " |"
    chunks = _split(_doc(_table(big_md, [["h"], ["x"]], "表")), size=50)
    assert len(chunks) == 1
    assert big_md in chunks[0].content


def test_header_only_table_kept_whole():
    """无数据行的超宽表不可拆：整体成一个 chunk，不产生空片。"""
    big_md = "| " + " | ".join(f"c{i}" for i in range(50)) + " |\n| --- |"
    chunks = _split(_doc(_table(big_md, [], "参数")), size=20)
    assert len(chunks) == 1
    assert big_md in chunks[0].content


def test_table_flushes_prior_buffer_and_owns_chunk():
    """表格超过弹性预算（chunk_size*1.2）塞不下时：先结旧块，表格另起。"""
    doc = _doc(
        _text("前置内容" * 15, "A"),  # 60 字，默认预算上限 50*1.2=60，再加表必超
        _table("| h |\n| --- |\n| v |", [["h"], ["v"]], "A"),
    )
    chunks = _split(doc, size=50)
    # 表 markdown 应出现在某个 chunk，且该 chunk 不以旧文本开头（已结块）
    table_chunk = next(c for c in chunks if "| h |" in c.content)
    assert "前置内容" not in table_chunk.content


# ==================== 定长回退 ====================
def test_oversized_text_is_windowed():
    """单个超长段落按 chunk_size 切成多片。"""
    long = "字" * 250
    doc = _doc(_text(long, "A"))
    chunks = _split(doc, size=100, overlap=0)
    assert len(chunks) == 3  # ceil(250/100)
    assert all("字" in c.content for c in chunks)


def test_overlap_creates_shared_region():
    """重叠窗口：相邻片存在公共子串。"""
    long = "".join(str(i % 10) for i in range(200))  # 数字循环，便于观察重叠
    chunks = _split(_doc(_text(long, None)), size=100, overlap=20)
    # step=80 → 片1=[0:100] 片2=[80:180]：[80:100] 为公共区
    assert chunks[0].content[-20:] == chunks[1].content[:20]


def test_no_overlap_chunks_are_disjoint():
    long = "abcdefghij" * 20  # 200 字
    chunks = _split(_doc(_text(long, None)), size=100, overlap=0)
    assert "".join(c.content for c in chunks) == long  # 无重叠时无损拼接


def test_fallback_slice_prefers_sentence_boundary():
    """回退切片优先在句末符下刀：切点落在句子完整结束处，不拦腰截断。"""
    # 每句 20 字（句N + 17×文 + 。）共 10 句；size=50 时定长会切在第 3 句中间，句边界版应切在句末
    long = "".join((f"句{i}" + "文" * 17 + "。") for i in range(10))
    chunks = _split(_doc(_text(long, None)), size=50, overlap=0)
    assert len(chunks) >= 3
    for c in chunks[:-1]:
        assert c.content.endswith("。"), "非末片应在句子边界处断开"
    assert "".join(c.content for c in chunks) == long  # 句子切法仍无损拼接


def test_fallback_slice_overlap_aligns_to_cut():
    """重叠模式：下一片从切点回退 overlap，相邻片存在公共尾部。"""
    long = "".join((f"句{i}" + "文" * 17 + "。") for i in range(10))
    chunks = _split(_doc(_text(long, None)), size=50, overlap=10)
    assert chunks[0].content[-10:] == chunks[1].content[:10]


# ==================== 碎块护栏（min_chunk_ratio，Settings 驱动，默认 0.3） ====================
def test_min_chunk_ratio_default_on_merges_tiny_sections(monkeypatch):
    """默认护栏（Settings 全局 0.3）：只有十几字的小节自动跨标题合并，不再产生碎片。"""
    from common.core.config import settings

    monkeypatch.setattr(settings, "split_min_chunk_ratio", 0.3)
    doc = _doc(_text("短一。", "A"), _text("短二。", "B"), _text("短三。", "C"))
    chunks = _split(doc, size=1000)  # 阈值 300，小节远未达→护栏合并
    assert len(chunks) == 1
    assert chunks[0].section_path == "A"  # 合并块归属首个小节
    assert "短三" in chunks[0].content


def test_min_chunk_ratio_merges_tiny_sections():
    """开启护栏：未攒够预算的相邻小节跨标题合并，避免极小碎片。"""
    doc = _doc(_text("短一。", "A"), _text("短二。", "B"), _text("短三。", "C"))
    splitter = HeadingAwareSplitter(min_chunk_ratio=0.3)
    chunks = splitter.split(doc, chunk_size=1000, chunk_overlap=0)
    assert len(chunks) == 1
    assert chunks[0].section_path == "A"  # 合并块归属首个小节
    assert "短三" in chunks[0].content


def test_min_chunk_ratio_still_splits_when_filled():
    """开启护栏：前块已攒够阈值时，路径变化仍正常结块。"""
    doc = _doc(_text("字" * 400, "A"), _text("章二内容。", "B"))
    splitter = HeadingAwareSplitter(min_chunk_ratio=0.3)
    chunks = splitter.split(doc, chunk_size=1000, chunk_overlap=0)  # A 达 400 > 300 阈值
    assert [c.section_path for c in chunks] == ["A", "B"]


# ==================== 分级标题边界（章级走全局下限 / 深层要更高填充） ====================
def _split_ratio(doc, *, size=1000, ratio=0.3, soft=0.55):
    """钉住两阈值的快捷切分（不依赖 Settings，避免环境干扰）。"""
    splitter = HeadingAwareSplitter(min_chunk_ratio=ratio, soft_boundary_ratio=soft)
    return splitter.split(doc, chunk_size=size, chunk_overlap=0)


def test_deep_heading_change_waits_for_soft_threshold():
    """深层小节挪动（首段“第一章”未动）：400 已过章级下限 0.3、未达软阈值 0.55 → 不切，跨小节继续攒。"""
    doc = _doc(_text("概" * 400, "第一章 > 1.1 概述"), _text("细节。", "第一章 > 1.2 细节"))
    chunks = _split_ratio(doc)
    assert len(chunks) == 1
    assert chunks[0].section_path == "第一章 > 1.1 概述"  # 合并块归属首个小节
    assert "细节。" in chunks[0].content


def test_deep_heading_change_splits_when_soft_filled():
    doc = _doc(_text("填" * 600, "第一章 > 1.1"), _text("下一小节。", "第一章 > 1.2"))
    chunks = _split_ratio(doc)  # 600 ≥ 0.55*1000 → 深层也可切
    assert [c.section_path for c in chunks] == ["第一章 > 1.1", "第一章 > 1.2"]


def test_chapter_change_splits_at_global_floor():
    """章级切换只需 min_chunk_ratio 下限：400 字即切；同等填充度若是深层变化则不切（对照）。"""
    doc = _doc(_text("内" * 400, "第一章 > 1.1"), _text("新章内容。", "第二章"))
    assert [c.section_path for c in _split_ratio(doc)] == ["第一章 > 1.1", "第二章"]
    doc_deep = _doc(_text("内" * 400, "第一章 > 1.1"), _text("新节内容。", "第一章 > 1.2"))
    assert len(_split_ratio(doc_deep)) == 1


def test_chapter_change_below_floor_still_merges():
    """章级变化同样受下限约束（chunk_engine 条件 0 作前提的实测结论）：
    FAQ 类短章节连换也合并，防碎片复发。"""
    doc = _doc(_text("短问。", "Q1"), _text("短答。", "Q2"), _text("追问。", "Q3"))
    assert len(_split_ratio(doc)) == 1


def test_entering_first_heading_is_chapter_change():
    """None → 首个标题的出现也算章级变化（标题上下文出现/消失）。"""
    doc = _doc(_text("导语" * 200, None), _text("正文。", "第一章"))
    chunks = _split_ratio(doc)  # 400 ≥ 300 章级阈值 → 切
    assert [c.section_path for c in chunks] == [None, "第一章"]


def test_zero_ratio_hard_mode_splits_deep_changes_too():
    """min_chunk_ratio=0 时章级/深层一律即切（pdf 逐节、pptx 逐页溯源模式不受软阈值影响）。"""
    doc = _doc(_text("甲", "第一章 > 1.1"), _text("乙", "第一章 > 1.2"))
    chunks = _split_ratio(doc, ratio=0.0)
    assert [c.section_path for c in chunks] == ["第一章 > 1.1", "第一章 > 1.2"]


def test_soft_below_min_is_clamped():
    """soft 写得比 min 小也不翻转：max(硬,软) 钳位保证深层不比章级更易切。"""
    doc = _doc(_text("内" * 250, "第一章 > 1.1"), _text("新节。", "第一章 > 1.2"))
    # ratio=0.3（下限 300），soft=0.1：若不钳位 250≥100 会切；钳位后 gate=300，250<300 → 不切
    assert len(_split_ratio(doc, ratio=0.3, soft=0.1)) == 1


def test_soft_boundary_ratio_configurable():
    doc = _doc(_text("内" * 400, "第一章 > 1.1"), _text("新节。", "第一章 > 1.2"))
    assert len(_split_ratio(doc, soft=0.4)) == 2   # 收紧到 0.4：400≥400 → 切
    assert len(_split_ratio(doc, soft=1.0)) == 1   # 放宽到 1.0：400<1000 → 不切


def test_get_splitter_passes_soft_ratio_kwargs():
    """get_splitter 的 **kwargs 透传构造参数，无需接 Settings 也能从装配侧调。"""
    assert get_splitter("heading_aware", soft_boundary_ratio=0.4).soft_boundary_ratio == 0.4


# ==================== 跨节合并块：面包屑行 & section_paths（headers_all） ====================
def test_chapter_merge_inserts_breadcrumb_line():
    """跨章合并：新章首块前插一行新章 section_path，新章标题不再两头缺席。"""
    doc = _doc(_text("章尾内容。", "第一章"), _text("新章开头。", "第二章"))
    chunks = _split_ratio(doc)
    assert len(chunks) == 1
    c = chunks[0]
    assert c.section_path == "第一章"  # 归属仍取首个路径（prepend 行）
    assert c.content == "第一章\n章尾内容。\n\n第二章\n\n新章开头。"


def test_deep_merge_breadcrumb_and_section_paths():
    """深层跨节合并：面包屑只补在切换点一次且只写增量（祖先不重抄）；
    section_paths 仍按完整路径拆段成树。"""
    doc = _doc(
        _text("概述内容。", "第一章 > 1.1 概述"),
        _text("细节内容。", "第一章 > 1.2 细节"),
        _text("更多细节。", "第一章 > 1.2 细节"),
    )
    chunks = _split_ratio(doc)
    assert len(chunks) == 1
    c = chunks[0]
    # 树形：同前缀合并，父级“第一章”只出现一次（不再是两条完整路径）
    assert c.section_paths == [
        {"title": "第一章", "children": [
            {"title": "1.1 概述", "children": []},
            {"title": "1.2 细节", "children": []},
        ]}
    ]
    # 正文：父级“第一章”已在首行 prepend 说过，面包屑只留增量段“1.2 细节”
    assert c.content == "第一章 > 1.1 概述\n概述内容。\n\n1.2 细节\n\n细节内容。\n\n更多细节。"
    assert c.content.count("第一章") == 1  # 全文节标题不在正文里重复第二遍
    body = c.content.removeprefix("第一章 > 1.1 概述\n")
    assert body.index("概述内容") < body.index("1.2 细节") < body.index("细节内容")
    assert body.count("1.2 细节") == 1  # 同节多个块只补一次面包屑


def test_breadcrumb_chains_deltas_level_by_level():
    """逐层往下钻：每条面包屑只相对上一条取增量，正文形成可递推还原的增量链。"""
    doc = _doc(
        _text("甲。", "第一章 > 1.1"),
        _text("乙。", "第一章 > 1.2"),
        _text("丙。", "第一章 > 1.2 > 1.2.1"),
    )
    c = _split_ratio(doc)[0]
    assert c.content == "第一章 > 1.1\n甲。\n\n1.2\n\n乙。\n\n1.2.1\n\n丙。"


def test_breadcrumb_falls_back_to_full_path_when_no_delta():
    """小节退回上级（“第一章 > 1.1”→“第一章”）无增量可写：面包屑退回完整路径，
    否则“层级已收窄”这个信号就彻底消失（会被误读为还在 1.1 里）。"""
    doc = _doc(_text("小节内容。", "第一章 > 1.1"), _text("章级内容。", "第一章"))
    c = _split_ratio(doc)[0]
    assert c.content == "第一章 > 1.1\n小节内容。\n\n第一章\n\n章级内容。"


def test_breadcrumb_keeps_full_path_when_prepend_disabled():
    """prepend 关时正文里没有祖先行可依赖，面包屑必须写完整路径（写增量会丢归属）。"""
    doc = _doc(_text("小节一。", "第一章 > 1.1"), _text("小节二。", "第一章 > 1.2"))
    splitter = HeadingAwareSplitter(prepend_section_path=False, min_chunk_ratio=0.3)
    c = splitter.split(doc, chunk_size=1000, chunk_overlap=0)[0]
    assert c.content == "小节一。\n\n第一章 > 1.2\n\n小节二。"


def test_section_paths_none_for_single_path_chunks():
    """未发生跨节合并的常规块：section_paths 保持 None，不重复 section_path 的信息。"""
    doc = _doc(_text("甲内容。", "A"), _text("乙内容。", "B"))
    chunks = _split_ratio(doc, ratio=0.0)  # 硬边界：各自成块，无合并
    assert [c.section_paths for c in chunks] == [None, None]
    doc_same = _doc(_text("一", "A"), _text("二", "A"))
    assert _split_ratio(doc_same)[0].section_paths is None  # 同节多块也不设


def test_no_breadcrumb_in_hard_mode():
    """min_chunk_ratio=0.0 任何边界即切，面包屑无出场机会（正文零污染）。"""
    doc = _doc(_text("章尾。", "第一章"), _text("新章。", "第二章"))
    chunks = _split_ratio(doc, ratio=0.0)
    assert [c.content for c in chunks] == ["第一章\n章尾。", "第二章\n新章。"]


def test_breadcrumb_dropped_when_budget_flushes():
    """面包屑候选记下后正文塞不下先结旧块：面包屑随另起而弃（新块 prepend 已携带归属），
    不悬垂在旧块尾部；fit 检查含面包屑长度——无面包屑 92≤100 可合，含则 125>100 必切。"""
    path_b = "乙" + "节" * 30  # 31 字长路径：20 正文 + 面包屑(33) + 70 正文 > 100
    doc = _doc(_text("甲" * 20, "甲"), _text("乙" * 70, path_b))
    splitter = HeadingAwareSplitter(min_chunk_ratio=0.3, merge_tolerance=0.0)
    chunks = splitter.split(doc, chunk_size=100, chunk_overlap=0)
    assert len(chunks) == 2
    assert chunks[0].content == "甲\n" + "甲" * 20  # 旧块尾无面包屑残留
    assert chunks[1].content.startswith(f"{path_b}\n")
    assert chunks[1].content.count(path_b) == 1  # prepend 即归属，不重复补行


def test_breadcrumb_reanchors_on_path_return():
    """A→B→A 回跳重锚：中间隔着 B 的内容与面包屑，回跳的 A 段落前必须再补一行 A，
    否则会被误读为属于 B（对齐 chunk_engine 标题块每次出现都物理进箱）。"""
    doc = _doc(_text("甲内容。", "A"), _text("乙内容。", "B"), _text("回跳。", "A"))
    c = _split_ratio(doc)[0]
    assert c.content == "A\n甲内容。\n\nB\n\n乙内容。\n\nA\n\n回跳。"
    assert c.section_paths == [
        {"title": "A", "children": []},
        {"title": "B", "children": []},
    ]  # 树由有序去重清单汇成（回跳不重复登记）


def test_section_paths_tree_merges_shared_prefix_across_chapters():
    """跳章又跳节都拢到一块：多根树，父级标题不重复，叶子 children 恒为 []（形态统一）。"""
    doc = _doc(
        _text("一内容。", "第一章 > 1.1"),
        _text("二内容。", "第一章 > 1.2"),
        _text("三内容。", "第二章 > 2.1"),
    )
    c = _split_ratio(doc)[0]
    assert c.section_paths == [
        {"title": "第一章", "children": [
            {"title": "1.1", "children": []},
            {"title": "1.2", "children": []},
        ]},
        {"title": "第二章", "children": [{"title": "2.1", "children": []}]},
    ]


def test_section_paths_tree_lets_parent_also_be_a_leaf():
    """"A" 与 "A > B" 并存：A 既自身带正文又作父节点，不丢“整节属于 A 本身”的信息。"""
    doc = _doc(_text("章级正文。", "A"), _text("小节正文。", "A > B"))
    c = _split_ratio(doc)[0]
    assert c.section_paths == [{"title": "A", "children": [{"title": "B", "children": []}]}]


# ==================== 预算弹性与跨页宽度（chunk_engine 条件 3/4） ====================
def test_merge_tolerance_absorbs_tail_overrun():
    """整块装箱允许超冲到弹性上限：85+40+连接符=127 ≤ 100*1.3 合成一块；tolerance=0 回到切两块。"""
    doc = _doc(_text("字" * 85, "A"), _text("字" * 40, "A"))
    merged = HeadingAwareSplitter(merge_tolerance=0.3).split(doc, chunk_size=100, chunk_overlap=0)
    assert len(merged) == 1
    strict = HeadingAwareSplitter(merge_tolerance=0.0).split(doc, chunk_size=100, chunk_overlap=0)
    assert len(strict) == 2


def test_medium_block_kept_whole_by_tolerance():
    """块长 115 ∈ (chunk_size, 弹性上限]：整体保留，不再拦腰强切；超上限仍按 chunk_size 切。"""
    doc = _doc(_text("字" * 115, "A"))
    assert len(_split(doc, size=100)) == 1  # 默认 tolerance=0.2 → 上限 120
    strict = HeadingAwareSplitter(merge_tolerance=0.0).split(doc, chunk_size=100, chunk_overlap=0)
    assert len(strict) == 2  # 严格预算下 115>100 → 100+15 两片


def test_max_page_span_cuts_wide_chunk():
    """固定版式跨页超宽（且填充达 min_chunk_ratio）→ 结块；max_page_span=0 不限。"""
    doc = _doc(
        ParsedBlock(kind=BlockKind.TEXT, text="一页内容", section_path="A", page_start=1, page_end=1),
        ParsedBlock(kind=BlockKind.TEXT, text="五页内容", section_path="A", page_start=5, page_end=5),
    )
    chunks = HeadingAwareSplitter(min_chunk_ratio=0.3, max_page_span=3).split(
        doc, chunk_size=10, chunk_overlap=0
    )
    assert [(c.page_start, c.page_end) for c in chunks] == [(1, 1), (5, 5)]
    merged = HeadingAwareSplitter(min_chunk_ratio=0.3, max_page_span=0).split(
        doc, chunk_size=10, chunk_overlap=0
    )
    assert len(merged) == 1


def test_continuation_flags_on_splits():
    """表格按行拆/超长回退切：首片 False、续片 True；常规装箱不置（跨节靠 section_paths）。"""
    from chunk_service.parsers._util import to_markdown_table

    grid = [["col_a", "col_b"]] + [[f"r{i}", "x" * 30] for i in range(20)]
    md = to_markdown_table(grid)
    chunks = _split(_doc(_table(md, grid, "表")), size=120)
    assert len(chunks) > 2
    assert chunks[0].is_continuation is False
    assert all(c.is_continuation for c in chunks[1:])

    long_chunks = _split(_doc(_text("字" * 250, "A")), size=100)
    assert [c.is_continuation for c in long_chunks] == [False, True, True]

    plain = _split(_doc(_text("一", "A"), _text("二", "A")), size=100)
    assert plain[0].is_continuation is False


def test_processor_budget_floor_guard():
    """编排层配置事故地板：chunk_size 收敛到 ≥100、overlap ≤ 预算一半；
    切分器纯函数不受此限（单测小预算驱动装箱是合法用法，门槛在装配处）。

    门槛住在 ChunkProcessor（切分那一段）：向量服务不切分，也就无从调预算。
    预算改成 Settings 驱动后，夹取依旧生效：无论值来自默认值、环境变量还是构造参数。
    """
    from chunk_service.processor import ChunkProcessor

    proc = ChunkProcessor(
        None, parser=None, splitter=None, chunk_size=5, chunk_overlap=999,
    )
    assert proc._chunk_size == 100
    assert proc._chunk_overlap == 50


def test_processor_budget_taken_from_settings(monkeypatch):
    """预算真值只在 Settings（构造不留字面量默认值）；显式值仍优先于 Settings。"""
    from common.core.config import settings
    from chunk_service.processor import ChunkProcessor

    monkeypatch.setattr(settings, "chunk_size", 1234)
    monkeypatch.setattr(settings, "chunk_overlap", 300)
    proc = ChunkProcessor(None, parser=None, splitter=None)
    assert (proc._chunk_size, proc._chunk_overlap) == (1234, 300)

    # 夹取住在编排层，与值的来源无关：显式递的坏值同样被夹（5→地板 100，999→半预算 50）
    proc = ChunkProcessor(None, parser=None, splitter=None, chunk_size=5, chunk_overlap=999)
    assert (proc._chunk_size, proc._chunk_overlap) == (100, 50)


def test_shipped_chunk_budget_survives_the_floor():
    """出厂默认必须落在地板与半预算之间：否则 Settings 写的数不是实际用的数，调参形同失灵。

    不经 monkeypatch：读的就是代码里那份默认值（同 pptx 硬边界那条出厂约定）。
    """
    from common.core.config import settings
    from chunk_service.processor import ChunkProcessor

    assert settings.chunk_size >= 100, "预算默认值低于地板：Settings 与实得值从出厂就不一致"
    assert 0 <= settings.chunk_overlap <= settings.chunk_size // 2
    proc = ChunkProcessor(None, parser=None, splitter=None)
    assert proc._chunk_size == settings.chunk_size        # 未被夹取
    assert proc._chunk_overlap == settings.chunk_overlap


# ==================== 索引与计量 ====================
def test_chunk_index_is_contiguous():
    doc = _doc(
        _text("一", "A"),
        _table("| t |\n| --- |\n| v |", [["t"], ["v"]], "B"),
        _text("字" * 250, "C"),
    )
    chunks = _split(doc, size=100, overlap=10)
    assert [c.chunk_index for c in chunks] == list(range(len(chunks)))
    assert all(c.char_count == len(c.content) for c in chunks)
    assert all(c.token_count >= 0 for c in chunks)


def test_empty_blocks_skipped():
    doc = _doc(_text("", "A"), _heading("H", 1, "A"), _text("有内容", "A"))
    chunks = _split(doc)
    assert len(chunks) == 1


def test_page_range_aggregated():
    """pdf 场景：块带页码时 chunk 应聚合 min(page_start)/max(page_end)。"""
    doc = _doc(
        ParsedBlock(kind=BlockKind.TEXT, text="p3", section_path="A", page_start=3, page_end=3),
        ParsedBlock(kind=BlockKind.TEXT, text="p5", section_path="A", page_start=5, page_end=6),
    )
    chunks = _split(doc, size=1000)
    assert len(chunks) == 1
    assert chunks[0].page_start == 3 and chunks[0].page_end == 6


def test_docx_blocks_have_no_page_range():
    """docx 归一后 page_* 为 None，chunk 不应凭空造页码。"""
    chunks = _split(_doc(_text("内容", "A")))
    assert chunks[0].page_start is None and chunks[0].page_end is None


# ==================== 预算与参数校验 ====================
def test_invalid_chunk_size_raises():
    import pytest

    with pytest.raises(ValueError):
        HeadingAwareSplitter().split(_doc(_text("x")), chunk_size=0, chunk_overlap=0)


def test_overlap_clamped_below_size():
    """overlap >= chunk_size 应收敛到 size-1，避免窗口无法推进导致死循环。"""
    chunks = _split(_doc(_text("字" * 150, None)), size=50, overlap=999)
    assert len(chunks) >= 3  # step=1 时切片很多，至少不少于按 step=49 的数量


def test_guard_exhaustion_appends_tail():
    """guard 耗尽路径不丢尾：公开纯函数允许 overlap=size-1（步长退化为 1），
    12000 字超 guard*窗口推进量，最后一段靠尾部硬贴兜底——宁超一片，不丢一字。"""
    from chunk_service.splitters.heading_aware import _slice_with_overlap

    text = "字" * 12000
    pieces = _slice_with_overlap(text, 50, 49)
    # step=1 推进：guard=10000 耗尽时 pos=10000，尾片硬贴 text[10000:]（2000 字）触到尾；
    # 修复前此处静默丢 2000 字——末片会停在 size 长且不达文末。
    assert len(pieces) == 10001
    assert pieces[-1] == text[-2000:]
    assert sum(len(p) for p in pieces) == 10000 * 50 + 2000  # 重叠区照旧存在，只验无丢失


def test_prepend_disabled():
    splitter = HeadingAwareSplitter(prepend_section_path=False)
    chunks = splitter.split(
        _doc(_heading("章", 1, "章"), _text("内容", "章")),
        chunk_size=100,
        chunk_overlap=0,
    )
    assert chunks[0].content == "内容"
    assert chunks[0].section_path == "章"  # 路径仍在独立字段


# ==================== 工厂契约 ====================
def test_get_splitter_factory_dispatch():
    assert isinstance(get_splitter("heading_aware"), HeadingAwareSplitter)
    assert isinstance(svc_get_splitter("heading_aware"), HeadingAwareSplitter)  # 编排侧委托（processor.get_splitter）
    assert "heading_aware" in supported_strategies()
    import pytest

    with pytest.raises(ValueError):
        get_splitter("semantic")  # 未登记策略显式报错


# ==================== 配置链路：Settings → 文件类型 → 护栏比例 ====================
def test_default_ratio_follows_settings(monkeypatch):
    """构造传 None → 读 Settings 全局默认；显式值优先于 Settings。"""
    from common.core.config import settings

    monkeypatch.setattr(settings, "split_min_chunk_ratio", 0.25)
    assert HeadingAwareSplitter().min_chunk_ratio == 0.25
    assert HeadingAwareSplitter(min_chunk_ratio=0.0).min_chunk_ratio == 0.0


def test_resolve_min_chunk_ratio_by_file_type(monkeypatch):
    from common.core.config import settings
    from chunk_service.splitters import resolve_min_chunk_ratio

    monkeypatch.setattr(settings, "split_min_chunk_ratio", 0.3)
    monkeypatch.setattr(settings, "split_min_chunk_ratio_overrides", {"pptx": 0.0})
    assert resolve_min_chunk_ratio("pptx") == 0.0
    assert resolve_min_chunk_ratio(".PPTX") == 0.0   # 键归一化：大小写不敏感、容忍前导点
    assert resolve_min_chunk_ratio("docx") == 0.3    # 未命中覆盖表 → 全局默认
    assert resolve_min_chunk_ratio(None) == 0.3


def test_get_splitter_injects_ratio_by_file_type(monkeypatch):
    """注册表与编排两侧 get_splitter 传 file_type 即按类型注入；显式 kwargs 优先。"""
    from common.core.config import settings

    monkeypatch.setattr(settings, "split_min_chunk_ratio", 0.3)
    monkeypatch.setattr(settings, "split_min_chunk_ratio_overrides", {"pptx": 0.0})
    assert get_splitter("heading_aware", file_type="pptx").min_chunk_ratio == 0.0
    assert get_splitter("heading_aware", file_type="docx").min_chunk_ratio == 0.3
    # 显式 min_chunk_ratio 覆盖类型解析
    assert get_splitter("heading_aware", file_type="pptx", min_chunk_ratio=0.5).min_chunk_ratio == 0.5
    # 编排侧同签名委托
    assert svc_get_splitter("heading_aware", file_type="pptx").min_chunk_ratio == 0.0


def test_shipped_defaults_pptx_hard_boundary():
    """出厂默认（不经 monkeypatch）：pptx 走硬边界保逐页溯源，其余走全局默认。"""
    from common.core.config import settings

    assert settings.split_min_chunk_ratio_overrides.get("pptx") == 0.0
    assert get_splitter(file_type="pptx").min_chunk_ratio == 0.0
    assert get_splitter(file_type="docx").min_chunk_ratio == settings.split_min_chunk_ratio
