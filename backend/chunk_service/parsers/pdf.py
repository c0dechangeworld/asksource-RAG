"""PDF 解析器：页级路由 → 版面分析 → 内容图 图注/OCR/VLM 分级漏斗。

【全流程】（parse 驱动；CPU 重活集中在 _extract，线程内一次遍历完成）

    ① 文档级成本闸门 is_scanned_pdf()：头中尾抽样投票，只回答"要不要为这篇预留
       视觉预算"，不是页级路由依据（路由在②，见判定区注释）。
    ② 页级路由（_extract，每页三选一）：
       a. 无文字层 + 挂图            → 扫描页：整页渲染 PNG 交 VisionExtractor；
       b. 文字层 <50 字 + 大居中图    → 准扫描页（图是正文载体）：同样整页交 VLM；
          （面积≥30% 且中心偏移≤5%页宽；未注入提取器时退回 c，不炸止血路径）
       c. 其余页                     → 文字层走 pymupdf4llm 版面分析（标题推断/表格归一）；
          引擎内置的图像 OCR 显式关闭（use_ocr=False）：图内文字不进正文流，图像内容
          一律交给 ⑥⑦ 漏斗（带来源、可观测、只消化一次）。
    ③ 混合页内容图筛选（c 类页上的图片，fitz 层完成、不碰版面引擎）：
       bbox∩页面积 ≥3% 且最短边 ≥60pt 才算内容图（最短边 ≥100pt 免面积比——宽版面
       方形徽标的占比会被稀释）；同 xref **固定位置**跨 >2 页才是页眉/logo，判装饰整体跳过；
       去重按 (xref, 位置)：同图同位只处理一次，同素材不同位置（封面徽标/环绕示例图）
       各自成候选——代价是同图多次 OCR，VLM 仍受字数/表注闸控制。
    ④ 图注锚定（D2，_nearest_caption）：在候选图下方/上方就近找图注行
       （图/表/Figure/Table，带编号或"前缀+空白+标题"的无编号形态）。
       图注在文字层里——免费、可检索，即使不开 OCR/VLM，
       占位块也能凭图注被"写入流程"这类查询召回。
    ⑤ 裁剪渲染：内容图 @150dpi 渲染 clip PNG。仅在 OCR 或 VLM 至少注入其一时发生
       （纯止血路径零渲染开销）。
    ⑥ OCR（可选，chunk_service/ocr.py.RapidOcrEngine）：对全部内容图跑——识别文本
       直接拼进 IMAGE 块服务召回；有效字数 <阈值 的图就停在这里（零付费）。
    ⑦ VLM 升级（可选，VisionExtractor）：两种触发，满足其一即付费结构化——
       a) 表注短路：图注以"表/图表/Table"开头（含无编号）→ 无条件升级（表格是 OCR 文字流里
          行列坍塌最重的一类，字数少不代表结构增量小，不应走字数闸）；
       b) 字数闸门：OCR 有效字数 ≥ vlm_trigger_min_chars（截图类"文字在图里"）。
       产物与文本页走同一条 md_lines_to_blocks 归一路径。
    ⑧ 位置还原：版面分析开 write_images=True，pymupdf4llm 会按 GNN 阅读序在 markdown
       中内联独立成行的 ![](路径) 标记（实测标记行恰好落在原图在正文中的位置）；
       _extract 记录每页 (行号, 像素尺寸) 后把标记行置空并立即清空临时目录（落盘文件
       只为拿行位置，内容无用）；parse 把候选与标记对齐（_pair_markers），OCR/VLM
       产物插到标记行位置而非页尾——图文在 chunk 流中恢复相邻。对齐失败退页尾追加（旧行为）。

【内容图分级行为表】（⑥⑦ 的组合语义；扫描页/准扫描页不受此表约束，恒整页）

    extractor │ ocr │ 行为
    ──────────┼─────┼──────────────────────────────────────────────
    无        │ 无  │ 占位块：图注（或占比陈述），绝不编造内容；表注图另标"待结构化"
    无        │ 有  │ 图注 + OCR 文本；字数超阈或表注再标"待结构化"（将来的重摄清单）
    有        │ 无  │ 全部候选送 VLM（止血期旧契约）；每张先落一条 IMAGE 来源块（图注/占比）再跟 VLM 结构化内容
    有        │ 有  │ 超阈或表注才送 VLM（同样先落 IMAGE 来源块）；其余停在 OCR 文本 —— VLM 成本天花板

【已知局限】（记账，勿默认真理）
    - 只认栅格图：矢量绘图（PDF 路径/线条画的流程图）对 get_image_info 不可见，
      整页矢量插图会被当普通文本页漏掉。检测可用 get_drawings()，未实现。
    - OCR 输出是文字流，无版面/关系（框线、箭头、行列对应全丢）——这正是超阈图
      值得升级 VLM 的原因；未超阈图的检索质量就只有"标签袋"水平。
    - 图注识别覆盖中英常见前缀（带编号/无编号两形态）；无编号形态依赖前缀后的空白做
      护栏，正文句首被 justified 排版伪插入空白时可能误锚（占位块最多是错把首行当图注，
      不编造内容）；无图注、图注在侧边或跨栏合并成段的排版仍退化为占比陈述占位
      （不影响 OCR/VLM 路径）。
    - 图片 bbox 重叠面积 50% 阈是近似（与 is_scanned_pdf 的覆盖率同款取舍）。
    - 标记对齐是启发式：GNN  picture box 与栅格实例非一一对应（高亮碎片也会成标记、
      框尺寸可失真），数量不等时靠宽高比单调贪心，配不上的候选仍页尾追加；多栏
      版面下阅读序由 GNN 保证，单栏下退化风险仅在标记数≠候选数时存在。
    - 准扫描页整页 VLM 会丢弃（本就很薄的）文字层：页码/图注碎片可能不见，
      由 VLM 输出通常包含图中文字兜底。
    - chunks 仍是一次性全量产出（版面引擎需全文上下文）：分批喂引擎可再压峰值，
      代价是跨页版面判断（标题层级/页眉识别/跨页表格）未实测，不动。

组合路线（不重复造轮子）：
- 文本页：pymupdf4llm.to_markdown(page_chunks=True) 自带版面分析（字号/锚点推断标题
  层级、表格归一成 GFM 管道表），产出与手写 md 同构的 Markdown。
- 归一：所有 Markdown（版面推断/视觉提取）统一喂 md_lines_to_blocks，跨页共享同一
  标题栈，每块回填 page_start=page_end=真实物理页码 → PaginationKind.PHYSICAL。
  例外：候选图（⑦）的转写产物用一次性局部栈——图内标题只描述图内部，不进文档标题树。
- 噪声过滤（版面分析产物与真实书实测出的五类，规则区 A/B/C/D/E 有详注）：A 页眉/页脚/
  页码靠页边跨页重复检测置空；B 句号结尾的假标题行降级为段落；C 同页成串的纯数字
  碎块（Word 行号进文字层）在块级删除；D 双栏换行被劈成两半的同级标题行合并续接；
  E 封面页与 PDF 元数据 title 同文的标题行降级（文档名被封面字号推成顶级标题）。
- 未注入提取器的扫描页抛 ScannedPageError，绝不静默丢页；纯空白页跳过不报错。
- 中间产物生命周期（内存契约）：整页 PNG 仅在提取器在场时渲染（无人消费不烧字节），
  逐页消费后即 pop；裁剪图按 cid 取出即弃——两者驻留都不随页数/候选数累积。
  路由判据因此与字节解耦：_extract 额外返回 routed（整页路由页号集合）。
- fitz/pymupdf4llm 是 CPU 密集的同步调用（layout 引擎含模型推理），统一 asyncio.to_thread
  移出事件循环，避免阻塞 2C4G 单机上的请求处理。
- 加密/损坏的 PDF 显式抛 ValueError，交编排层置 status=failed。
- 耗时观测：每个阶段完成即打一行 INFO 进度（前缀 "▶"，带该步耗时与累计秒——摄取是
  分钟级长任务，日志要当进度条用）；末尾再一条分阶段汇总（延迟导入/开文档/版面/
  页情收集/路由/整页VLM/OCR/候选VLM/归一），作 2C4G 容量与阈值调参的实测依据。
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import shutil
import tempfile
import time
from typing import TYPE_CHECKING, Any

from common.core.config import settings
from chunk_service.parsers._util import join_path
from chunk_service.parsers.md import md_lines_to_blocks
from common.core.ingest_contract import (
    BlockKind,
    DocumentParser,
    DocumentSource,
    PaginationKind,
    ParsedBlock,
    ParsedDocument,
    ScannedPageError,
)

if TYPE_CHECKING:
    from common.core.ingest_contract import OcrEngine, VisionExtractor

logger = logging.getLogger(__name__)


# ==================== 混合页内容图筛选规则（③） ====================
# 目标：只把"可能携带正文信息"的图送进 OCR/VLM 漏斗，装饰图与公式小图不进清单（免污染 chunk）。
# 阈值定稿（真实语料实测）：面积线 3%→8% 在整书上只差 1 张（技术书插图多为大图），真正
# 卡量的是短边线：100→60pt 约 +27 张（细节切图/小图表）——OCR 免费消化，VLM 仍有字数闸。
# 下限不敢再放：Word 导出件里图表纹理会伪装成成百张 8.8×4.4pt 的"图"，短边线就是挡它的。
_IMG_AREA_RATIO_MIN = 0.03   # bbox 与页面交集面积 < 页面积 3% → 行内公式图/小装饰，丢弃
_IMG_MIN_SIDE_PT = 60.0      # bbox 最短边 < 60pt（≈2.1cm）→ 非内容图（含公式条带/纹理伪图）
_IMG_SIDE_EXEMPT_PT = 100.0  # 最短边 ≥100pt 免面积比：宽版面页的方形徽标/插图占比被稀释
                             # （实测 113²pt 徽标在 790pt 宽页上仅 1.9%，却明显是内容图）
_IMG_DECOR_MAX_PAGES = 2     # 同一 xref 固定位置跨 > 2 页出现 → 页眉/页脚 logo，整体跳过
                             # （位置不一致=内容复用，不走装饰，见③）
_INLINE_DPI = 150            # 内容图裁剪渲染 DPI（喂 OCR/VLM 够用，远低于整页扫描）

# ==================== 准扫描页路由规则（②b） ====================
# "大且水平居中"= 图主导整页版面的空间显著性证据，叠加文字层薄闸门（复用 _PAGE_TEXT_MAX）
# 才判整页 VLM——只有空间显著性会误伤"两段正文夹一张大居中架构图"的真·文字页
# （真实书实测 15/341 页），文字层是白拿的精确事实，不该被转写替代。
_FULLPAGE_IMG_RATIO_MIN = 0.30   # 图面积占页 ≥30% 才算"主导版面"
_FULLPAGE_CENTER_OFF_MAX = 0.05  # 图水平中心与页中心偏移 ≤5% 页宽才算"居中排版"

# ==================== 图注锚定规则（④） ====================
# 中英常见图注前缀（图 3-2 / 表2 / Figure 12 / Fig. 4.3 / Table 1-1），两种形态都认：
#   带编号：前缀+数字；无编号：前缀+空白+标题（如 "图 季度营收趋势柱状图"——Word
#   自动编号 SEQ 域不写进文字层，提取出来就是前缀与标题直接相连或空白分隔）。
# 无编号形态靠空白做护栏：正文句首的"图中所示""图片锚定"等前缀后无空白，不会误认；
# 代价是 justified 排版偶尔在"图 片…"中插入的伪空白可能误锚，由几何/长度条件另行兜住。
# 命中即说明"这张图有正文身份"，图注文本拼进 IMAGE 块首行服务召回。
_CAPTION_RE = re.compile(
    r"^(?:[图表](?:\s*\d|\s+\S)|(?:fig(?:ure)?|table)\.?(?:\s*\d|\s+\S))", re.IGNORECASE
)
# 表注短路（⑦a）："表/图表/Table"开头的图按表格对待（含无编号形态），不等 OCR 字数闸即升级 VLM。
# 表格图的字数可能很少（两列短词），但行列对应恰恰是 OCR 文字流唯一丢不起的东西。
# 注："图表"前缀归入表（中文语料里"图表"多指统计图表，同样吃结构还原）。
_TABLE_CAPTION_RE = re.compile(
    r"^(?:表(?:\s*\d|\s+\S)|图表(?:\s*\d|\s+\S)|table\.?(?:\s*\d|\s+\S))", re.IGNORECASE
)
_CAPTION_MAX_LEN = 120       # 图注是短行；超长的多半是正文段落误入（或被合并的 block）
_CAPTION_MAX_GAP = 30.0      # 与图片 bbox 的垂直间隙上限（pt）
_INLINE = ("​", "‌", "‍", "﻿")  # 零宽字符：PDF 内嵌字体常见的隐形噪声，计数时剔除

# ⑧ pymupdf4llm write_images 的行内图片标记（独立成行）；rag/layout 两条路径都是这种形态
_MD_IMG_RE = re.compile(r"^!\[[^\]]*\]\((.*?)\)\s*$")

# ==================== 版面噪声过滤（A/B/C/D/E） ====================
# A 页眉页脚：行内标记剥尽、数字归一后，同文本在页边（首2/尾3非空行）跨 ≥3 页重现
# → 判模板行整页置空。"第 8 页 / 共 10 页"归一后即"第 # 页 / 共 # 页"必中。
_FURN_INLINE_RE = re.compile(r"<[^>]+>|[*_~`]")   # 行内标记：<u>、加粗、删除线、代码
_FURN_DIGIT_RE = re.compile(r"\d+")
_FURN_EDGE_HEAD = 2        # 页首看几行
_FURN_EDGE_TAIL = 3        # 页尾看几行
_FURN_MAX_LEN = 40         # 页眉/页脚是短行；超长多半是正文
_FURN_MIN_PAGES = 3        # 跨几页重现才算模板（封面/封底各一次的不动）

# B 假标题降级：以句号结尾的"标题"几乎必是按字号误判的加粗正文句（步骤句等）。
# 真实章节标题不以句号结尾（版式通例）；降级后不进标题栈，不劫持后续块的 section_path。
# 历史主源头（版面引擎内嵌图像 OCR 把截图步骤句灌进正文流）已由 use_ocr=False 关停；
# 本规则仍保留，兜住真实文字层里加粗步骤句被推成标题的形态。
_SENTENCE_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*[。．])\s*$")

# C 行号碎块：Word 节级"行号"会作为独立文本对象进文字层，版面分析把每个号拆成
# 一段纯数字 TEXT 块。同页 ≥3 块才删（孤立的年份/题号不动），表格是 TABLE kind 不受影响。
_NUMBERS_ONLY_RE = re.compile(r"^\d{1,3}(?:\s+\d{1,3})*$")
_NUMBERS_MIN_BLOCKS = 3

# D 标题续行合并：双栏/长标题被版面引擎按换行劈成相邻两个同级 ATX 行（实测
# "…· 分" + "栏 · 行号"），后半截反过来成后续正文的父路径。只在"同级相邻（可夹空行）
# + 后段无编号前缀 + 前长后短"同时成立时合并：真文档里同级标题零正文紧邻本就极罕见，
# 多重护栏下误并面近乎零；步骤句类假标题已由 B 先降级，不会再参与 D 的误判。
_HEAD_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HEAD_TAIL_MAX = 12    # 续行片段非空字符上限（真章节标题极少这么短）
_HEAD_LONG_MIN = 12    # 前段至少这么长才像"被换行砍断"
_HEAD_NUM_PREFIX_RE = re.compile(
    r"^(?:[\d一二三四五六七八九十]+\s*[.、．)）]|[（(]\s*[\d一二三四五六七八九十]+[）)]"
    r"|第\s*[\d一二三四五六七八九十百]+\s*[章节部分]|附录|[图表]\s*\d|fig(?:ure)?\.?\s*\d|table\s*\d)",
    re.IGNORECASE,
)

# E 封面文档名降级：Word 导出件把文档名写进 PDF 元数据 title，封面又用最大字号排版它，
# 版面引擎（GNN 按字号推断）便把它推成顶级标题——1 级标题只有再遇 1 级才弹出，整棵
# 标题树挂在文档名下（实测范例：正文全是 ####，封面标题却是 #，全文 section_path 被污染）。
# 判据取“与元数据 title 同文（剥行内标记/空白/大小写归一后相等）且发生在首页”双护栏：
# 同文已是文档名的强证据，首页限定再排除正文中真叫这个名字的章节；命中降级为段落，
# 内容不丢（召回照旧），只是不进标题栈。元数据 title 常为空或为作者/产品名，仍由同文护栏挡住。
_TITLE_WS_RE = re.compile(r"\s+")


def _title_key(text: str) -> str:
    """文档名比对指纹：剥行内标记、去全部空白、小写。"""
    return _TITLE_WS_RE.sub("", _FURN_INLINE_RE.sub("", text)).lower()


def _furniture_key(line: str) -> str:
    """页边行的模板指纹：剥行内标记、数字→#、空白归一、小写。"""
    t = _FURN_DIGIT_RE.sub("#", _FURN_INLINE_RE.sub("", line))
    return " ".join(t.split()).strip().lower()


