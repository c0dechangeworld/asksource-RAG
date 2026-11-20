"""文档解析器注册表：file_type → DocumentParser 工厂。实现落点在 chunk_service（解析只随 chunk 镜像走）。

新增一种格式 = 在此登记一个解析器类；未登记的类型显式报错，交编排层置 status=failed，
绝不静默返回空。DocumentParser 抽象与 ParsedBlock/ParsedDocument DTO 定义在
common/core/ingest_contract（仅用 TYPE_CHECKING 引类型，运行期不反向依赖 common）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from chunk_service.ocr import get_ocr
from chunk_service.parsers.csv import CsvParser
from chunk_service.parsers.docx import DocxParser
from chunk_service.parsers.html import HtmlParser
from chunk_service.parsers.json import JsonParser
from chunk_service.parsers.md import MarkdownParser
from chunk_service.parsers.pdf import PdfParser
from chunk_service.parsers.pptx import PptxParser
from chunk_service.parsers.txt import TxtParser
from chunk_service.parsers.xlsx import XlsxParser

if TYPE_CHECKING:
    from common.core.ingest_contract import DocumentParser, VisionExtractor


def _pdf_parser(*, scan_extractor: "VisionExtractor | None" = None) -> "DocumentParser":
    """pdf 是唯一需要装配期注入的格式：OCR 引擎（纯本地、可缺）+ 视觉提取器（跨服务、可缺）。

    scan_extractor 默认 None 而不是必填：调用方没传就等于“没有视觉能力”，与未注入时的
    旧行为完全一致（扫描页抛 ScannedPageError、内容图停在占位块）。
    """
    return PdfParser(ocr_engine=get_ocr(), scan_extractor=scan_extractor)


# 已实现映射（统一为无参工厂：类即可调用对象，pdf 例外需注入依赖）；
# 未登记的类型逐个补进来即可（csv/tsv 共用 CsvParser、靠 file_type 区分分隔符；html/htm 同理）
# 注：两个依赖都是降级式注入——get_ocr() 在本工厂就地调（同步、纯本地配置），
#     而视觉提取器要读跨服务 HTTP（异步）才能判定，所以由 get_parser 的调用方递进来。
_REGISTRY: dict[str, Callable[..., "DocumentParser"]] = {
    "docx": DocxParser,
    "pptx": PptxParser,
    "xlsx": XlsxParser,
    "pdf": _pdf_parser,
    "txt": TxtParser,
    "md": MarkdownParser,
    "csv": CsvParser,
    "tsv": CsvParser,
    "html": HtmlParser,
    "htm": HtmlParser,
    "json": JsonParser,
}


def get_parser(
    file_type: str, *, scan_extractor: "VisionExtractor | None" = None
) -> "DocumentParser":
    """按文件类型返回解析器实例（经注册工厂，可携带降级式依赖注入）；未注册则抛 ValueError。

    scan_extractor 只有 pdf 消费（其余格式在解析阶段没有位图来源）；不注入时它们
    原样接一个无参工厂。分支判据用工厂函数的身份而不是 file_type 字符串：后者需要在两处
    把“哪些格式要注入”说一遍，新加一种要注入的格式时就会漏。
    """
    factory = _REGISTRY.get(file_type)
    if factory is None:
        raise ValueError(f"未实现该文件类型的解析器: {file_type!r}（已支持：{sorted(_REGISTRY)}）")
    if factory is _pdf_parser:
        return factory(scan_extractor=scan_extractor)
    return factory()


__all__ = [
    "DocxParser",
    "PptxParser",
    "XlsxParser",
    "PdfParser",
    "TxtParser",
    "MarkdownParser",
    "CsvParser",
    "HtmlParser",
    "JsonParser",
    "get_parser",
    "supported_types",
]


def supported_types() -> list[str]:
    """当前已注册的 file_type 列表（便于健康检查/前端提示能力边界）。"""
    return sorted(_REGISTRY)
