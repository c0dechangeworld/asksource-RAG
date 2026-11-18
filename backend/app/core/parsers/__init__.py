"""文档解析器注册表：file_type → DocumentParser 工厂。实现落点在 core（外部能力适配层）。

新增一种格式 = 在此登记一个解析器类；未登记的类型显式报错，交编排层置 status=failed，
绝不静默返回空。DocumentParser 抽象与 ParsedBlock/ParsedDocument DTO 定义在
app/services/document_processor（仅用 TYPE_CHECKING 引类型，运行期不反向依赖 services）。
"""
from __future__ import annotations

from typing import TYPE_CHECKING, Callable

from app.core.ocr import get_ocr
from app.core.parsers.csv import CsvParser
from app.core.parsers.docx import DocxParser
from app.core.parsers.html import HtmlParser
from app.core.parsers.json import JsonParser
from app.core.parsers.md import MarkdownParser
from app.core.parsers.pdf import PdfParser
from app.core.parsers.pptx import PptxParser
from app.core.parsers.txt import TxtParser
from app.core.parsers.xlsx import XlsxParser

if TYPE_CHECKING:
    from app.services.document_processor import DocumentParser

# 已实现映射（统一为无参工厂：类即可调用对象，pdf 例外需注入依赖）；
# 未登记的类型逐个补进来即可（csv/tsv 共用 CsvParser、靠 file_type 区分分隔符；html/htm 同理）
# 注：PdfParser 的 OCR 引擎在此注入（get_ocr 降级语义：未安装/关闭→None，行为退回占位）；
#     scan_extractor 仍不接（LLM 供应商未定），需要时由装配侧直接构造
#     PdfParser(scan_extractor=...) 而非走本工厂。
_REGISTRY: dict[str, Callable[[], "DocumentParser"]] = {
    "docx": DocxParser,
    "pptx": PptxParser,
    "xlsx": XlsxParser,
    "pdf": lambda: PdfParser(ocr_engine=get_ocr()),
    "txt": TxtParser,
    "md": MarkdownParser,
    "csv": CsvParser,
    "tsv": CsvParser,
    "html": HtmlParser,
    "htm": HtmlParser,
    "json": JsonParser,
}


def get_parser(file_type: str) -> "DocumentParser":
    """按文件类型返回解析器实例（经注册工厂，可携带降级式依赖注入）；未注册则抛 ValueError。"""
    factory = _REGISTRY.get(file_type)
    if factory is None:
        raise ValueError(f"未实现该文件类型的解析器: {file_type!r}（已支持：{sorted(_REGISTRY)}）")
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
