"""标题感知切分器：消费 ParsedDocument.blocks，产出 ChunkDraft 序列。

策略（标题分段 + 表格按行拆补表头 + 句子边界回退）：
1. 标题分段：解析阶段已把标题栈拼成每块的 section_path，这里以“块路径变化即结块”实现分段，
   无需重新解析 Markdown 标题层级；chunk 正文前置该路径作为上下文，使标题文本进入嵌入。
2. 表格按行拆分：预算塞不下就先结块；单表超装箱预算（规则 5 弹性上限）时按数据行拆分，
   每个分片自带表头+分隔行（续块补表头，保住列语义），拆分目标仍是 chunk_size。
   解析层表格由 to_markdown_table 渲染，行边界=物理行（首行表头）；
   行是最小不可分单元，单行超预算也整体保留，分片间不做重叠（重复数据行只会污染检索）。
3. 定长回退：单个 TEXT/LIST/CODE 超装箱预算（规则 5 弹性上限）时按 chunk_size 切片，
   优先在句子边界下刀、找不到再硬切；相邻片重叠 chunk_overlap。
4. 分级标题边界（碎块护栏，吸收 chunk_engine 换块条件 0/1/2 的语义）：section_path 变化时，“攒够多少才切”
   取决于变在哪一级——路径首段对应 1 级标题（章，标题栈最底层；无 1 级标题的文档则是全文最浅层级），
   第二、三…第 n 段依次对应 2、3…n 级标题（节/小节/更深层）：
   - 1 级变化 = 硬边界：首段更换（第一章→第二章）、出现（无标题上下文→挂上 1 级）、消失（1 级→无标题）
     都算——主题真的在换，攒到 min_chunk_ratio（全局下限，默认 0.3）即切；
   - 仅 2~n 级变化 = 软边界：1 级不动，只有章内深层标题更替（1.1→1.2）或进出小节（第一章 ↔
     第一章 > 1.1）——低层小标题不代表换主题，要攒到更高的 soft_boundary_ratio（默认 0.55）才切；
   - 未达阈值 → 不切，跨标题继续攒（合并块归属首个 section_path），避免标题密集文档（十几字小节的
     HTML/PPT/FAQ）被切成极小碎片——白耗 embedding、挤占 top-k。代价是新节标题两头缺席（HEADING
     不进正文、prepend 锁首路径），故在切换点插入新节标题作为一行正文（面包屑，
     对齐 chunk_engine“标题块随正文进箱”的效果）：面包屑只写**增量**——与上一节共享的祖先段
     已在正文上一行（prepend 全路径或上一条面包屑）出现过，不重复第二遍（效果同 chunk_engine
     的单层标题行，而非完整路径链）；无增量可写（从深层退回上级，如
     “第一章 > 1.1”→“第一章”）则退回完整路径，宁重复一行也不能让“回到上级”失去信号；
     prepend 关闭时正文里根本没有祖先行，面包屑仍写完整路径。
     块内全部路径有序去重记入
     ChunkDraft.section_paths（headers_all 语义，仅跨节块非空；形态为按 PATH_SEP 拆段、
     共享前缀合并的嵌套树 [{"title":..., "children":[...]}]，同前缀小节不重复父级标题）。
   1 级变化同样受 min_chunk_ratio 约束，不是“换章即切”：不看填充度，FAQ 类“每个问题一个 1 级标题”
   的文档会碎片复发（chunk_engine 把条件 0 设为 1/2 的实测前提即此）。
   min_chunk_ratio 构造默认 None=跟随 Settings（split_min_chunk_ratio=0.3），按文件类型的差异化由装配层
   解析注入（get_splitter(file_type=...)，pptx 默认 0.0 保逐页溯源）；传 0.0 时 1 级/深层阈值一并归零，
   任何一级标题变化即切，回到严格“一 chunk 一主题”的硬边界模式。
5. 预算弹性与跨页宽度（吸收 chunk_engine 条件 3/4）：整块装箱塞不下 chunk_size 不急着结块，
   容忍到 chunk_size*(1+merge_tolerance)（默认 0.2）再下刀——减少块数与尾部人工切断；但
   超长单块强制切的目标仍是 chunk_size（弹性只给整块装箱，不给人工切割等比放大）。
   单块跨页宽度超 max_page_span（默认 3 页）且填充已达 min_chunk_ratio 时同样结块，
   防“引用第 3~17 页、无定位价值”的跨页大块；无页码格式（docx/txt）自然 no-op。
   两者均为纯构造参数（get_splitter 的 **kwargs 可透传）：tolerance=0 回到严格预算，
   max_page_span=0 不限跨页。

【架构决策：chunk_overlap 只用于超长回退，常规块间绝不做重叠，勿误改】
overlap 的本质是给“被强行切断的连续语义”买保险，而本切分器的常规边界全是天然语义边界：
section_path 变化是主题分裂点，预算结块切在段落/块之间——解析层已保证块内完整、块间自足，
没有任何语义在块间断裂，重叠只能整段复制内容。代价却是实打实的：近重复向量挤占 top-k、
稀释检索多样性（参照：chunk_engine 的跨页桥接块曾因 23% 冗余而默认关停）、embedding/存储成本翻倍。
边界处的上下文悬垂另有更便宜的解法：prepend_section_path 把标题链前置进每个 chunk（结构重叠
而非内容重叠）。若将来实测跨块衔接丢信息（如“如下表所示：”与表分家），升级路径是检索侧按
chunk_index±1 邻接扩展（parent-document/window retrieval，零入库成本），而不是回头加块间重叠。
唯一真正人造切割点的地方 overlap 才在岗：单块超预算的回退切片（句子边界对齐）；TABLE 分片补
表头同理——表格需要的“上下文保险”是列语义，不是重复数据行。

约定：纯函数、无 IO、无格式分支（只认 BlockKind 与 section_path）；chunk_index 全文档连续；min_chunk_ratio 默认 None
＝读 Settings.split_min_chunk_ratio（代码默认 0.3，按类型覆盖在装配层 resolve_min_chunk_ratio 解析），传 0.0 可恢复严格
“一 chunk 一主题”；soft_boundary_ratio 刻意不接 Settings（与 min_chunk_ratio 的不对称是有意的分层，非遗漏）：
它的生效本就叠在 min_chunk_ratio 之上（仅后者>0 时参与、按 max(硬,软) 钳位），按类型的粗粒度诉求已由
 overrides 表表达（某类型要“少切”就抬高全局 soft，要“逐页溯源”就置 min=0 整体转硬边界，pptx 即此例）；
而 soft 的类型级覆盖会经钳位静默落到“不低于该类型 min”的不确定值，是可配置但不可预期的假开关。
真有需求时在装配层走 get_splitter(**kwargs) 透传（已测），不单为假想需求扩 Settings 面。页码对每块 page_start/page_end 做 min/max 聚合透传（docx 恒 None，pdf 等固定版式才有值）。
token_count 为粗略估算（CJK 逐字 + 其余按 4 字符折 1 token），编排层拿到 Embedding API 的真实 usage 后可覆盖。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.core.config import settings
from app.core.parsers._util import PATH_SEP
from app.services.document_processor import (
    BlockKind,
    ChunkDraft,
    ParsedDocument,
    TextSplitter,
)

# 句子结束符（中英文）：超长回退切片时优先在这些字符后下刀，避免把句子拦腰截断
_SENTENCE_END = "。！？；!?;…"


@dataclass(slots=True)
class _Piece:
    """chunk 累加器里的一个文本片段，携带页号范围（聚合透传）与所属节路径（收集 section_paths）。

    面包屑 piece 的 text 是相对上一节的增量段，path 仍存完整路径（供 section_paths 拆段）。
    """

    text: str
    page_start: int | None = None
    page_end: int | None = None
    path: str | None = None


class HeadingAwareSplitter(TextSplitter):
    """按标题分段、表格按行拆（续块补表头）、超长句子边界回退的切分器。"""

    def __init__(
        self,
        *,
        prepend_section_path: bool = True,
        min_chunk_ratio: float | None = None,
        soft_boundary_ratio: float = 0.55,
        merge_tolerance: float = 0.2,
        max_page_span: int = 3,
    ) -> None:
        # 是否把 section_path 前置进 content（给嵌入补上下文）；路径本身也单独存列，二者不冲突。
        self._prepend = prepend_section_path
        # 碎块护栏比例：None=读 Settings.split_min_chunk_ratio（不写死默认）；显式值优先，0.0=关闭（硬边界）。
        # 按文件类型的差异化在装配层解析（core.splitters.resolve_min_chunk_ratio），切分器只接纯参数。
        if min_chunk_ratio is None:
            min_chunk_ratio = settings.split_min_chunk_ratio
        self._min_chunk_ratio = max(0.0, min(1.0, float(min_chunk_ratio)))
        # 深层（章级以下）标题变化的结块阈值：低层小标题不值得低填充就切，要求比硬边界更满；
        # 只在 min_chunk_ratio>0 时参与决策；生效时按 max(硬, 软) 钳位，避免两参数大小写反后深层比章级还易切。
        # 故意保持纯构造参数不接 Settings（理由见模块 docstring），需按类型调时走 get_splitter **kwargs 透传。
        self._soft_boundary_ratio = max(0.0, min(1.0, float(soft_boundary_ratio)))
        # 预算弹性（chunk_engine 条件 3）：整块装箱允许超冲到 chunk_size*(1+此值) 才结块，
        # 把 "115 字块切成 100+15" 这类尾部碎片换成一整块；0=关闭（塞不下即切）。
        self._merge_tolerance = max(0.0, float(merge_tolerance))
        # 跨页宽度上限（chunk_engine 条件 4）：单 chunk 页跨度超过此值即结块（需填充达
        # min_chunk_ratio，与标题边界同一门槛——低填充碎块优先合并不优先截页）；0=不限。
        self._max_page_span = max(0, int(max_page_span))

    @property
    def min_chunk_ratio(self) -> float:
        """章级边界结块阈值（0.0=硬边界模式）；供装配后的日志/测试/诊断回读。"""
        return self._min_chunk_ratio

    @property
    def soft_boundary_ratio(self) -> float:
        """深层边界生效阈值（已钳位为不低于 min_chunk_ratio）；供诊断回读。"""
        return max(self._min_chunk_ratio, self._soft_boundary_ratio)

    @property
    def merge_tolerance(self) -> float:
        """预算弹性比例（0=严格不超 chunk_size）；供装配后的日志/测试/诊断回读。"""
        return self._merge_tolerance

    @property
    def max_page_span(self) -> int:
        """单 chunk 跨页宽度上限（0=不限）；供诊断回读。"""
        return self._max_page_span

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

        # 先把 blocks 归约成 (section_path, 片段列表, 是否续片) 的原始 chunk；正文/长度/页码在成稿时统一算
        raw: list[tuple[str | None, list[_Piece], bool]] = []
        # 预算弹性上限（chunk_engine 条件 3）：只作用于整块装箱的 fit 判定与“是否算超长强切”的
        # 门槛；强切目标仍是 chunk_size，人工切割不随弹性放大。
        max_allowed = max(chunk_size, int(chunk_size * (1 + self._merge_tolerance)))
        buf: list[_Piece] = []
        buf_len = 0
        buf_path: str | None = None   # 当前块记录的路径（取首块归属）
        last_path: str | None = None  # 上一块的路径，用于判断 section_path 是否变化
        crumb: tuple[str, str] | None = None  # 待补的面包屑 (完整路径, 增量文本)；逐块重估，入 buf 时消费

        def flush() -> None:
            nonlocal buf, buf_len, buf_path
            if buf:
                raw.append((buf_path, buf, False))  # 常规装箱不是续片（跨节信息由 section_paths 自声明）
                buf, buf_len, buf_path = [], 0, None

        def add(piece: _Piece, path: str | None) -> None:
            nonlocal buf_len, buf_path
            if not buf:
                buf_path = path  # 新块以首个 piece 的路径归属
            piece.path = path  # 成稿时据此收集块内 section_paths（headers_all 语义）
            buf_len += len(piece.text) + (2 if buf else 0)  # 2="\n\n" 连接开销
            buf.append(piece)

        def add_body(piece: _Piece, path: str | None) -> None:
            """常规入 buf 包装：跨节合并未下刀时，先在新节首个正文 piece 前补一行面包屑。

            面包屑只在 buf 非空时补（旧块已因预算/表格另起 flush 时，新块自己的
            prepend 行已携带归属，再补就是重复）；长度计入预算（调用方 fit 检查含 extra）。
            piece 文本用增量（不重复祖先），但 path 用**完整路径**——成稿时 section_paths
            树据此拆段，给增量就会凭空多出一个根节点。
            """
            nonlocal crumb
            if buf and crumb:
                add(_Piece(crumb[1]), crumb[0])
            crumb = None
            add(piece, path)

        for block in doc.blocks:
            # HEADING 只作分段上下文（已落在各块 section_path），不单独成块；空文本跳过
            if block.kind is BlockKind.HEADING or not block.text:
                continue
            crumb = None  # 面包屑仅对“本块触发跨界合并且未结块”有意义，逐块重置

            # 路径变化 → 候选结块（分级标题边界，chunk_engine 条件 0/1/2 语义）：
            #   硬边界模式（ratio<=0，pptx 逐页/pdf 逐节等）：任何变化即切，阈值恒为 0；
            #   章级变化（首段更换/出现/消失）：攒到 min_chunk_ratio 即切；
            #   深层变化（首段未动）：要攒到 soft_boundary_ratio 才切，低层小标题不驱动低填充结块；
            #   未达阈值 → 不切，跨标题继续攒（合并块归属首个 section_path）。
            if buf and last_path != block.section_path:
                if self._min_chunk_ratio <= 0:
                    flush()
                else:
                    gate = (
                        self._min_chunk_ratio
                        if _is_chapter_change(last_path, block.section_path)
                        else self.soft_boundary_ratio
                    )
                    if buf_len >= chunk_size * gate:
                        flush()
                    elif block.section_path:
                        # 护栏放行跨界合并：HEADING 不进正文、prepend 锁首路径，新节标题
                        # 两头缺席——记下切换点，入 buf 前插一行新节标题（面包屑）。
                        # 路径消失（新 path=None）无可插；A→B→A 回跳也要重锚——prepend 行在
                        # 块头、中间隔着 B 的内容与面包屑，不补行回跳内容会被误读为属于 B
                        # （chunk_engine 的标题块每次出现都物理进箱，同理）。
                        # 正文里已有祖先行（上一块的全路径就在本块内），本行只写增量；
                        # prepend 关时正文无祖先行，只能写完整路径（last_path 即上一块归属）。
                        shown = (
                            _crumb_delta(last_path, block.section_path)
                            if self._prepend
                            else block.section_path
                        )
                        crumb = (block.section_path, shown)

            # 跨页宽度上限（chunk_engine 条件 4）：从块首页到本块末页超跨度且填充达下限 → 结块。
            # 与标题边界同样受 min_chunk_ratio 门槛——低填充时优先继续攒而不是截出更小的片；
            # 无页码格式（page_* 恒 None）自然不触发。
            if (
                buf
                and self._max_page_span > 0
                and buf_len >= chunk_size * self._min_chunk_ratio
            ):
                span_lo = buf[0].page_start
                span_hi = block.page_end if block.page_end is not None else block.page_start
                if (
                    span_lo is not None
                    and span_hi is not None
                    and span_hi - span_lo + 1 > self._max_page_span
                ):
                    flush()
            last_path = block.section_path
            piece = _Piece(block.text, block.page_start, block.page_end)
            extra = len(crumb[1]) + 2 if crumb else 0  # 面包屑占用的预算（含 "\n\n"，按增量长度计）

            if block.kind is BlockKind.TABLE:
                if len(piece.text) > max_allowed:
                    # 超大表格：按行拆分，每个分片自带表头（不与正文混装）；
                    # 首片 False、续片 True——引用拼装可据 is_continuation 缝合半截表。
                    flush()
                    for i, seg in enumerate(_split_table_by_rows(piece.text, chunk_size)):
                        raw.append((block.section_path, [
                            _Piece(seg, block.page_start, block.page_end, path=block.section_path),
                        ], i > 0))
                else:
                    if buf and buf_len + 2 + extra + len(piece.text) > max_allowed:
                        flush()
                    add_body(piece, block.section_path)
                continue

            # TEXT/LIST/CODE：单块超弹性上限 → 句子边界优先的回退切片（带重叠，目标 chunk_size）；
            # 落在 (chunk_size, max_allowed] 的中等块整体保留，不再拦腰强切
            if len(piece.text) > max_allowed:
                flush()
                for i, seg in enumerate(_slice_with_overlap(piece.text, chunk_size, chunk_overlap)):
                    raw.append((block.section_path, [
                        _Piece(seg, block.page_start, block.page_end, path=block.section_path),
                    ], i > 0))
                continue

            # 常规追加：超过弹性预算才结块（预算含待补的面包屑行，避免补完静默超预算）
            if buf and buf_len + 2 + extra + len(piece.text) > max_allowed:
                flush()
            add_body(piece, block.section_path)

        flush()

        return [_to_draft(i, path, pieces, cont, self._prepend) for i, (path, pieces, cont) in enumerate(raw)]


# ==================== 内部工具 ====================
def _chapter_of(path: str | None) -> str | None:
    """section_path 的首段＝所属章级标题；None=无标题上下文。分隔符与解析层 join_path 同源（PATH_SEP）。

    容错说明：标题文本本身含 " > " 时首段会切多截，后果仅是把深层变化误判为章级（阈值放宽一档、
    更早结块），方向保守可接受，不为此引入结构化路径。
    """
    return path.split(PATH_SEP, 1)[0] if path else None


def _is_chapter_change(old: str | None, new: str | None) -> bool:
    """section_path 变化是否到达章级：首段不同（含 无标题↔有标题 的出现/消失）。

    同章内进入/离开小节（如 `第一章` ↔ `第一章 > 1.1`）首段不变，属深层软边界。
    """
    return _chapter_of(old) != _chapter_of(new)


def _cut_point(text: str, start: int, limit: int, floor: int) -> int:
    """在 [floor, limit) 内找最靠后的句子/换行/空格边界，找不到则硬切于 limit。"""
    best = -1
    for ch in _SENTENCE_END:
        pos = text.rfind(ch, floor, limit)
        if pos > best:
            best = pos
    if best >= floor:
        return best + 1
    nl = text.rfind("\n", floor, limit)
    if nl >= floor:
        return nl + 1
    sp = text.rfind(" ", floor, limit)
    if sp >= floor:
        return sp + 1
    return limit


def _slice_with_overlap(text: str, size: int, overlap: int) -> list[str]:
    """把超长文本切成 <=size 左右的片段：优先在句子边界下刀，[floor, size] 内无边界才硬切。

    - floor=size*0.55：允许最短片段不少于半预算，避免切出过小碎片。
    - overlap>0 时，下一片段从切点回退 overlap 起（可能在句中，纯为上下文衔接）。
    - 与旧定长切片向后兼容：文本无句末符/换行/空格时，切点恒等于 limit，退化为定长窗口。
    size>0 由调用方保证。
    """
    n = len(text)
    if n <= size:
        return [text]
    out: list[str] = []
    pos = 0
    floor_offset = int(size * 0.55)
    guard = 0
    while pos < n and guard < 10000:
        guard += 1
        limit = min(pos + size, n)
        if limit >= n:
            out.append(text[pos:])
            pos = n  # 标记已消费到尾，不再走尾部兜底
            break
        cut = _cut_point(text, pos, limit, pos + floor_offset)
        if cut <= pos:
            cut = limit
        out.append(text[pos:cut])
        nxt = cut - overlap if overlap > 0 else cut
        if nxt <= pos:
            nxt = cut
        pos = nxt
    if pos < n:
        # 仅 guard 耗尽可达（极端 overlap≈size-1 时步长退化为 1）：硬贴尾巴。
        # 无损性优先于窗口预算——宁超一片，不丢一字（编排层已将 overlap 夹到 size//2，
        # 正常走不到这里；切分器作为公开纯函数不自带这道地板，故在此兜底）。
        out.append(text[pos:])
    return out


def _split_table_by_rows(text: str, size: int) -> list[str]:
    """超大 Markdown 表按行拆分：每个分片重复表头+分隔行，保住续块的列语义。

    前提：解析层所有 TABLE 都经 to_markdown_table 渲染（单元格内换行已折为空格），
    故第 0 行=表头、第 1 行=分隔线、其后每物理行一条数据行；行是最小不可分单元，
    单行超预算也整体保留。行数不足以拆（无数据行）时返回原文整体。
    """
    lines = text.splitlines()
    if len(lines) <= 2:  # 只有表头/分隔线（或非规范短表），不可拆
        return [text]
    head = "\n".join(lines[:2])
    head_len = len(head) + 1  # +1 = 表头到首个数据行的换行
    parts: list[str] = []
    cur: list[str] = []
    cur_len = head_len
    for line in lines[2:]:
        if cur and cur_len + 1 + len(line) > size:  # 塞不下：先结片，续片另起表头
            parts.append(f"{head}\n" + "\n".join(cur))
            cur, cur_len = [line], head_len + len(line)
        elif cur:
            cur.append(line)
            cur_len += 1 + len(line)
        else:
            cur.append(line)
            cur_len += len(line)
    if cur:
        parts.append(f"{head}\n" + "\n".join(cur))
    return parts or [text]


def _crumb_delta(prev_path: str | None, new_path: str) -> str:
    """面包屑只写增量：剥掉与上一节共享的祖先段（那些标题正文里刚刚出现过，不重复）。

    “第一章 > 1.1”后接“第一章 > 1.2”，正文写 `1.2` 就足够定位（效果同 chunk_engine
    的单层标题行）：读者/模型顺着上一行已知道现在在“第一章”，重复一遍只费预算与 token。
    剩下为空时（新路径是旧路径的前缀，即从小节退回上级）无增量可写，退回完整路径：
    宁重复一行，也不能让“层级已收窄”这个信号彻底消失。
    标题文本含 PATH_SEP 时拆段会错位，后果只是面包屑多写/少写一段（与 _chapter_of 同源容错）。
    """
    if not prev_path:
        return new_path
    old_segs = prev_path.split(PATH_SEP)
    new_segs = new_path.split(PATH_SEP)
    i = 0
    while i < len(old_segs) and i < len(new_segs) and old_segs[i] == new_segs[i]:
        i += 1
    rest = new_segs[i:]
    return PATH_SEP.join(rest) if rest else new_path


def _build_section_tree(paths: list[str]) -> list[dict[str, Any]]:
    """有序去重的扁平路径清单 → 共享前缀合并的嵌套树（多根，供展示侧递归渲染）。

    节点形态固定两键：``{"title": 单级标题（不含上级前缀）, "children": [...]}``，叶子
    children 为 ``[]``（形态统一，消费方不必区分叶子/内部节点）。拆段依据 PATH_SEP。
    两处有意取舍：
    - 标题文本本身含 " > " 时会多出一层幻影节点（与 _chapter_of 同一容错，方向保守）；
    - 同父下重名小节归并为同一节点——树表达层级结构，不表达出现次数（A→B→A 回跳
      在 ordered-dedup 清单里已不重复登记，到树里仍只一个 A 节点）。
    任何层均可挂叶：["A", "A > B"] 合成一个带子节点的 A，不会丢“整节属于 A 本身”的信息。
    """
    roots: list[dict[str, Any]] = []
    index: dict[tuple[str, ...], dict[str, Any]] = {}
    for path in paths:
        parent_children = roots
        chain: list[str] = []
        for title in path.split(PATH_SEP):
            title = title.strip()
            if not title:  # 空段（奇怪源文）直接跳过，不往树里塞空节点
                continue
            key = tuple(chain + [title])
            node = index.get(key)
            if node is None:
                node = {"title": title, "children": []}
                index[key] = node
                parent_children.append(node)
            parent_children = node["children"]
            chain.append(title)
    return roots


def _to_draft(
    index: int,
    path: str | None,
    pieces: list[_Piece],
    continued: bool,
    prepend: bool,
) -> ChunkDraft:
    body = "\n\n".join(p.text for p in pieces if p.text)
    content = f"{path}\n{body}" if (prepend and path) else body
    starts = [p.page_start for p in pieces if p.page_start is not None]
    ends = [p.page_end for p in pieces if p.page_end is not None]
    # 先按出现顺序去重收集扁平路径（chunk_engine headers_all 语义），成稿时再汇成树；
    # 单节块无额外信息（树只会重复 section_path），留 None。
    seen: set[str] = set()
    all_paths: list[str] = []
    for p in pieces:
        if p.path and p.path not in seen:
            seen.add(p.path)
            all_paths.append(p.path)
    return ChunkDraft(
        chunk_index=index,
        content=content,
        char_count=len(content),
        token_count=_estimate_tokens(content),
        section_path=path,
        section_paths=_build_section_tree(all_paths) if len(all_paths) > 1 else None,
        is_continuation=continued,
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
