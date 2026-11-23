"""VisionExtractor 的注入侧：把转写这一跳整包交给 vector 服务（实现体在 vector_service/vision.py）。

**为什么 chunk 不自己直连 VLM 供应商**（三条都缺，不是选型偏好）：
- 解不开凭据：VLM 端点整包 Fernet 密文存在 system_settings，而 chunk 镜像不装
  cryptography、compose 也不给它 SECRET_KEY（"本服务既不签发令牌也不读任何密文"）；
- 不该多一个出口：AI 供应商的出口本来就在 vector（嵌入在那儿），超时/退避/限流那一套
  运维直觉已经在那一侧成形，chunk 再接一条就是同一件事的两个版本；
- 不必多装依赖：本侧只用到已经在依赖表里的 httpx（经 common.core.ingest_client）。

于是 chunk 只做两件事：把 PNG 递过去、把 Markdown 接回来。

降级契约（沿用 ocr.get_ocr 的"增强而非前提"）：`get_vision_extractor()` 返回 None 表示
"不注入"，PdfParser 自动退回占位块 / ScannedPageError，摄取绝不因此失败。但有一处与 OCR
刻意不同：None 只在**明确没配**时给出——对端问不通时显式抛错而不是当成"没配"，因为静默
降级会连着切片指纹一起落库，一次对端抖动就把占位块腌成永久结果（见 vision_configured）。
"""
from __future__ import annotations

import logging

from common.core.config import settings
from common.core.ingest_client import vision_configured, vision_extract
from common.core.ingest_contract import VisionExtractor

logger = logging.getLogger(__name__)


class RemoteVisionExtractor(VisionExtractor):
    """跨服务提取器：一次调用一张图，无状态。

    不在这侧做批量与并发：契约本身就是逐图 await，而攒批等于把 N 张整页渲染同时拉进
    vector 那侧 384m 的容器。上游限流交给 vector 的退避（它才知道 429 长什么样）。
    """

    async def extract_markdown(self, *, png: bytes, page_no: int) -> str:
        # IngestServiceError 原样往上抛：解析层不吞提取失败，编排层置 failed 让用户可见，
        # 消息里带着对端 detail（含"未配置 VLM 端点"/"输出被 max_tokens 截断"这类可执行指引）
        return await vision_extract(png, page_no)


# 无状态实现，进程级复用一份即可（RemoteVisionExtractor 构造不持连接、不持凭据）
_extractor = RemoteVisionExtractor()


async def get_vision_extractor() -> VisionExtractor | None:
    """装配入口：该注入则注入，不该注入回 None（**异步**，与同步的 get_ocr 不同）。

    为什么不能像 get_ocr() 那样在解析器注册工厂里就地调用：判据要发一次 HTTP，而工厂是
    同步的、跑在解析开始之前。所以决定权在编排层（processor 装配点），这里只回答问题。

    两条回 None 的路：本服务没有下游（未配 VECTOR_SERVICE_URL，单进程部署的常态）；
    下游活着但没人配过 VLM 端点。两条都值得留一行日志——出图质量变差时，第一个要被
    排除的就是"这次到底有没有走 VLM"。
    """
    if not settings.vector_service_url.strip():
        return None
    if not await vision_configured():
        logger.info("vector 侧未登记 VLM 端点：扫描页停在 ScannedPageError，内容图停在 OCR 占位块")
        return None
    return _extractor