def _strip_page_furniture(chunks: list[dict[str, Any]]) -> int:
    """A：检测并剔除页眉/页脚/页码行，返回置空行数。

    只看页边（首2/尾3非空行）且只置空不删除——⑧ 的标记行号依赖行结构不变；
    标记行此前已被 _collect_markers 置空，空行指纹为空串自然跳过。按页去重计数。
    """
    page_hits: list[tuple[list[str], set[int]]] = []
    seen_per_page: list[set[str]] = []
    count: dict[str, int] = {}
    for chunk in chunks:
        lines = (chunk.get("text") or "").splitlines()
        filled = [i for i, ln in enumerate(lines) if ln.strip()]
        edge = set(filled[:_FURN_EDGE_HEAD]) | set(filled[-_FURN_EDGE_TAIL:])
        keys = {
            k for k in (_furniture_key(lines[i]) for i in edge)
            if k and len(k) <= _FURN_MAX_LEN
        }
        for k in keys:
            count[k] = count.get(k, 0) + 1
        page_hits.append((lines, edge))
        seen_per_page.append(keys)
    templates = {k for k, v in count.items() if v >= _FURN_MIN_PAGES}
    removed = 0
    for (lines, edge), _ in zip(page_hits, seen_per_page):
        for i in edge:
            if _furniture_key(lines[i]) in templates:
                lines[i] = ""
                removed += 1
    for chunk, (lines, _) in zip(chunks, page_hits):
        chunk["text"] = "\n".join(lines)
    return removed


def _demote_sentence_headings(lines: list[str]) -> list[str]:
    """B：句号结尾的 ATX 标题行去掉 # 降级成段落文本（其余行原样）。"""
    out = []
    for ln in lines:
        m = _SENTENCE_HEADING_RE.match(ln.strip())
        out.append(m.group(2) if m else ln)
    return out


def _merge_split_headings(lines: list[str]) -> list[str]:
    """D：合并相邻同级的标题续行（可夹空行，可链式吸收多段）。"""
    out: list[str] = []
    i, n = 0, len(lines)
    while i < n:
        m = _HEAD_RE.match(lines[i].strip())
        if not m:
            out.append(lines[i])
            i += 1
            continue
        level, text = m.group(1), m.group(2)
        while True:
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j >= n or len(text.replace(" ", "")) < _HEAD_LONG_MIN:
                break
            m2 = _HEAD_RE.match(lines[j].strip())
            if not m2 or len(m2.group(1)) != len(level):
                break
            frag = m2.group(2)
            if _HEAD_NUM_PREFIX_RE.match(frag) or len(frag.replace(" ", "")) > _HEAD_TAIL_MAX:
                break
            # 英文/数字边界补空格防黏（Power|Shell），CJK 边界直拼（分|栏→分栏）
            glued = " " if (text[-1:].isascii() and text[-1:].isalnum()
                            and frag[:1].isascii() and frag[:1].isalnum()) else ""
            text += glued + frag
            i = j
        out.append(f"{level} {text}")
        i += 1
    return out


def _preprocess_md_lines(md: str) -> list[str]:
    """版面分析 md 的行级前处理：B 句号假标题降级 → D 标题续行合并。

    顺序不可倒：B 先把“5. 将命令…。”这类降级出标题行，D 才不会见到带编号的伪同级标题；
    合并后残余的句号假标题也已消失，不会把降级行的残留当续行吸走。
    """
    return _merge_split_headings(_demote_sentence_headings(md.splitlines()))


def _demote_doc_title(lines: list[str], doc_title: str) -> list[str]:
    """E：与文档元数据 title 同文的标题行去掉 # 降级成段落（只在首页调用，见 parse）。"""
    key = _title_key(doc_title)
    if not key:
        return lines
    out = []
    for ln in lines:
        m = _HEAD_RE.match(ln.strip())
        out.append(m.group(2) if m and _title_key(m.group(2)) == key else ln)
    return out


def _clip_bbox(bbox: tuple[float, float, float, float], rect: "pymupdf.Rect") -> tuple[float, float, float, float]:  # type: ignore[name-defined]
    """把图片 bbox 裁剪到页面范围内（越界图/负坐标防御）。"""
    x0, y0, x1, y1 = bbox
    return (
        max(x0, rect.x0), max(y0, rect.y0),
        min(x1, rect.x1), min(y1, rect.y1),
    )


def _img_geom(
    info: dict[str, Any], rect: "pymupdf.Rect"  # type: ignore[name-defined]
) -> tuple[tuple[float, float, float, float], float, float, float, float]:
    """单图几何量：裁剪后 bbox、宽高(pt)、页面积占比、水平中心偏移（占页宽比）。"""
    cx = _clip_bbox(info["bbox"], rect)
    w, h = cx[2] - cx[0], cx[3] - cx[1]
    page_area = rect.width * rect.height
    off = abs((cx[0] + cx[2]) / 2 - (rect.x0 + rect.x1) / 2) / rect.width
    return cx, w, h, (w * h) / page_area if page_area > 0 else 0.0, off


def _is_content_image(info: dict[str, Any], rect: "pymupdf.Rect") -> bool:  # type: ignore[name-defined]
    """混合页候选准入（③）：短边硬底线 + 面积线（大短边豁免）。"""
    _, w, h, ratio, _ = _img_geom(info, rect)
    side = min(w, h)
    if side < _IMG_MIN_SIDE_PT:
        return False
    return ratio >= _IMG_AREA_RATIO_MIN or side >= _IMG_SIDE_EXEMPT_PT


def _is_fullpage_image(info: dict[str, Any], rect: "pymupdf.Rect") -> bool:  # type: ignore[name-defined]
    """准扫描页的空间显著性（②b）：够大 + 够正（居中排版是"图即正文"的版式证据）。"""
    _, _, _, ratio, off = _img_geom(info, rect)
    return (
        ratio >= _FULLPAGE_IMG_RATIO_MIN
        and _is_content_image(info, rect)
        and off <= _FULLPAGE_CENTER_OFF_MAX
    )


def _nearest_caption(
    page: "pymupdf.Page", bbox: tuple[float, float, float, float]  # type: ignore[name-defined]
) -> str | None:
    """图注锚定（④）：找图片下方/上方最近的图注行文本。

    判定：文本以图注模式开头、水平投影与图重叠≥半幅、垂直间隙 ≤30pt；
    同距时下方优先（中文版式通例图注在下，上方仅小惩罚）。找不到返回 None（退化为占比占位）。
    """
    x0, y0, x1, y1 = _clip_bbox(bbox, page.rect)
    best: tuple[float, str] | None = None
    for bx0, by0, bx1, by1, text, *_ in page.get_text("blocks"):
        t = " ".join(text.split())
        if not t or len(t) > _CAPTION_MAX_LEN or not _CAPTION_RE.match(t):
            continue
        if min(bx1, x1) - max(bx0, x0) < 0.5 * min(x1 - x0, bx1 - bx0):
            continue  # 与图水平重叠不足半幅（侧边栏/跨栏的编号段落）
        below, above = by0 - y1, y0 - by1
        if -4 <= below <= _CAPTION_MAX_GAP:
            gap = below
        elif -4 <= above <= _CAPTION_MAX_GAP:
            gap = above + 5  # 上方候选加小惩罚：下方优先
        else:
            continue
        if best is None or gap < best[0]:
            best = (gap, t)
    return best[1] if best else None


def _is_table_caption(caption: str | None) -> bool:
    """表注短路判定（⑦a）：图注以表/图表/Table开头（带编号或空白分隔标题）→ 该图按表格对待。"""
    return bool(caption) and bool(_TABLE_CAPTION_RE.match(caption))


def _effective_chars(text: str) -> int:
    """OCR 文本的"有效字数"：剔除空白与零宽字符后计数（⑥→⑦ 的闸门口径）。"""
    for ch in _INLINE:
        text = text.replace(ch, "")
    return len("".join(text.split()))


def _collect_markers(chunks: list[dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    """抽取并就地清空 ⑧ 的行内图片标记：页 → [{"line","w","h"}]（w/h 为标记图像素尺寸，读不到记 0）。

    副作用：把 chunk["text"] 里的标记行置空（行号保留，不污染后续 md 解析），调用方
    随后即可删除落盘临时目录。须在临时目录清理前调用（要读文件头拿尺寸）。
    """
    import pymupdf

    out: dict[int, list[dict[str, Any]]] = {}
    for i, chunk in enumerate(chunks, start=1):
        page_no = int((chunk.get("metadata") or {}).get("page_number") or i)
        lines = (chunk.get("text") or "").splitlines()
        found: list[dict[str, Any]] = []
        for j, line in enumerate(lines):
            m = _MD_IMG_RE.match(line.strip())
            if not m:
                continue
            w = h = 0
            try:
                pm = pymupdf.Pixmap(m.group(1))
                w, h = pm.width, pm.height
            except Exception:
                pass  # 尺寸只服务于数量不等时的宽高比对齐，拿不到不致命
            found.append({"line": j, "w": w, "h": h})
            lines[j] = ""
        if found:
            out[page_no] = found
            chunk["text"] = "\n".join(lines)
    return out


def _pair_markers(
    markers: list[dict[str, Any]], cands: list[dict[str, Any]]
) -> tuple[list[tuple[int, dict[str, Any]]], list[dict[str, Any]]]:
    """候选图与 markdown 标记行对齐（⑧）：返回 (按行号升序的 [(line, cand)], 未配对候选)。

    数量相同：按序配对（标记行序=GNN 阅读序，候选序=fitz 实例序，正常版面一致）。
    数量不同：标记含噪声（文本高亮/公式小图形不会进候选）——按候选顺序单调贪心：
    行号严格递增 + 宽高比 ln 距 ≤0.35（尺寸缺失视为宽容匹配）。配不上的候选页尾追加，
    多余标记行已在 _collect_markers 置空。
    """
    if not cands:
        return [], []
    if not markers:
        return [], list(cands)
    if len(markers) == len(cands):
        return [(m["line"], c) for m, c in zip(markers, cands)], []
    used: set[int] = set()
    pairs: list[tuple[int, dict[str, Any]]] = []
    tail: list[dict[str, Any]] = []
    last_line = -1
    for c in cands:
        x0, y0, x1, y1 = c["bbox"]
        ca = (x1 - x0) / max(y1 - y0, 1e-6)
        pick: tuple[int, int] | None = None  # (marker 行号, marker 下标)
        for mi, m in enumerate(markers):
            if mi in used or m["line"] <= last_line:
                continue
            if m["w"] and m["h"] and abs(math.log((m["w"] / m["h"]) / ca)) > 0.35:
                continue
            pick = (m["line"], mi)
            break
        if pick is None:
            tail.append(c)
        else:
            used.add(pick[1])
            last_line = pick[0]
            pairs.append((pick[0], c))
    return pairs, tail


def _open_pdf(target: str | bytes):
    """文件目标 → pymupdf Document：路径交 pymupdf（按需读盘，整份字节不常驻），字节走 stream。

    延迟导入与错误口径与旧实现一致（损坏即 ValueError，由编排层置 failed）。
    """
    import pymupdf  # 延迟导入，理由见 _extract

    try:
        return pymupdf.open(target) if isinstance(target, str) else pymupdf.open("pdf", target)
    except Exception as exc:
        raise ValueError(f"PDF 无法打开（文件可能已损坏）: {exc}") from exc


def _extract(
    target: str | bytes, *, scan_dpi: int, with_extractor: bool = False, render_inline: bool = False
) -> dict[str, Any]:
    """同步重活（在线程里跑）：一次页面遍历完成 版式提取 + 页级路由 + 内容图筛选/图注/裁剪。

    返回 {"chunks", "pngs", "routed", "page_count", "doc_title", "candidates", "clips",
    "markers", "furniture", "skipped_decorative"}：
    - chunks：pymupdf4llm page_chunks=True 的逐页 dict 列表（'text' + 'metadata.page_number'）；
    - routed：整页路由页号集合（②a 扫描页 ∪ ②b 准扫描页且 with_extractor）——判据与字节分离，
      未注入提取器时只记账不渲染（pngs 为空），parse 据 routed 照抛 ScannedPageError；
    - pngs：整页路由页的整页 PNG@scan_dpi，仅注入提取器时渲染（无人消费就不驻留内存），
      parse 逐页消费后即删；准扫描页未注入提取器时不入 routed（退回候选占位，保护止血路径不抛错）；
    - candidates：混合页内容图清单 [{"cid","page","bbox","xref","ratio","caption"}]；
    - clips：候选裁剪 PNG@_INLINE_DPI，按 cid 键（仅 render_inline=True 时渲染——
      止血路径零渲染开销）。cid 而非 (page,xref) 作键：xref 缺失(-1)的图同页可多张不撞车。
      每 cid 在主循环恰好消费一次（pairs/tail 二分），_flow_candidate 取出即 pop，驻留
      从“整篇候选总量”压到“单张”。

    每页的 get_text/get_image_info 只发生一次（收集后全部判定基于内存数据），
    get_text("blocks") 仅对有候选的混合页才取（图注专用）。

    耗时观测：各阶段完成即打 "▶" INFO 进度行（本函数在 threads 里跑，logging 线程安全），
    perf_counter 差值同时汇入返回 dict 的 "timings" 键（秒），供 parse 末尾汇总。
    """
    timings: dict[str, float] = {}
    t_begin = time.perf_counter()

    def _step(name: str, dt: float, detail: str = "") -> None:
        logger.info(
            "PDF 解析 ▶ %s %.2fs（累计 %.2fs）%s",
            name, dt, time.perf_counter() - t_begin, detail,
        )

    # 延迟导入：pymupdf4llm 载入期会拉起 pymupdf_layout/onnxruntime（秒级、吃内存），
    # 不宜在 parsers 包 import 时（即服务启动时）发生。首次摄取的 import 成本单独计时。
    t0 = time.perf_counter()
    import pymupdf
    import pymupdf4llm
    timings["import"] = time.perf_counter() - t0
    _step("延迟导入", timings["import"])

    t0 = time.perf_counter()
    doc = _open_pdf(target)
    timings["open"] = time.perf_counter() - t0
    try:
        if doc.needs_pass:
            raise ValueError("PDF 已加密（需要密码），暂不支持解析")
        page_count = doc.page_count
        doc_title = (doc.metadata or {}).get("title") or ""  # E 封面文档名判据
        _step("开文档", timings["open"], f"（{page_count} 页）")
        # ⑧ write_images：行内图片标记落在 md 阅读序原位（实测），文件本身不用——
        # 抽完 (行号,尺寸) 即清临时目录；临时目录仅限本次提取生命周期，磁盘峰值≈图文档体积
        t0 = time.perf_counter()
        img_tmp = tempfile.mkdtemp(prefix="pdf_inline_img_")
        try:
            try:
                # use_ocr=False：关掉版面引擎内置的图像 OCR——实测会把截图里的文字
                # （如 PowerShell 步骤句）无来源地混进正文 md 流（还被按字号推成假标题），
                # 且因图被"文字化"不再产出行内标记→⑧ 对齐失败退页尾；图内文字统一由
                # ⑥⑦ 漏斗消化（带来源、可计数、只消化一次）。
                chunks = pymupdf4llm.to_markdown(
                    doc=doc, page_chunks=True, write_images=True, image_path=img_tmp,
                    use_ocr=False,
                )
            except Exception as exc:
                raise ValueError(f"PDF 解析失败: {exc}") from exc
            t1 = time.perf_counter()
            markers = _collect_markers(chunks)  # ⑧ 记 (行号,尺寸)+置空标记行（须在清目录前）
            timings["markers"] = time.perf_counter() - t1
        finally:
            shutil.rmtree(img_tmp, ignore_errors=True)
        t1 = time.perf_counter()
        furniture = _strip_page_furniture(chunks)  # A 页眉/页脚/页码行置空（行号不变，⑧ 不受影响）
        timings["furniture"] = time.perf_counter() - t1
        timings["markdown"] = time.perf_counter() - t0 - timings["markers"] - timings["furniture"]
        _step(
            "版面分析", timings["markdown"],
            f"（标记 {sum(len(v) for v in markers.values())} 个/提取 {timings['markers']:.2f}s 页边剔除 {furniture} 行）",
        )

        # ---- 页面事实一次收集：文字层 + 图片清单（后续路由/候选/图注全基于此） ----
        t0 = time.perf_counter()
        pages: list[dict[str, Any]] = []
        for i, page in enumerate(doc, start=1):
            pages.append({
                "no": i,
                "text": page.get_text().strip(),
                "infos": page.get_image_info(xrefs=True),
            })
        timings["collect"] = time.perf_counter() - t0
        _step("页情收集", timings["collect"])

        # 装饰图判定预备：xref → 实例（页, 圆整 bbox）。"跨 >2 页且位置全同（±5pt）"才是
        # 页眉/页脚 logo；同素材不同尺寸/位置（封面徽标、环绕示例）是内容复用，不能错杀
        # （Word 特性范例实测：同一徽标跨 3 页三种尺寸，旧规则会整族抹掉）。
        inst_by_xref: dict[int, list[tuple[float, float, float, float]]] = {}
        for p in pages:
            for info in p["infos"]:
                x = int(info.get("xref") or -1)
                if x > 0:
                    inst_by_xref.setdefault(x, []).append(
                        tuple(round(v, 1) for v in info["bbox"])
                    )

        def _fixed_position(bboxes: list[tuple[float, float, float, float]]) -> bool:
            b0 = bboxes[0]
            return all(
                max(abs(a - b) for a, b in zip(b0, bb)) <= 5.0 for bb in bboxes[1:]
            )

        decorative_xrefs = {
            x for x, bbs in inst_by_xref.items()
            if len(bbs) > _IMG_DECOR_MAX_PAGES and _fixed_position(bbs)
        }

        pngs: dict[int, bytes] = {}
        routed: set[int] = set()  # 整页路由页号（判据与字节分离：无提取器时不渲染也认得出）
        candidates: list[dict[str, Any]] = []
        clips: dict[int, bytes] = {}
        skipped_decorative = 0
        seen: set[tuple] = set()  # (xref, bbox) 去重：同图同位只处理一次，异位各自成候选
        # 分阶段累加器：只裹 get_pixmap/get_text("blocks") 这类真开销，纯内存判定不单计
        t_full_render = t_caption = t_clips = 0.0
        t0_route = time.perf_counter()
        for p, page in zip(pages, doc):
            i, text, infos = p["no"], p["text"], p["infos"]
            rect = page.rect
            if not text:  # ②a 扫描页：无文字层但挂图
                if infos:
                    routed.add(i)  # 无提取器时 parse 依 routed 抛 ScannedPageError，不必先烧渲染
                    if with_extractor:  # 字节无人消费就不驻留：整页 PNG 仅在提取器在场时渲染
                        t1 = time.perf_counter()
                        pngs[i] = page.get_pixmap(dpi=scan_dpi).tobytes("png")
                        t_full_render += time.perf_counter() - t1
                continue  # 空白页到此为止（无图不入 routed），文字层页 below 处理
            if (
                with_extractor  # ②b 准扫描页：仅注入提取器后整页路由才生效
                and any(_is_fullpage_image(info, rect) for info in infos)  # ②b 判据：大(≥30%)且居中
                and len(text) < _PAGE_TEXT_MAX
            ):
                routed.add(i)
                t1 = time.perf_counter()
                pngs[i] = page.get_pixmap(dpi=scan_dpi).tobytes("png")
                t_full_render += time.perf_counter() - t1
                continue  # 整页交给 VLM，图不再单独入候选（两路互斥，防重复计费）
            # ③ 混合页候选（②c 类页）
            caption_done = False
            for info in infos:
                if not _is_content_image(info, rect):  # ③ 准入：短边≥60pt 且（面积≥3% 或短边≥100pt 免比）
                    continue
                x = int(info.get("xref") or -1)
                if x > 0:
                    if x in decorative_xrefs:
                        skipped_decorative += 1
                        continue
                    pos_key = (x, tuple(round(v, 1) for v in info["bbox"]))
                    if pos_key in seen:
                        continue  # 同图同位跨页重复（≤2 页）只在首页处理
                    seen.add(pos_key)
                cx, _, _, ratio, _ = _img_geom(info, rect)  # 几何四出：裁剪bbox/宽高/占比/偏移
                t1 = time.perf_counter()
                if not caption_done:  # ④ 图注所需 blocks 惰性获取（每混合页一次）
                    caption_done = True
                    p["blocks"] = page.get_text("blocks")
                cap = _nearest_caption(page, cx)  # ④ 就近图注锚定（图下/图上，带/无编号两形态）
                t_caption += time.perf_counter() - t1
                candidates.append({
                    "cid": len(candidates),
                    "page": i,
                    "bbox": cx,
                    "xref": x,
                    "ratio": ratio,
                    "caption": cap,
                })
                if render_inline:  # ⑤ 裁剪渲染（喂 OCR/VLM）
                    t1 = time.perf_counter()
                    clip = pymupdf.Rect(*cx) & rect
                    clips[candidates[-1]["cid"]] = page.get_pixmap(
                        dpi=_INLINE_DPI, clip=clip
                    ).tobytes("png")
                    t_clips += time.perf_counter() - t1
        timings["route_loop"] = time.perf_counter() - t0_route  # 含下列三项渲染/图注子项
        timings["render_full"] = t_full_render
        timings["caption"] = t_caption
        timings["clips"] = t_clips
        _step(
            "逐页路由", timings["route_loop"],
            f"（整页渲染 {t_full_render:.2f}s 图注 {t_caption:.2f}s 裁剪 {t_clips:.2f}s）"
            f"整页路由 {len(routed)} 页(渲染 {len(pngs)}) / 候选 {len(candidates)} 张 / 装饰跳过 {skipped_decorative}",
        )
    finally:
        doc.close()
    return {
        "chunks": chunks,
        "pngs": pngs,
        "routed": routed,
        "page_count": page_count,
        "doc_title": doc_title,
        "candidates": candidates,
        "clips": clips,
        "markers": markers,
        "furniture": furniture,
        "skipped_decorative": skipped_decorative,
        "timings": timings,
    }


# ==================== 文本型 / 扫描型判定（文档级成本闸门） ====================
# 定位：这是 OCR 前的"成本闸门"——只回答"要不要为这篇预留视觉 LLM 预算"，
# 真正决定哪页走整页提取的仍是 _extract 里的逐页路由。因此阈值宁紧勿松：
# 漏判（当作文本）无妨，逐页路由会兜住；误判（把原生文本当扫描）才会白花 OCR 钱。
_PAGE_SAMPLE = 10      # 头/中/尾均匀抽样的页数上限（O(1) 开销，避免只看前几页被封面误导）
_PAGE_TEXT_MAX = 50    # "像扫描件"的文字上限：超过则视为有真实文字层（图注/正文）；
                       # 亦为准扫描页路由（②b）的文字层薄闸门——两处语义同源：文字层不值钱
_PAGE_COVERAGE_MIN = 0.90  # 单页"像扫描件"的图片覆盖率下限：整页几乎被一张图铺满
_VOTE_RATIO = 0.5      # 抽样页中"像扫描件"占比过半，才判整篇为扫描件


def is_scanned_pdf(target: str | bytes, *, sample_pages: int = _PAGE_SAMPLE) -> bool:
    """判定整篇 PDF 是否为扫描件（OCR 成本闸门，非提取依据）。

    单页信号：图片覆盖率 > 90% 且 该页文字 < 50 → 该页"像扫描件"。
      （收紧阈值避开"整页大图/图表 + 一两百字图注"的正常文本 PDF 误判。）
    采样：头/中/尾均匀取至多 sample_pages 页，避开封面/目录（它们常是整页图+短标题）。
    聚合：抽样页中"像扫描件"的占比过半才判 True——逐页投票而非取平均，混合文档更稳健。

    同步 CPU 调用（仅数页，开销小）；事件循环内用 asyncio.to_thread 包裹。
    损坏/加密抛 ValueError；无页文档返回 False。
    """
    doc = _open_pdf(target)
    try:
        if doc.needs_pass:
            raise ValueError("PDF 已加密（需要密码），无法判定是否扫描件")
        total = doc.page_count
        if total == 0:
            return False
        # 头/中/尾均匀采样：linspace 语义，含首页与末页，页数不足则全取
        k = min(sample_pages, total)
        indexes = sorted({round(i * (total - 1) / (k - 1)) for i in range(k)}) if k > 1 else [0]
        hit = 0
        for idx in indexes:
            page = doc[idx]
            if len(page.get_text().strip()) < _PAGE_TEXT_MAX and _image_coverage(page) > _PAGE_COVERAGE_MIN:  # ① 单页"像扫描"信号
                hit += 1
    finally:
        doc.close()

    return hit / len(indexes) >= _VOTE_RATIO


def _image_coverage(page: "pymupdf.Page") -> float:  # type: ignore[name-defined]
    """单页图片覆盖率：各图 bbox 与页面交集面积之和 / 页面面积（封顶 1.0）。

    多图重叠会重复计面积；但判定阈值（>90%）下重叠扫描件本就趋近 1.0，近似可接受。
    bbox 用坐标手工裁剪，避免 Rect 求交在不相交时的退化行为。
    """
    rect = page.rect
    area = rect.width * rect.height
    if area <= 0:
        return 0.0
    cover = 0.0
    for info in page.get_image_info():
        x0, y0, x1, y1 = _clip_bbox(info["bbox"], rect)
        if x1 > x0 and y1 > y0:
            cover += (x1 - x0) * (y1 - y0)
    return min(cover / area, 1.0)


def _image_block_text(c: dict[str, Any], ocr_text: str, *, wants_vlm: bool, tableish: bool) -> str:
    """未升级 VLM 的内容图 IMAGE 块文本：图注优先 → 追加 OCR 文本 → 待结构化标注。

    铁律：只陈述文字层/OCR 的既有事实，绝不编造图片内容；wants_vlm 的标注
    是给未来的记账——开通 VLM 后重摄取，只有这些"超阈/表格"图会重新付费。
    """
    head = (
        f"【图示】{c['caption']}" if c["caption"]
        else f"【图示】此处为页面图片（约占版面 {round(c['ratio'] * 100)}%）"
    )
    pending = "（表内结构待视觉提取器开通后结构化）" if tableish else "（文字密集，待视觉提取器开通后结构化）"
    if ocr_text:
        return head + "\n" + ocr_text + (pending if wants_vlm else "")
    if c["caption"]:
        if wants_vlm:
            return head + pending
        return head + "（内容待视觉提取开通后补充）"
    return head + "，内容待视觉提取开通后补充"


def _vlm_provenance_text(c: dict[str, Any]) -> str:
    """已 VLM 结构化图的 IMAGE 来源块：图注优先，否则占比陈述。

    VLM 通道不再走 _image_block_text（那是未升级图的占位/OCR 文本），但仍需
    一条“这块内容来自某张图”的来源标识：图注在文字层里——免费、可检索，即使内容已进 VLM，
    “写入流程”这类查询仍能凭图注召回这块。内容本体由紧跟其后的 VLM 结构化块提供。
    """
    head = (
        f"【图示】{c['caption']}" if c["caption"]
        else f"【图示】此处为页面图片（约占版面 {round(c['ratio'] * 100)}%）"
    )
    return head + "，以下内容已由视觉提取器结构化"


class PdfParser(DocumentParser):
    """pdf → ParsedDocument（blocks 带真实物理页码 + 内容图分级漏斗）。

    注入面（全部可选，装配侧按能力给）：
    - scan_extractor（VisionExtractor）：LLM 视觉，由装配侧经 get_parser(scan_extractor=...) 注入
      （实现体在 vector，chunk 走内部 REST，见 chunk_service/vision.py）；驱动 ②整页路由 与 ⑦升级；
    - ocr_engine（OcrEngine）：本地 OCR，get_parser("pdf") 经 chunk_service.ocr.get_ocr() 自动注入
      （未安装/关闭为 None，行为退化为无 ⑥）；
    - vlm_min_chars：⑦ 的字数阈值，默认取 settings.vlm_trigger_min_chars。
    """

    def __init__(
        self,
        *,
        scan_extractor: VisionExtractor | None = None,
        ocr_engine: OcrEngine | None = None,
        scan_dpi: int = 200,
        vlm_min_chars: int | None = None,
    ) -> None:
        self._extractor = scan_extractor
        self._ocr = ocr_engine
        self._scan_dpi = scan_dpi
        self._vlm_min_chars = (
            settings.vlm_trigger_min_chars if vlm_min_chars is None else vlm_min_chars
        )

    async def parse(self, *, source: DocumentSource) -> ParsedDocument:
        t_total0 = time.perf_counter()

        def _plog(name: str, dt: float, detail: str = "") -> None:
            """事件循环侧的实时进度行（与 _extract 线程内的 ▶ 行同格式，累计基准为 parse 入口）。"""
            logger.info(
                "PDF 解析 ▶ %s %.2fs（累计 %.2fs）%s",
                name, dt, time.perf_counter() - t_total0, detail,
            )

        t1 = time.perf_counter()
        # _extract：②路由/③筛选/④图注/⑤裁剪/⑧标记 的单遍 CPU 重活（线程内跑）
        # resolve()：有本地形态就给路径（pymupdf 按需读盘），否则才是整份字节
        res = await asyncio.to_thread(
            _extract,
            await source.resolve(),
            scan_dpi=self._scan_dpi,
            with_extractor=self._extractor is not None,
            # 裁剪 PNG 的两位消费者，任一在场才值得渲染（⑤）
            render_inline=self._extractor is not None or self._ocr is not None,
        )
        t_extract = time.perf_counter() - t1  # 含线程排队；线程内分阶段见 res["timings"]
        chunks, pngs, page_count = res["chunks"], res["pngs"], res["page_count"]
        routed = res["routed"]  # 整页路由页号：与字节解耦，未渲染时也判得出（止血期抛错靠它）
        doc_title = res.get("doc_title", "")  # E 首页文档名降级判据（元数据 title，多为空）
        markers_by_page = res["markers"]
        _plog("线程提取", t_extract, f"（{page_count} 页，阶段明细见上方 ▶ 行）")
        cand_by_page: dict[int, list[dict[str, Any]]] = {}
        for c in res["candidates"]:
            cand_by_page.setdefault(c["page"], []).append(c)

        blocks: list[ParsedBlock] = []
        stack: list[tuple[int, str]] = []  # 跨页延续的标题栈
        scanned_pages = 0
        placeholders = 0      # 未升级 VLM 的内容图 IMAGE 块数（占位或 OCR 文本）
        ocr_filled = 0        # 其中带 OCR 文本的张数
        needs_vlm_count = 0   # 其中"字数超阈但提取器缺席"的张数（将来的重摄清单）
        extracted_inline = 0
        numeral_blocks = 0    # C 删掉的行号碎块数
        doc_title_demoted = 0  # E 首页降级的文档名标题行数
        # 主循环阶段计时（事件循环侧）：归一/OCR/VLM 外部调用
        t_norm = t_ocr = t_vlm = 0.0
        ocr_calls = vlm_calls = 0

        async def _flow_candidate(c: dict[str, Any], page_no: int) -> list[ParsedBlock]:
            """⑥⑦ 分级漏斗单图流程：返回该图的 IMAGE(+VLM) 块，计数与耗时就地累加。"""
            nonlocal t_ocr, t_vlm, t_norm, ocr_calls, vlm_calls
            nonlocal placeholders, ocr_filled, needs_vlm_count, extracted_inline
            out: list[ParsedBlock] = []
            tableish = _is_table_caption(c["caption"])  # ⑦a 表注短路：表/图表/Table 开头→无条件升级
            png = res["clips"].pop(c["cid"], None)  # 每 cid 全程恰好消费一次：取出即弃，驻留不累积
            ocr_text = ""
            if self._ocr is not None and png is not None:
                t2 = time.perf_counter()
                ocr_text = (await asyncio.to_thread(self._ocr.recognize, png) or "").strip()  # ⑥ 本地 OCR
                dt = time.perf_counter() - t2
                t_ocr += dt
                ocr_calls += 1
            # 升级意愿：表注无条件，或 ⑥b 字数超阈
            chars = _effective_chars(ocr_text)  # ⑥→⑦ 有效字数（闸门计数口径）
            wants_vlm = tableish or chars >= self._vlm_min_chars
            if self._ocr is not None and png is not None:
                _plog(
                    f"第{page_no}页 图#{c['cid']} OCR", dt,
                    f"（{chars} 字→{'升级VLM' if wants_vlm else '停在OCR'}）",
                )
            # VLM 升级条件（行为表第 3/4 行）：无 OCR 时全量（止血期旧契约），
            # 有 OCR 时仅表注/超阈图——这是 VLM 账单的天花板
            if (
                self._extractor is not None
                and png is not None
                and (self._ocr is None or wants_vlm)
            ):
                t2 = time.perf_counter()
                inline_md = await self._extractor.extract_markdown(png=png, page_no=page_no)  # ⑦ 候选图 VLM 结构化
                dt = time.perf_counter() - t2
                t_vlm += dt
                vlm_calls += 1
                _plog(f"第{page_no}页 图#{c['cid']} VLM", dt)
                t2 = time.perf_counter()
                # 复用 md 归一，但给一次性局部栈：图内转写标题只描述图内部结构，
                # 绝不进文档标题树——否则一个假 1 级标题会把后续全部真实内容挂到
                # 不存在的章下（1 级标题只有再遇 1 级才弹出，共享栈污染实测发生过）
                inline_blocks = md_lines_to_blocks(_preprocess_md_lines(inline_md), stack=[])
                t_norm += time.perf_counter() - t2
                for b in inline_blocks:
                    b.page_start = b.page_end = page_no
                # 来源标记在前：IMAGE 来源块（图注/占比）+ VLM 结构化内容同属一张图
                out.append(ParsedBlock(
                    kind=BlockKind.IMAGE,
                    text=_vlm_provenance_text(c),  # IMAGE 来源块：图注/占比，保召回
                    section_path=join_path(stack),  # 插入位的文档标题快照（与占位块同款）
                    page_start=page_no,
                    page_end=page_no,
                ))
                out.extend(inline_blocks)
                extracted_inline += 1
                return out
            needs_vlm = wants_vlm and self._extractor is None
            out.append(ParsedBlock(
                kind=BlockKind.IMAGE,
                text=_image_block_text(c, ocr_text, wants_vlm=needs_vlm, tableish=tableish),  # IMAGE 占位/OCR 块
                section_path=join_path(stack),  # 手工构造不走 emit，补插入位标题快照免丢上下文
                page_start=page_no,
                page_end=page_no,
            ))
            placeholders += 1
            ocr_filled += bool(ocr_text)
            needs_vlm_count += needs_vlm
            return out

        for idx, chunk in enumerate(chunks, start=1):
            page_no = int((chunk.get("metadata") or {}).get("page_number") or idx)
            md = chunk.get("text", "")
            if page_no in routed:  # 整页路由页：版面推断结果无意义，以视觉提取为准
                if self._extractor is None:
                    raise ScannedPageError(
                        f"PDF 第 {page_no} 页为扫描件（无文字层）：需配置视觉提取器后重新摄取"
                    )
                t2 = time.perf_counter()
                # 逐页消费即删：整页 PNG 只在这一页的提取里被读，留着只会跟到全书结束
                md = await self._extractor.extract_markdown(
                    png=pngs.pop(page_no), page_no=page_no
                )  # ② 整页视觉转写
                dt = time.perf_counter() - t2
                t_vlm += dt
                vlm_calls += 1
                scanned_pages += 1
                _plog(f"第{page_no}页 整页VLM", dt, f"（{vlm_calls}/{len(routed)}）")

            # ⑧ 位置还原：候选图按标记行分段插入正文之间；整页路由页不用原始 chunk
            # 的标记（md 已被 VLM 输出替代，且两路互斥后本无候选）
            lines = _preprocess_md_lines(md)  # B 句号假标题降级 + D 标题续行合并
            if page_no == 1 and doc_title:  # E 封面文档名：仅首页且元数据 title 非空时比对
                demoted = _demote_doc_title(lines, doc_title)
                doc_title_demoted += sum(1 for a, b in zip(lines, demoted) if a != b)
                lines = demoted
            if page_no in routed:
                pairs: list[tuple[int, dict[str, Any]]] = []
                tail = cand_by_page.get(page_no, [])
            else:
                pairs, tail = _pair_markers(  # ⑧ 候选↔标记行对齐：等数按序/异数宽高比贪心
                    markers_by_page.get(page_no, []), cand_by_page.get(page_no, [])
                )
            page_blocks: list[ParsedBlock] = []
            prev = 0
            for ln, c in pairs:
                t2 = time.perf_counter()
                seg = md_lines_to_blocks(lines[prev:ln], stack)  # 该段正文归一（stack 跨段延续）
                t_norm += time.perf_counter() - t2
                for b in seg:
                    b.page_start = b.page_end = page_no
                page_blocks.extend(seg)
                page_blocks.extend(await _flow_candidate(c, page_no))  # ⑥⑦ 单图漏斗插在原图位
                prev = ln + 1
            t2 = time.perf_counter()
            seg = md_lines_to_blocks(lines[prev:], stack)  # 末段正文
            t_norm += time.perf_counter() - t2
            for b in seg:
                b.page_start = b.page_end = page_no
            page_blocks.extend(seg)
            # 未配对候选（对齐失败/整页路由残余）：退回旧的页尾追加
            for c in tail:
                page_blocks.extend(await _flow_candidate(c, page_no))  # ⑥⑦ 对齐失败→页尾兜底
            # C 行号碎块：同页 ≥3 个纯数字短 TEXT 块才删（孤立年份/题号不动）
            nums = [b for b in page_blocks if b.kind is BlockKind.TEXT and _NUMBERS_ONLY_RE.match(b.text)]
            if len(nums) >= _NUMBERS_MIN_BLOCKS:
                drop = {id(b) for b in nums}
                page_blocks = [b for b in page_blocks if id(b) not in drop]
                numeral_blocks += len(nums)
            blocks.extend(page_blocks)

        metadata = {
            "source": "pdf",
            "page_count": page_count,
            # 整页路由命中数（真扫描 + 准扫描）；沿用旧键名，语义扩展见②
            "scanned_pages": scanned_pages,
            "block_count": len(blocks),
            "inline_images": len(res["candidates"]),
            "inline_image_placeholders": placeholders,
            "inline_images_ocr": ocr_filled,
            "inline_images_needs_vlm": needs_vlm_count,
            "inline_images_extracted": extracted_inline,
            "inline_images_skipped_decorative": res["skipped_decorative"],
            # 噪声过滤观测：A 置空的页边行数 / C 删掉的行号碎块数 / E 首页降级的文档名标题
            "page_furniture_lines": res["furniture"],
            "line_number_blocks": numeral_blocks,
            "doc_title_demoted": doc_title_demoted,
        }
        timings = res["timings"]
        logger.info(
            "PDF 解析耗时 %d页 总=%.2fs | 线程提取=%.2fs[import=%.2fs open=%.2fs "
            "markdown=%.2fs 标记=%.2fs collect=%.2fs 路由循环=%.2fs(整页渲染=%.2fs 图注=%.2fs 裁剪=%.2fs)] "
            "| 归一=%.2fs OCR=%d次/%.2fs VLM=%d次/%.2fs",
            page_count, time.perf_counter() - t_total0, t_extract,
            timings.get("import", 0.0), timings.get("open", 0.0),
            timings.get("markdown", 0.0), timings.get("markers", 0.0), timings.get("collect", 0.0),
            timings.get("route_loop", 0.0), timings.get("render_full", 0.0),
            timings.get("caption", 0.0), timings.get("clips", 0.0),
            t_norm, ocr_calls, t_ocr, vlm_calls, t_vlm,
        )
        return ParsedDocument(blocks=blocks, pagination=PaginationKind.PHYSICAL, metadata=metadata)
